"""LanceDB backend: the permission filter runs inside LanceDB's vector search, before ranking.

Install with `pip install "wardowl[lancedb]"`. LanceDB is embedded: open a table with
`lancedb.connect(...)` on a local directory or object storage and pass it in. `create_table` makes a
table with the columns this backend uses; `create_indexes` adds the scalar indexes once data is
loaded, and an ANN index can be added as for any LanceDB table.

Permissions are matched on one list column, `wardowl_terms`, holding a type-tagged term for every
string or integer in the chunk's metadata, as the other backends do, each term hex-encoded. A filter
becomes `array_has_any(wardowl_terms, [...])` conditions on those hex strings, which contain only
`0-9` and `a-f`, so no group name or user id is ever part of the SQL. Deletes match a hex-encoded id
column for the same reason. The metadata is stored as JSON and returned exactly as written, for the
retriever's re-check. A write is searchable as soon as it returns.

`LanceDBBackend(..., mode="keyword")` searches the text with LanceDB's full-text index (BM25) under
the same permission filter, once `create_indexes(table, content_field="content")` has built it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from wardowl.backends._engines import _SEP, TERMS_FIELD, tag, terms
from wardowl.backends._errors import required
from wardowl.backends._vectors import document_vectors
from wardowl.filters import And, Filter, In, Or, _ordered
from wardowl.types import Document, Hit, Query

__all__ = [
    "KEY_FIELD",
    "TERMS_FIELD",
    "LanceDBBackend",
    "create_indexes",
    "create_table",
    "filter_to_sql",
    "permission_terms",
]

Embed = Callable[[str], Sequence[float]]

KEY_FIELD = "wardowl_key"
"""The hex-encoded chunk id, which deletes match on."""

_BATCH = 500
_WORD = re.compile(r"\w")


def _hex(text: str) -> str:
    return text.encode("utf-8", "surrogatepass").hex()


def permission_terms(metadata: Mapping[str, Any]) -> list[str]:
    """The value of `wardowl_terms` for a chunk with this metadata, for rows written by other tools."""
    return [_hex(t) for t in terms("metadata", metadata)]


def filter_to_sql(f: Filter) -> str:
    """Translate a filter into a `where` predicate on the hex-encoded terms.

    Raises `NothingMatches` when nothing can match, as LanceDB reads a missing predicate as "match everything".
    """
    return required(_predicate(f))


def _predicate(f: Filter) -> str | None:
    """The `where` predicate on the hex-encoded terms, or `None` when nothing can match."""
    if isinstance(f, In):
        if _SEP in f.field:
            raise ValueError(f"field {f.field!r} may not contain \\x1f")
        values = _ordered(f.values)
        if not values:
            return None
        listed = ", ".join(f"'{_hex(tag(f.field, v))}'" for v in values)
        return f"array_has_any({TERMS_FIELD}, [{listed}])"
    if isinstance(f, And):
        parts = [_predicate(c) for c in f.clauses]
        if any(p is None for p in parts):
            return None
        return parts[0] if len(parts) == 1 else " AND ".join(f"({p})" for p in parts)
    if isinstance(f, Or):
        kept = [p for p in (_predicate(c) for c in f.clauses) if p is not None]
        if not kept:
            return None
        return kept[0] if len(kept) == 1 else " OR ".join(f"({p})" for p in kept)
    raise TypeError(f"not a filter: {f!r}")


def create_table(
    db: Any,
    name: str,
    dim: int,
    *,
    vector_field: str = "vector",
    content_field: str = "content",
    metadata_field: str = "metadata",
) -> Any:
    """Create the table if it does not exist, and return it. `db` is a `lancedb.connect(...)` connection."""
    import pyarrow as pa

    if not isinstance(dim, int) or dim < 1:
        raise ValueError("dim must be a positive integer")
    schema = pa.schema(
        [
            pa.field("id", pa.string(), nullable=False),
            pa.field(KEY_FIELD, pa.string(), nullable=False),
            pa.field(content_field, pa.string()),
            pa.field(metadata_field, pa.string()),
            pa.field(TERMS_FIELD, pa.list_(pa.string())),
            pa.field(vector_field, pa.list_(pa.float32(), dim)),
        ]
    )
    return db.create_table(name, schema=schema, exist_ok=True)


def create_indexes(table: Any, *, content_field: str | None = None) -> None:
    """Index the permission terms (LABEL_LIST) and the ids, which filters and upserts use. Run it
    once the table holds data; rows added later are searched correctly before they are indexed.

    With `content_field` (the backend's, `"content"` by default) it also builds the full-text index
    that `mode="keyword"` searches, keeping every word: no stop words are removed. Rows added later
    are found by a scan until `table.optimize()` adds them to the index.
    """
    from lancedb.index import FTS, BTree, LabelList

    table.create_index(TERMS_FIELD, config=LabelList(), replace=True)
    table.create_index("id", config=BTree(), replace=True)
    table.create_index(KEY_FIELD, config=BTree(), replace=True)
    if content_field:
        table.create_index(content_field, config=FTS(remove_stop_words=False), replace=True)


class LanceDBBackend:
    """Vector search on a LanceDB table, with the permission filter applied before ranking.

    `embed` turns text into a vector (your embedding model); without it, search with
    `Query(vector=...)` and pass `embeddings` to `add`. Scores are cosine similarity, 1 minus
    LanceDB's cosine distance. Two settings tune an IVF index if the table has one:
    `nprobes`, how many partitions a search reads, and `refine_candidates`, how many of the nearest
    chunks it ranks again with their full vectors (at least k). `refine_factor` sets the latter as a
    multiple of k instead. `nprobes=None, refine_candidates=None` leaves LanceDB's own settings,
    which on real text missed half of the right chunks. Async calls run `search` in a thread.

    `mode="keyword"` searches the text with the table's full-text index instead (build it with
    `create_indexes(table, content_field="content")`), under the same permission filter. Scores are
    LanceDB's BM25, higher for better matches. Such a backend needs no `embed`: without one, `add`
    writes chunks with no vector, which keyword search still finds.
    """

    supports_filters = True

    def __init__(
        self,
        table: Any,
        embed: Embed | None = None,
        *,
        mode: str = "vector",
        vector_field: str = "vector",
        content_field: str = "content",
        metadata_field: str = "metadata",
        nprobes: int | None = 100,
        refine_factor: int | None = None,
        refine_candidates: int | None = 500,
    ) -> None:
        if mode not in ("vector", "keyword"):
            raise ValueError(f"mode must be 'vector' or 'keyword', not {mode!r}")
        self.mode = mode
        self.table = table
        self.embed = embed
        self.vector_field = vector_field
        self.content_field = content_field
        self.metadata_field = metadata_field
        self.nprobes = nprobes
        self.refine_factor = refine_factor
        self.refine_candidates = refine_candidates

    def _refine_factor(self, k: int) -> int | None:
        # LanceDB multiplies the factor by k. A fixed one would rank 50,000 chunks again for the
        # 1,000 that post-filtering asks for.
        if self.refine_factor is not None or self.refine_candidates is None:
            return self.refine_factor
        return max(1, math.ceil(self.refine_candidates / k))

    # ---- writing -----------------------------------------------------------------------------

    def _row(self, doc: Document, vector: Sequence[float] | None) -> dict[str, Any]:
        return {
            "id": doc.id,
            KEY_FIELD: _hex(doc.id),
            self.content_field: doc.text,
            self.metadata_field: json.dumps(dict(doc.metadata)),
            TERMS_FIELD: [_hex(t) for t in terms(doc.id, doc.metadata)],
            self.vector_field: None if vector is None else [float(x) for x in vector],
        }

    def add(self, documents: Iterable[Document], embeddings: Iterable[Sequence[float]] | None = None) -> None:
        """Insert or replace chunks. Embeddings are computed with `embed` unless given."""
        docs = list(documents)
        vectors: Sequence[Sequence[float] | None]
        if embeddings is None and self.embed is None and self.mode == "keyword":
            vectors = [None] * len(docs)  # a keyword-only backend without embed writes no vector
        else:
            vectors = document_vectors(docs, embeddings, self.embed)
        # The last version of each id wins, as it would in sequence; an upsert batch has each id once.
        latest = list({d.id: (d, v) for d, v in zip(docs, vectors, strict=True)}.values())
        for start in range(0, len(latest), _BATCH):
            rows = [self._row(d, v) for d, v in latest[start : start + _BATCH]]
            self.table.merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(rows)

    def set_metadata(self, metadata: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
        """Replace the metadata of stored chunks, keeping their text and vectors. Ids not stored are ignored.

        An update-only merge of the metadata and terms columns: rows whose id is not stored are not
        inserted, so a chunk deleted meanwhile is not recreated, and the text and vector are never
        read and written back. No metadata value is ever part of the SQL.

        Returns the ids whose rows hold the new metadata when the call reads them back after each
        merge: the merge reports how many rows it updated, not which.
        """
        rows: list[dict[str, Any]] = [
            {
                "id": doc_id,
                self.metadata_field: json.dumps(dict(new)),
                TERMS_FIELD: [_hex(t) for t in terms(doc_id, new)],
            }
            for doc_id, new in metadata.items()
        ]
        if not rows:
            return frozenset()
        import pyarrow as pa

        # Only these columns, typed as the table types them: a merge updates the columns it is given.
        schema = pa.schema([self.table.schema.field(name) for name in ("id", self.metadata_field, TERMS_FIELD)])
        changed: set[str] = set()
        for start in range(0, len(rows), _BATCH):
            batch = rows[start : start + _BATCH]
            self.table.merge_insert("id").when_matched_update_all().execute(pa.Table.from_pylist(batch, schema=schema))
            written = {row["id"]: row[self.metadata_field] for row in batch}
            for row in self._rows(list(written), [self.metadata_field]):
                if row.get(self.metadata_field) == written.get(row["id"]):
                    changed.add(row["id"])
        return frozenset(changed)

    def _rows(self, ids: list[str], columns: list[str]) -> list[dict[str, Any]]:
        """The stored rows of these ids, with `id` and `columns`: a scan matched on the hex-encoded
        id column, without a limit."""
        listed = ", ".join(f"'{_hex(i)}'" for i in ids)
        query = self.table.search().where(f"{KEY_FIELD} IN ({listed})").select(["id", *columns]).limit(None)
        return list(query.to_list())

    def delete(self, ids: Iterable[str]) -> frozenset[str]:
        """Remove chunks by id. Ids not stored are ignored.

        Returns the ids that were stored, as a read just before each batch's delete finds them;
        none of them is stored once the delete has run. LanceDB's delete reports no ids, so a chunk
        that another writer deletes between that read and the delete is among them too.
        """
        selected = list(dict.fromkeys(ids))
        removed: set[str] = set()
        for start in range(0, len(selected), _BATCH):
            batch = selected[start : start + _BATCH]
            removed.update(row["id"] for row in self._rows(batch, []))
            listed = ", ".join(f"'{_hex(i)}'" for i in batch)
            self.table.delete(f"{KEY_FIELD} IN ({listed})")
        return frozenset(removed)

    # ---- searching ---------------------------------------------------------------------------

    def _hit(self, row: Mapping[str, Any]) -> Hit:
        text = row.get(self.content_field)
        try:
            metadata = json.loads(row.get(self.metadata_field) or "")
        except ValueError:
            metadata = None
        return Hit(
            str(row["id"]),
            text if isinstance(text, str) else "",
            float(row["_score"]) if self.mode == "keyword" else 1.0 - float(row["_distance"]),
            # A row without readable metadata carries no permissions: the re-check denies it.
            metadata if isinstance(metadata, dict) else {},
        )

    def search(self, query: str | Query, k: int, filter: Filter | None = None) -> list[Hit]:
        if k < 1:
            return []
        where = None
        if filter is not None:
            where = _predicate(filter)
            if where is None:
                return []  # nothing can match
        # The score is asked for by name: LanceDB warns on every search that does not, and says a
        # later release will leave it out of the rows.
        score = "_score" if self.mode == "keyword" else "_distance"
        columns = ["id", self.content_field, self.metadata_field, score]
        if self.mode == "keyword":
            text = Query.of(query).keywords()
            if not _WORD.search(text):
                return []  # no word to match
            builder = self.table.search(text, query_type="fts", fts_columns=self.content_field)
            builder = builder.select(columns).limit(k)
        else:
            vector = Query.of(query).embedded(self.embed)
            builder = self.table.search(vector, vector_column_name=self.vector_field)
            builder = builder.distance_type("cosine").select(columns).limit(k)
            if self.nprobes is not None:
                builder = builder.nprobes(self.nprobes)
            factor = self._refine_factor(k)
            if factor is not None:
                builder = builder.refine_factor(factor)
        if where is not None:
            builder = builder.where(where, prefilter=True)
        hits = [self._hit(row) for row in builder.to_list()]
        hits.sort(key=lambda h: (-h.score, h.id))
        return hits
