from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from hypothesis import strategies as st

from wardowl import And, Document, Filter, Hit, In, InMemoryBackend, Or, Subject, matches, testing

USERS = ["alice", "bob", "carol", "dave", "erin"]
GROUPS = ["eng", "hr", "sales", "finance", "legal"]
WORDS = ["policy", "leave", "salary", "incident", "deploy", "vendor", "budget", "report", "travel", "access"]


def may_read(subject: Subject, doc: Document | Hit) -> bool:
    """Independent oracle for the metadata ACL model, written without the library's filter code."""
    users = doc.metadata.get("allowed_users") or []
    groups = doc.metadata.get("allowed_groups") or []
    return subject.id in users or "*" in groups or bool(set(groups) & subject.groups)


@st.composite
def corpora(draw, max_size: int = 40) -> list[Document]:
    n = draw(st.integers(min_value=0, max_value=max_size))
    docs = []
    for i in range(n):
        words = draw(st.lists(st.sampled_from(WORDS), min_size=1, max_size=8))
        metadata = {}
        if draw(st.booleans()):
            metadata["allowed_users"] = draw(st.lists(st.sampled_from(USERS), max_size=3, unique=True))
        if draw(st.booleans()):
            metadata["allowed_groups"] = draw(st.lists(st.sampled_from([*GROUPS, "*"]), max_size=3, unique=True))
        docs.append(Document(f"doc-{i:03d}", " ".join(words), metadata))
    return docs


subjects = st.builds(
    Subject,
    st.sampled_from(USERS),
    st.sets(st.sampled_from(GROUPS), max_size=3),
)
queries = st.lists(st.sampled_from(WORDS), min_size=1, max_size=3).map(" ".join)


def oracle_top_k(docs: Sequence[Document], subject: Subject, query: str, k: int) -> list[str]:
    """The correct answer: the top k of the documents the subject may read."""
    readable = InMemoryBackend([d for d in docs if may_read(subject, d)])
    return [h.id for h in readable.search(query, k)]


class FilterIgnoringBackend(InMemoryBackend):
    """A buggy backend that claims to support filters but ignores them."""

    def search(self, query, k, filter=None):
        return super().search(query, k, None)


HashingEmbedder = testing.HashingEmbedder  # the public test embedder; the tests use the same one


# ---- conformance: random metadata and filters ------------------------------------------------
# Every backend must return exactly the documents `wardowl.filters.matches` says match.

FIELDS = ["team", "level", "allowed_users", "allowed_groups", "tags"]
VALUES = ["a", "b", "c", 1, 2]
QUERY = "doc"  # every conformance document contains it, so keyword scoring never drops one

_scalars = st.sampled_from(VALUES)
_field_values = st.one_of(
    _scalars,
    st.booleans(),  # never matched by any filter: filters only hold strings and integers
    st.lists(st.sampled_from(["a", "b", "c"]), max_size=3, unique=True),
    st.lists(st.sampled_from([1, 2, 3]), max_size=3, unique=True),
)


@st.composite
def labelled_docs(draw, max_size: int = 20) -> list[Document]:
    n = draw(st.integers(min_value=0, max_value=max_size))
    docs = []
    for i in range(n):
        keys = draw(st.lists(st.sampled_from(FIELDS), max_size=4, unique=True))
        metadata = {key: draw(_field_values) for key in keys}
        words = draw(st.lists(st.sampled_from(WORDS), max_size=4))
        docs.append(Document(f"doc-{i:03d}", " ".join(["doc", *words]), metadata))
    return docs


_in_filters = st.builds(In, st.sampled_from(FIELDS), st.lists(_scalars, max_size=3))
filters = st.recursive(
    _in_filters,
    lambda children: st.one_of(
        st.lists(children, min_size=1, max_size=3).map(lambda cs: And(*cs)),
        st.lists(children, min_size=1, max_size=3).map(lambda cs: Or(*cs)),
    ),
    max_leaves=6,
)


def expected_ids(docs: Sequence[Document], f: Filter) -> set[str]:
    return {d.id for d in docs if matches(f, d.metadata)}


def long_value_outcomes(make: Callable[[Sequence[Document]], Any], values: Mapping[str, str]) -> dict[str, str]:
    """What a store does with long permission values, by label.

    For each value, `make` stores two chunks: one whose `allowed_groups` holds the value, and one
    whose value differs from it only in its last character, so a store that cuts terms short
    gives both the same term. Then `set_metadata` gives the first chunk a third such value. The
    outcome is "found" when a filtered search for each value returns its own chunk alone, before
    and after the change; otherwise it says what came back, or what the write or the search raised.
    """
    outcomes: dict[str, str] = {}
    for label, value in values.items():
        near, changed = (value[:-1] + c for c in ("hi" if value[-1] not in "hi" else "jk"))
        docs = [
            Document("long", f"{QUERY} leave", {"allowed_groups": [value]}),
            Document("near", f"{QUERY} leave", {"allowed_groups": [near]}),
        ]
        expected = {value: ["long"], near: ["near"]}
        try:
            backend = make(docs)
        except Exception as e:  # what the store does is what is measured
            outcomes[label] = f"the write raised {type(e).__name__}: {str(e)[:400]}"
            continue
        try:
            found = {v: [h.id for h in backend.search(QUERY, 5, In("allowed_groups", [v]))] for v in expected}
            if found == expected:
                backend.set_metadata({"long": {"allowed_groups": [changed]}})
                expected = {value: [], changed: ["long"]}
                found = {v: [h.id for h in backend.search(QUERY, 5, In("allowed_groups", [v]))] for v in expected}
        except Exception as e:
            outcomes[label] = f"the search or set_metadata raised {type(e).__name__}: {str(e)[:400]}"
            continue
        if found == expected:
            outcomes[label] = "found"
        else:
            outcomes[label] = f"filters on the values returned {list(found.values())}, not {list(expected.values())}"
    return outcomes


def chroma_where_matches(where: dict[str, Any], stored: dict[str, Any], fanout: int = 16) -> bool:
    """Chroma's reading of a `where` that wardowl wrote, against a record's stored metadata.

    Written from Chroma's documented operators, not from wardowl's filter code: `$and` and `$or`;
    `$in`, `$eq` and `$gt`, which compare values of the same type only; and `$ne`, which also holds
    for a record without the field. It also checks the shape Chroma needs: every `$and` and `$or`
    holds 2 to `fanout` clauses.
    """
    ((key, test),) = where.items()
    if key in ("$and", "$or"):
        assert 2 <= len(test) <= fanout, f"{key} of {len(test)} clauses"
        found = [chroma_where_matches(c, stored, fanout) for c in test]  # every clause, to check every node
        return all(found) if key == "$and" else any(found)
    ((op, operand),) = test.items()
    if op == "$ne":
        return key not in stored or stored[key] != operand
    if key not in stored:
        return False
    value = stored[key]
    if op == "$gt":
        return type(value) is int and value > operand
    if op == "$in":
        return any(type(value) is type(v) and value == v for v in operand)
    assert op == "$eq" and operand is True
    return value is True


def chroma_metadata_of_3_10(metadata: dict[str, Any]) -> dict[str, Any]:
    """What wardowl 3.10 and before stored in Chroma for a chunk's metadata: a flag for each value
    of a list, and no positions, lengths or mark."""
    stored: dict[str, Any] = {"wardowl_metadata": json.dumps(metadata, sort_keys=True)}
    for field, value in metadata.items():
        if isinstance(value, list):
            for item in value:
                if isinstance(item, (str, int)) and not isinstance(item, bool):
                    stored[f"{field}::{'i' if isinstance(item, int) else 's'}:{item}"] = True
        elif isinstance(value, (str, int)) and not isinstance(value, bool):
            stored[field] = value
    return stored


class SearchableChroma:
    """Enough of a Chroma collection to search: it answers with the stored records a `where` admits,
    in order of id and all at distance 0.5, and keeps each query's `where` and `n_results`."""

    def __init__(self):
        self.records = {}
        self.queries = []

    def count(self):
        return len(self.records)

    def add(self, ids, documents, metadatas, embeddings=None):
        for doc_id, text, metadata in zip(ids, documents, metadatas, strict=True):
            self.records[doc_id] = (text, dict(metadata))

    def delete(self, ids):
        for doc_id in ids:
            self.records.pop(doc_id, None)

    def get(self, include, ids=None, where=None, limit=None):
        found = [doc_id for doc_id in (self.records if ids is None else ids) if doc_id in self.records]
        found = [i for i in found if where is None or chroma_where_matches(where, self.records[i][1])][:limit]
        return {"ids": found, "metadatas": [dict(self.records[doc_id][1]) for doc_id in found]}

    def update(self, ids, metadatas):
        for doc_id, new in zip(ids, metadatas, strict=True):
            if doc_id in self.records:
                text, old = self.records[doc_id]
                self.records[doc_id] = (text, {k: v for k, v in {**old, **new}.items() if v is not None})

    def query(self, n_results, include, where=None, **embedded):
        self.queries.append({"where": where, "n_results": n_results})
        found = [i for i in sorted(self.records) if where is None or chroma_where_matches(where, self.records[i][1])]
        found = found[:n_results]
        return {
            "ids": [found],
            "documents": [[self.records[i][0] for i in found]],
            "metadatas": [[self.records[i][1] for i in found]],
            "distances": [[0.5] * len(found)],
        }
