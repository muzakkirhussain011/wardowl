"""Chroma backend: the permission filter becomes Chroma's `where` clause.

Install with `pip install "wardowl[chroma]"`. Pass a Chroma collection; this module never imports
chromadb itself.

How metadata is stored, and why
-------------------------------
wardowl does not use Chroma's array metadata. In chromadb 1.5.x (local mode), deleting a collection
leaves its array metadata behind and SQLite reuses record ids, so new records in other collections
come back with those arrays and `where` filters use them (chroma-core/chroma#7594). For permission
data that is a leak, so:

* string and integer values are stored as ordinary scalar fields (`team: "eng"`);
* each string or integer inside a list becomes its own boolean field
  (`allowed_groups: ["hr", "eng"]` becomes `allowed_groups::s:hr` and `allowed_groups::s:eng`);
* a list of at most 64 such values is also written out by position, `allowed_groups::0: "s:hr"` and
  `allowed_groups::1: "s:eng"`, and every list's length is kept under `allowed_groups::n` (see "How
  a list is searched"). `wardowl::layout: 2` marks a record that has these fields;
* an exact JSON copy of the original metadata is stored under `wardowl_metadata`, and search
  results are rebuilt from that copy, never from what Chroma returns alongside it. The retriever's
  re-check therefore always sees the true permissions.

Field names, in metadata and in filters, may not contain `::`, and `wardowl_metadata` is reserved:
either would address a list key or the JSON copy rather than a field. Values other than strings
and integers (booleans, floats, nested objects) are kept in the JSON copy only, which matches the
reference semantics: no filter ever matches them.

A record without that copy, or whose copy is not JSON text for an object, carries no permissions.
A search with a filter applies the filter to each hit's copy (see `ChromaBackend.search`), so such
a record is dropped there and never reaches the retriever, which does not count it; a search
without one returns it with empty metadata, and the retriever's re-check denies it. needtoknow 1.x
kept the copy under `needtoknow_metadata`: a search that returns a record holding that key and no
`wardowl_metadata` raises `ValueError`, naming the upgrade step, instead of reading every such
record as carrying no permissions.

How a list is searched
----------------------
Chroma 1.5.9 tests each clause of a `where` for every record, and has no index on booleans. One
clause per value of the filter therefore took 21 seconds for a list of 300 documents on 200,000
chunks, and 82 for a subject in 300 groups. `$in` on a string field uses an index and is one clause
however many values it lists, so a search asks each position in use instead:
`allowed_groups::0 $in [...]`, `allowed_groups::1 $in [...]`.

How many positions are in use differs by collection. The backend learns it: every search also lets
through the chunks whose list is longer than the positions it asked, and applies the filter to
the hits itself, as always. A filter has no negation, so a condition that is too wide loses
nothing: when `k` of the hits match, they are the nearest that match. When fewer do, the search
asks for more hits, then for more positions, and the backend remembers how many it needed.

Records written by wardowl 3.10 and before have no positions. While a collection holds one, its
lists are searched one clause per value, which finds the records of every version.
`ChromaBackend.upgrade` gives old records the new fields.

How large a filter Chroma is sent, and why
------------------------------------------
Chroma 1.5 turns a `where` into one SQLite statement. Each `$and` and `$or` becomes a chain of
binary ANDs or ORs, one per clause, and SQLite refuses an expression more than 1,000 deep, so a
flat `$or` for a subject in about 1,000 groups failed every search. With 40,000 groups, a search
through chromadb 1.5.9's embedded client ended the Python process with SIGSEGV, without an
exception. So:

* every `$and` and `$or` holds at most 16 clauses, nested as a balanced tree, which keeps the
  expression shallow (see `_join`);
* a `where` is sent only while it stays within bounds far below what Chroma and SQLite refuse or
  crash on (see `_MAX_PARAMETERS`). `filter_to_where` raises `FilterTooLarge` beyond them, and
  `ChromaBackend.search` then sends only the part of the filter that fits, if any, and applies the
  whole filter to the candidates itself.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from wardowl.backends._errors import required
from wardowl.filters import And, Filter, In, Or, _is_value, _ordered, matches
from wardowl.types import Document, Hit, Query

__all__ = ["JSON_KEY", "ChromaBackend", "FilterTooLarge", "filter_to_where"]

Embed = Callable[[str], Sequence[float]]

_log = logging.getLogger(__name__)

JSON_KEY = "wardowl_metadata"
"""Reserved field holding the exact JSON copy of a chunk's metadata."""

_LEGACY_JSON_KEY = "needtoknow_metadata"  # where needtoknow 1.x kept the JSON copy

_SEP = "::"
_LISTS = (list, tuple, set, frozenset)
_DEFAULT_BATCH = 1000  # records per write when the collection's client reports no maximum
_DEFAULT_FALLBACK = 1000  # candidates of a search whose filter is too large to send whole
_JOINS = ("$and", "$or")
_LAYOUT_KEY = "wardowl::layout"  # on each record whose lists are written out by position too
_LAYOUT = 2
_SLOTS = 64  # the longest list that is written out by position
_LAYOUT_SECONDS = 300.0  # how long a search relies on what it last learned about records without the mark
# One clause on a boolean field reads the whole metadata table, which took as long as this many
# positions did (200,000 chunks): a filter of few values on long lists is asked value by value.
_POSITIONS_PER_VALUE = 8

# Chroma 1.5 renders a `where` as SQL in rust/segment/src/sqlite_metadata.rs (chroma-core/chroma,
# tag 1.5.9). `CompositeExpression::eval` starts from a bound `true` (`$and`) or `false` (`$or`)
# and folds in one child at a time, `Expr::expr(expr).or(child.eval())`, which SQLite parses as a
# left-deep chain: its depth grows by one per clause. A child that is itself an `$and` or `$or` is
# the right operand of its binary operator, which sea-query (0.32, `binary_expr`) writes in
# parentheses, so it stays a subtree of its own. A tree of nodes of at most `_FANOUT` clauses is
# therefore at most `_FANOUT` deep per level, and the levels grow with the logarithm of the number
# of clauses. Chroma's client refuses an `$and` or `$or` of fewer than two clauses.
_FANOUT = 16

# The bounds a `where` must keep to be sent. SQLite refuses an expression more than 1,000 deep and,
# by default, a statement with more than 32,766 parameters (https://sqlite.org/limits.html,
# SQLITE_MAX_EXPR_DEPTH and SQLITE_MAX_VARIABLE_NUMBER); Chroma binds every value as a parameter.
# Chroma's Rust core parses the JSON with serde_json, which refuses more than 128 levels of nesting
# (`remaining_depth: 128` in serde_json's de.rs); each `$and` or `$or` is two. With chromadb 1.5.9's
# embedded client, the flat `$or` of a subject in 10,000 groups (an expression 10,000 deep, about
# 30,000 parameters) was refused with an error, and that of a subject in 40,000 groups (2.66 million
# characters) ended the process with SIGSEGV, for a reason not established. Each bound below is
# about half or less of the limit it keeps clear of, and a third or less of what failed.
_MAX_DEPTH = 250
_MAX_PARAMETERS = 10_000
# Without a clause per value, a `where` is a few long `$in` lists. It may come closer to SQLite's
# limit, which counts exactly these values and a few for the statement around them.
_MAX_IN_PARAMETERS = 30_000
_MAX_NESTING = 32
_MAX_CHARACTERS = 500_000
# The depth of one comparison: Chroma writes it as `id IN (SELECT id FROM embedding_metadata WHERE
# key = ? AND key IS NOT NULL AND <value test>)`, about five levels; the rest is for the statement
# around the `where`.
_LEAF_DEPTH = 10


class FilterTooLarge(ValueError):
    """The filter's `where` is larger than wardowl sends to Chroma.

    Raised by `filter_to_where`. `ChromaBackend.search` does not raise it: it sends the part of the
    filter that fits, if any, and applies the whole filter to the candidates itself.
    """


def _entry(value: str | int) -> str:
    """A list's value as text, with its type: "s:7" for "7" and "i:7" for 7."""
    return f"{'i' if isinstance(value, int) else 's'}:{value}"


def _flat_key(field: str, value: str | int) -> str:
    return f"{field}{_SEP}{_entry(value)}"


def _join(op: str, parts: list[dict[str, Any]]) -> dict[str, Any]:
    """`parts` joined by `op` ("$and" or "$or"): a balanced tree of nodes of 2 to `_FANOUT` clauses.

    A flat node of n clauses makes Chroma's SQL n levels deep (see `_FANOUT`); this tree adds at
    most `_FANOUT` levels per level of nodes: about 50 in all for a thousand clauses, 70 for 50,000.
    """
    while len(parts) > _FANOUT:
        count = len(parts)
        nodes = -(-count // _FANOUT)  # the fewest nodes of at most _FANOUT clauses, as even as can be
        chunks = [parts[i * count // nodes : (i + 1) * count // nodes] for i in range(nodes)]
        parts = [chunk[0] if len(chunk) == 1 else {op: chunk} for chunk in chunks]  # one: only with a fan-out of 2
    return parts[0] if len(parts) == 1 else {op: parts}


class _Cost(NamedTuple):
    """Upper bounds on what Chroma 1.5's SQLite query makes of a `where`."""

    depth: int  # of the SQL expression
    parameters: int  # values bound into the statement
    nesting: int  # levels of $and and $or
    characters: int  # of the JSON that chromadb's client hands to its Rust core (`json.dumps(where)`)

    def fits(self, parameters: int = _MAX_PARAMETERS) -> bool:
        return (
            self.depth <= _MAX_DEPTH
            and self.parameters <= parameters
            and self.nesting <= _MAX_NESTING
            and self.characters <= _MAX_CHARACTERS
        )


def _leaf_cost(leaf: dict[str, Any]) -> _Cost:
    """The cost of one comparison: `$in` on a field, `$eq: True` on a list key, `$gt` on a list's length."""
    test = next(iter(leaf.values()))
    values = test.get("$in")
    if "$gt" in test:  # an integer, as in `$in`
        depth, parameters = _LEAF_DEPTH + 1, 4
    elif values is None:  # the key, and True
        depth, parameters = _LEAF_DEPTH, 2
    elif isinstance(values[0], str):  # the key, and each value
        depth, parameters = _LEAF_DEPTH, 1 + len(values)
    else:  # integers are tested against the float column too: twice that, joined by one more OR
        depth, parameters = _LEAF_DEPTH + 1, 2 + 2 * len(values)
    return _Cost(depth, parameters, 0, len(json.dumps(leaf)))


def _node_cost(op: str, costs: Sequence[_Cost]) -> _Cost:
    """The cost of an `op` node over clauses of these costs. The chain Chroma writes holds one
    binary operator per clause and a bound `true` or `false`, and its first clause is the deepest."""
    return _Cost(
        depth=len(costs) + max(c.depth for c in costs),
        parameters=1 + sum(c.parameters for c in costs),
        nesting=1 + max(c.nesting for c in costs),
        characters=len(json.dumps({op: []})) + sum(c.characters for c in costs) + 2 * (len(costs) - 1),
    )


def _measure(where: dict[str, Any]) -> _Cost:
    op, body = next(iter(where.items()))
    return _node_cost(op, [_measure(c) for c in body]) if op in _JOINS else _leaf_cost(where)


def _within(where: dict[str, Any]) -> tuple[dict[str, Any], _Cost] | None:
    """`where` and its cost when it fits the bounds. Otherwise a weaker condition that every chunk
    `where` matches also meets, and that fits, or None when this finds none.

    A clause of an `$and` is such a condition, and so is an `$or` of one for each of its clauses.
    """
    op, body = next(iter(where.items()))
    if op not in _JOINS:
        cost = _leaf_cost(where)
        return (where, cost) if cost.fits() else None
    chosen: list[tuple[dict[str, Any], _Cost]] = []
    for child in body:
        part = _within(child)
        if op == "$or":
            # A chunk can match through any clause, so each needs a condition, and together they must fit.
            if part is None:
                return None
            chosen.append(part)
        elif part is not None and (not chosen or _node_cost(op, [c for _, c in [*chosen, part]]).fits()):
            # Each clause of an $and holds for every chunk it matches: keep, in order, those that fit together.
            chosen.append(part)
    if not chosen:
        return None
    if len(chosen) == 1:
        return chosen[0]
    cost = _node_cost(op, [c for _, c in chosen])
    if not cost.fits():
        return None  # an $or whose conditions do not fit together
    kept = [w for w, _ in chosen]
    same = len(kept) == len(body) and all(a is b for a, b in zip(kept, body, strict=True))
    return (where if same else {op: kept}), cost


def filter_to_where(f: Filter) -> dict[str, Any]:
    """Translate a filter into a Chroma `where` document.

    `In` becomes `$in` on the scalar field (one clause per value type, since Chroma's `$in` lists
    are single-typed) plus an equality test on each value's list key. `$and` and `$or` hold at most
    16 clauses each, nested as a balanced tree, since Chroma's SQL is one level deeper per clause.
    Raises `NothingMatches` when nothing can match, as Chroma reads an empty `where` as "match
    everything"; `ValueError` for a field name containing `::` or equal to `wardowl_metadata`,
    which would address the stored list keys or the JSON copy rather than a metadata field; and
    `FilterTooLarge` for a `where` beyond the bounds Chroma is sent: 10,000 bound SQL parameters
    (about 3,200 groups with short names), an SQL expression 250 deep, 32 levels of `$and` and
    `$or`, or 500,000 characters of JSON.
    """
    where = required(_where(f))
    cost = _measure(where)
    if not cost.fits():
        raise FilterTooLarge(
            f"the filter's where is too large to send to Chroma: {cost.parameters:,} SQL parameters "
            f"(at most {_MAX_PARAMETERS:,}), an expression {cost.depth} deep (at most {_MAX_DEPTH}), "
            f"{cost.nesting} levels of $and and $or (at most {_MAX_NESTING}), {cost.characters:,} "
            f"characters (at most {_MAX_CHARACTERS:,})"
        )
    return where


_Values = Sequence[str | int]
_Clauses = list[dict[str, Any]]


def _by_value(field: str, values: _Values) -> _Clauses:
    """The clauses that find the lists of `field` holding one of `values`, one per value."""
    return [{_flat_key(field, v): {"$eq": True}} for v in values]


def _scalars_only(field: str, values: _Values) -> _Clauses:
    return []


def _where(f: Filter, lists: Callable[[str, _Values], _Clauses] = _by_value) -> dict[str, Any] | None:
    """The Chroma `where` document, or `None` when nothing can match. `lists` gives the clauses
    that search the lists of a field."""
    if isinstance(f, In):
        if _SEP in f.field or f.field == JSON_KEY:
            raise ValueError(f"field {f.field!r} cannot be filtered in Chroma (contains '::', or is {JSON_KEY!r})")
        values = _ordered(f.values)
        if not values:
            return None
        clauses: list[dict[str, Any]] = []
        for kind in (int, str):
            same = [v for v in values if isinstance(v, kind)]
            if same:
                clauses.append({f.field: {"$in": same}})
        clauses += lists(f.field, values)
        return _join("$or", clauses)
    if isinstance(f, And):
        found = [_where(c, lists) for c in f.clauses]
        parts = [p for p in found if p is not None]
        return _join("$and", parts) if len(parts) == len(found) else None
    if isinstance(f, Or):
        parts = [p for p in (_where(c, lists) for c in f.clauses) if p is not None]
        return _join("$or", parts) if parts else None
    raise TypeError(f"not a filter: {f!r}")


def _where_by_position(f: Filter, longest: Mapping[str, float]) -> dict[str, Any] | None:
    """A `where` that searches the first `longest[field]` positions of each list (none for a field
    not named there), and that also holds for every chunk with a longer list in such a field. `None`
    when it would be larger than Chroma is sent. Every chunk `f` matches meets it; others may."""
    limit = _MAX_IN_PARAMETERS

    def lists(field: str, values: _Values) -> _Clauses:
        nonlocal limit
        most = longest.get(field, 0)
        if most > _POSITIONS_PER_VALUE * len(values):
            limit = _MAX_PARAMETERS
            return _by_value(field, values)
        entries = [_entry(v) for v in values]
        positions: _Clauses = [{f"{field}{_SEP}{i}": {"$in": entries}} for i in range(int(most))]
        return [*positions, {f"{field}{_SEP}n": {"$gt": int(most)}}]

    where = _where(f, lists)
    return where if where is not None and _measure(where).fits(limit) else None


def _fields(f: Filter) -> set[str]:
    return {f.field} if isinstance(f, In) else set().union(*(_fields(c) for c in f.clauses))


def _entries(value: Any) -> list[str]:
    """The values of a list that a filter can match, as text with their type, each once."""
    return list(dict.fromkeys(_entry(v) for v in value if _is_value(v))) if isinstance(value, _LISTS) else []


def _list_keys(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Every field wardowl derives from a chunk's lists, and the mark that says they are there."""
    keys: dict[str, Any] = {_LAYOUT_KEY: _LAYOUT}
    for field, value in metadata.items():
        entries = _entries(value)
        if entries:
            keys[f"{field}{_SEP}n"] = len(entries)
        if len(entries) <= _SLOTS:
            keys.update({f"{field}{_SEP}{i}": entry for i, entry in enumerate(entries)})
        keys.update({f"{field}{_SEP}{entry}": True for entry in entries})
    return keys


def _encode_metadata(doc_id: str, metadata: Mapping[str, Any]) -> dict[str, Any]:
    for key in metadata:
        if not isinstance(key, str) or not key or _SEP in key or key == JSON_KEY:
            raise ValueError(f"{doc_id}: metadata key {key!r} is not allowed (no '::', not {JSON_KEY!r})")
    try:
        stored: dict[str, Any] = {JSON_KEY: json.dumps(dict(metadata), sort_keys=True)}
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{doc_id}: metadata must be JSON-serialisable: {exc}") from exc
    return {**stored, **{key: value for key, value in metadata.items() if _is_value(value)}, **_list_keys(metadata)}


def _decode_metadata(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    # Records written by something other than wardowl have no trusted copy: treat them as carrying
    # no permissions, as a copy that is not a JSON object does. Under a filter, `search` then drops
    # them; without one, the retriever's re-check denies them.
    if stored and JSON_KEY not in stored and isinstance(stored.get(_LEGACY_JSON_KEY), str):
        raise ValueError(
            f"Chroma record written by needtoknow 1.x (it holds {_LEGACY_JSON_KEY!r} and no {JSON_KEY!r}), "
            "whose permissions wardowl cannot read: write the chunks into a new collection with wardowl, "
            "switch to it, then drop this one, as the upgrading guide says (From needtoknow 1.x to "
            "wardowl 2.0, step 2: https://muzakkirhussain011.github.io/wardowl/upgrading.html)"
        )
    if not stored or not isinstance(stored.get(JSON_KEY), str):
        return {}
    try:
        metadata = json.loads(stored[JSON_KEY])
    except ValueError:
        return {}
    return metadata if isinstance(metadata, dict) else {}


def _correction(stored: Mapping[str, Any]) -> dict[str, Any]:
    """What to change in a record's metadata so that its list fields follow from its JSON copy."""
    metadata = _decode_metadata(stored)
    wanted = _list_keys(metadata)
    # A record without a readable copy is not wardowl's: it gets the mark, and keeps what it has.
    extra = [key for key in stored if _SEP in key and key not in wanted] if metadata else []
    return {**dict.fromkeys(extra), **{key: value for key, value in wanted.items() if stored.get(key) != value}}


def _max_batch_size(collection: Any) -> int:
    """The most records Chroma accepts in one call, as the collection's client reports it, or
    `_DEFAULT_BATCH` when the collection does not say."""
    client = getattr(collection, "_client", None)
    ask = getattr(client, "get_max_batch_size", None)
    size: object = ask() if callable(ask) else None
    if isinstance(size, int) and not isinstance(size, bool) and size >= 1:
        return size
    return _DEFAULT_BATCH


class ChromaBackend:
    """Search a Chroma collection with the permission filter applied by Chroma.

    If `embed` is given, queries and added documents are embedded with it; otherwise the
    collection's own embedding function is used. A `Query` with a vector is searched with that
    vector. Scores are `1 - distance`, so create the collection with cosine distance for scores in
    [-1, 1].

    `add`, `delete` and `set_metadata` send at most `batch_size` records per call, since Chroma
    refuses larger batches. By default it is the client's own maximum (`get_max_batch_size()`,
    about 5,400 for a local client), or 1,000 when the collection does not report one. Each write is
    checked whole before the first batch is sent; a store that fails part way leaves the batches
    before it written.

    A filter of many values, such as the groups of a subject or the documents an authorization
    service names, is searched by position (see "How a list is searched" above) when every record
    was written by wardowl 3.11 or later, or by `upgrade`. Call `upgrade` once on a collection that
    an earlier version filled; until then, such a search takes as long as it did.

    A filter whose `where` is too large for Chroma, such as that of a subject in tens of thousands
    of groups, is never sent whole: Chroma refuses a large one, and a larger one crashed the
    process. The search then sends only the part of it every match must meet
    and that fits (a tenant, say), or no `where` at all, asks for `fallback_candidates` chunks (or
    `k`, if more), and applies the filter to them itself. It never returns a chunk the filter
    excludes, but can return fewer than `k` hits, or none, though more chunks match.
    """

    supports_filters = True

    def __init__(
        self,
        collection: Any,
        embed: Embed | None = None,
        *,
        batch_size: int | None = None,
        fallback_candidates: int = _DEFAULT_FALLBACK,
    ) -> None:
        if batch_size is not None and batch_size < 1:
            raise ValueError("batch_size must be positive")
        if fallback_candidates < 1:
            raise ValueError("fallback_candidates must be positive")
        self.collection = collection
        self.embed = embed
        self.batch_size = batch_size if batch_size is not None else _max_batch_size(collection)
        self.fallback_candidates = fallback_candidates
        # For each field, how many positions of its lists a search asks; infinite when lists longer
        # than `_SLOTS` are too many to pass over. Learned by `_learn`, never lowered.
        self._longest: dict[str, float] = {}
        self._all_marked = False  # whether every record had the mark when `_lists_have_positions` last asked
        self._ask_again = -math.inf
        self._warned = False

    def _batches(self, count: int) -> range:
        """The start of each batch of `count` records."""
        return range(0, count, self.batch_size)

    def add(self, documents: Iterable[Document], embeddings: Iterable[Sequence[float]] | None = None) -> None:
        docs = list(documents)
        if not docs:
            return
        vectors = None
        if embeddings is not None:
            vectors = [list(map(float, v)) for v in embeddings]
            if len(vectors) != len(docs):
                raise ValueError("one embedding per document is required")
        elif self.embed is not None:
            vectors = [list(map(float, self.embed(d.text))) for d in docs]
        # The last version of each id wins, as it would in sequence.
        keep = sorted({d.id: i for i, d in enumerate(docs)}.values())
        # Every record is encoded, and so checked, before the first batch is written.
        ids = [docs[i].id for i in keep]
        texts = [docs[i].text for i in keep]
        metadatas = [_encode_metadata(docs[i].id, docs[i].metadata) for i in keep]
        chosen = None if vectors is None else [vectors[i] for i in keep]
        for start in self._batches(len(keep)):
            end = start + self.batch_size
            records: dict[str, Any] = {
                "ids": ids[start:end],
                "documents": texts[start:end],
                "metadatas": metadatas[start:end],
            }
            if chosen is not None:
                records["embeddings"] = chosen[start:end]
            self._replace(records)

    def _replace(self, records: dict[str, Any]) -> None:
        # Delete, then add: a replaced chunk keeps none of its old metadata keys, whatever an
        # update would merge.
        self.collection.delete(ids=records["ids"])
        self.collection.add(**records)

    def set_metadata(self, metadata: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
        """Replace the metadata of stored chunks, keeping their text and vectors. Ids not stored are ignored.

        An update, which Chroma applies to stored records only: a chunk deleted meanwhile is not
        recreated, and its text and vector are never read and written back. Keys of the stored
        metadata that the new one lacks are removed (set to None), so no old list key survives.
        The read and the update are two calls, so an `add` between them can leave list keys the
        update does not know of; `search` checks each hit's JSON copy against the filter, so such a
        key never makes a chunk match.

        Returns the ids whose records hold the new metadata when the call reads them back after
        the update. Chroma's update logs an id it does not find and returns nothing, so a chunk
        deleted between the first read and the update is told apart only by that second read.
        """
        encoded = {doc_id: _encode_metadata(doc_id, new) for doc_id, new in metadata.items()}
        names = list(encoded)
        changed: set[str] = set()
        for start in self._batches(len(names)):
            stored = self.collection.get(ids=names[start : start + self.batch_size], include=["metadatas"])
            found = list(stored["ids"])
            if not found:
                continue
            updates: list[dict[str, Any]] = []
            for doc_id, old in zip(found, stored["metadatas"], strict=True):
                new = encoded[doc_id]
                updates.append({**{key: None for key in old or {} if key not in new}, **new})
            self.collection.update(ids=found, metadatas=updates)
            after = self.collection.get(ids=found, include=["metadatas"])
            for doc_id, now in zip(after["ids"], after["metadatas"], strict=True):
                if (now or {}).get(JSON_KEY) == encoded[doc_id][JSON_KEY]:
                    changed.add(doc_id)
        return frozenset(changed)

    def delete(self, ids: Iterable[str]) -> frozenset[str]:
        """Remove chunks by id. Ids not stored are ignored.

        Returns the ids that were stored, as a read just before each batch's delete finds them;
        none of them is stored once the delete has run. Chroma's delete reports no ids, so a chunk
        that another writer deletes between that read and the delete is among them too.
        """
        chosen = list(dict.fromkeys(ids))
        removed: set[str] = set()
        for start in self._batches(len(chosen)):
            batch = chosen[start : start + self.batch_size]
            removed.update(self.collection.get(ids=batch, include=[])["ids"])
            self.collection.delete(ids=batch)
        return frozenset(removed)

    def upgrade(self) -> int:
        """Give records that wardowl 3.10 or earlier wrote the fields that make filters of many
        values fast, and return how many were changed.

        Every record's list fields are compared with its JSON copy and corrected where they differ.
        Text, vectors and the copy itself are left as they are, so what each chunk's permissions
        allow does not change. Searches may run meanwhile. Other writers may too if they run
        wardowl 3.11 or later: a chunk whose copy changed while this wrote is done again. Call it
        again if it was interrupted, or after an earlier version has written to the collection.
        """
        names = list(self.collection.get(include=[])["ids"])
        changed: set[str] = set()
        for start in self._batches(len(names)):
            stored = self._metadatas(names[start : start + self.batch_size])
            while stored:
                changes = {doc_id: change for doc_id, old in stored.items() if (change := _correction(old))}
                if not changes:
                    break
                self.collection.update(ids=list(changes), metadatas=list(changes.values()))
                changed.update(changes)
                # Another writer's list fields, written just before this update, are overwritten with
                # those of the copy read before: read again, and correct what changed.
                after = self._metadatas(list(changes))
                stored = {i: now for i, now in after.items() if now.get(JSON_KEY) != stored[i].get(JSON_KEY)}
        self._ask_again = -math.inf
        return len(changed)

    def _metadatas(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        found = self.collection.get(ids=ids, include=["metadatas"])
        return {i: dict(m or {}) for i, m in zip(found["ids"], found["metadatas"], strict=True)}

    def _lists_have_positions(self) -> bool:
        """Whether every record has the mark, as last asked within `_LAYOUT_SECONDS`."""
        now = time.monotonic()
        if now >= self._ask_again:
            unmarked = self.collection.get(where={_LAYOUT_KEY: {"$ne": _LAYOUT}}, limit=1, include=[])["ids"]
            self._all_marked = not unmarked
            if unmarked and not self._warned:
                self._warned = True
                _log.warning(
                    "the Chroma collection holds chunks that wardowl 3.10 or earlier wrote: searches with many values "
                    "in the filter stay slow until ChromaBackend.upgrade() has run once"
                )
            self._ask_again = now + _LAYOUT_SECONDS
        return self._all_marked

    def _learn(self, f: Filter, hits: Sequence[Hit]) -> bool:
        """Raise the positions asked to the longest list among `hits`; whether that changed any."""
        raised = False
        for field in _fields(f):
            known = self._longest.get(field, 0)
            seen = max((len(_entries(h.metadata.get(field))) for h in hits), default=0)
            if seen > known:
                self._longest[field] = seen if seen <= _SLOTS else _SLOTS if known < _SLOTS else math.inf
                raised = True
        return raised

    def _by_position(
        self, ask: Callable[[int, dict[str, Any] | None], list[Hit]], k: int, f: Filter
    ) -> list[Hit] | None:
        """The nearest hits that `f` matches, found through the lists' positions (see "How a list is
        searched" above), or None when that finds too few and cannot tell whether there are more."""
        fetch = min(4 * k, k + 100)  # some to spare for longer lists that the filter does not match
        most = max(fetch, self.fallback_candidates)
        while (where := _where_by_position(f, self._longest)) is not None:
            hits = ask(fetch, where)
            found = [h for h in hits if matches(f, h.metadata)]
            if len(found) >= k or len(hits) < fetch:
                return found
            if fetch < most:
                fetch = most
            elif not self._learn(f, hits):
                break
        return None

    def search(self, query: str | Query, k: int, filter: Filter | None = None) -> list[Hit]:
        q = Query.of(query)
        # Also refuses the field names that are reserved.
        possible = filter is None or _where(filter, _scalars_only) is not None
        if k < 1 or not possible or self.collection.count() == 0:
            return []  # nothing asked for, nothing can match, or nothing stored
        embedded: dict[str, Any]
        if q.vector is not None or self.embed is not None:
            embedded = {"query_embeddings": [q.embedded(self.embed)]}
        else:
            embedded = {"query_texts": [q.keywords()]}  # the collection's embedding function embeds it

        def ask(count: int, where: dict[str, Any] | None) -> list[Hit]:
            condition = {} if where is None else {"where": where}
            include = ["documents", "metadatas", "distances"]
            result = self.collection.query(n_results=count, include=include, **embedded, **condition)
            rows = zip(
                result["ids"][0], result["documents"][0], result["metadatas"][0], result["distances"][0], strict=True
            )
            return [Hit(i, t or "", 1.0 - float(d), _decode_metadata(m)) for i, t, m, d in rows]

        if filter is None:
            hits = ask(k, None)
        else:
            positioned = self._by_position(ask, k, filter) if self._lists_have_positions() else None
            hits = self._by_values(ask, k, filter) if positioned is None else positioned
        hits.sort(key=lambda h: (-h.score, h.id))
        return hits[:k]

    def _by_values(self, ask: Callable[[int, dict[str, Any] | None], list[Hit]], k: int, f: Filter) -> list[Hit]:
        """The nearest hits that `f` matches, found through one clause per value: the records of every version."""
        where = required(_where(f))
        fitted = _within(where)
        whole = fitted is not None and fitted[0] is where
        # Too large to send whole (see _MAX_PARAMETERS): search under the part every match must meet
        # that fits, or under none, and apply the filter to the candidates below.
        hits = ask(k if whole else max(k, self.fallback_candidates), None if fitted is None else fitted[0])
        # Chroma matched its own fields, which can disagree with the JSON copy: an `add` landing
        # between `set_metadata`'s read and update leaves the list keys it wrote, which the update
        # does not know to remove. Only hits whose true metadata the filter matches count.
        return [h for h in hits if matches(f, h.metadata)]
