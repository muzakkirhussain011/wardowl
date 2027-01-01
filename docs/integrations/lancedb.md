# LanceDB

```bash
pip install "wardowl[lancedb]"
```

LanceDB is an embedded vector database: it runs inside your process, on a local directory or on
object storage, with no server to operate. The backend runs LanceDB's vector search with the
permission filter applied before ranking (LanceDB's pre-filtering), so the k nearest chunks the
subject may read come back however few of the table's chunks that is. CI runs wardowl's
[conformance kit](../extending.md#test-it-with-the-conformance-kit) against LanceDB 0.41.

```python
import lancedb

from wardowl.backends.lancedb import LanceDBBackend, create_indexes, create_table

db = lancedb.connect("data/chunks")  # or an object storage URI
table = create_table(db, "chunks", dim=768)
backend = LanceDBBackend(table, embed=embed)  # embed: str -> list[float]
backend.add(documents)
create_indexes(table)  # scalar indexes on the permission terms and ids, once data is loaded
```

Each chunk is a row with the columns `id`, `wardowl_key` (the id, hex-encoded), `content`,
`metadata` (JSON), `wardowl_terms` and `vector` (float32). `add` upserts by id, and a write is
searchable as soon as it returns; when one call adds the same id twice, the last version wins.
Scores are cosine similarity, 1 minus LanceDB's cosine distance. Without an ANN index, LanceDB
searches every row exactly; add one as for any LanceDB table ([Search
depth](#search-depth)). Async calls run in a thread. Without `embed`, write with `add(documents, embeddings=...)` and search with
[`Query(vector=...)`](../vectors.md).

## Search depth

An IVF index, such as LanceDB's default IVF_PQ, compares shortened vectors in some of its
partitions. Two settings of `LanceDBBackend` decide how much of the true top 10 that finds:

- `nprobes` (100) is how many partitions a search reads.
- `refine_candidates` (500) is how many of the nearest chunks it ranks again with their full
  vectors, at least `k`. `refine_factor=` sets it as a multiple of `k` instead, as LanceDB does.

Up to wardowl 3.4 both were left to LanceDB, which ranks nothing again. On a million chunks:

| User may read | Recall@10 up to 3.4 | since 3.5 | Median up to 3.4 | since 3.5 |
|---|---|---|---|---|
| 0.1% | 0.514 | 0.996 | 6.7 ms | 27.3 ms |
| 1% | 0.471 | 0.989 | 7.2 ms | 30.9 ms |
| 10% | 0.480 | 0.967 | 7.5 ms | 32.0 ms |
| everything | 0.516 | 0.955 | 10.8 ms | 45.7 ms |

**That costs speed:** at 1% readable the machine finished 52 searches a second instead of 236
([full results](https://github.com/muzakkirhussain011/wardowl/blob/main/benchmarks/results/msmarco-1m-lancedb-ranked-again.md)).
For users in several groups of a tenant, LanceDB's own settings found between 0.43 and 0.60 of the true
top 10, and the new defaults at least 0.97
([Benchmarks](../benchmarks.md#tenant-and-group-filters-by-store)). To search as before:

```python
backend = LanceDBBackend(table, embed=embed, nprobes=None, refine_candidates=None)
```

## How permissions are indexed

The backend uses the same type-tagged terms as [Elasticsearch, OpenSearch](elasticsearch.md#how-permissions-are-indexed)
and [Redis](redis.md#how-permissions-are-indexed), so `1` and `"1"` stay apart and booleans,
floats, nested lists and objects never match. LanceDB filters are SQL, so each term is stored
hex-encoded in a list column, and a filter becomes `array_has_any` over hex strings:

```python
from wardowl import In
from wardowl.backends.lancedb import filter_to_sql

filter_to_sql(In("allowed_groups", ["hr"]))
# "array_has_any(wardowl_terms, ['616c6c6f7765645f67726f7570731f733a6872'])"
```

A hex string holds only `0-9` and `a-f`, so no group name or user id is ever part of the SQL; CI
checks that with quotes and SQL fragments as group names. Deletes match the hex-encoded id column
for the same reason. `And` and `Or` become `AND` and `OR`, and an `In` with no values matches
nothing without a query; `filter_to_sql` raises `NothingMatches` for a filter that can match
nothing, since LanceDB reads a missing predicate as "match everything". `create_indexes` adds a
`LABEL_LIST` index on the terms, the index type LanceDB uses for `array_has_any`; rows added later
are found before they are indexed. The metadata is stored as JSON and returned exactly as written,
so the retriever's re-check sees the true permissions. CI stores permission values of 4,000 and
40,000 characters, with and without the `LABEL_LIST` index, and finds each one's chunk with a
filter, while a value that differs only in its last character matches only its own chunk, before
and after `set_metadata` changes it.

`set_metadata` is an update-only merge of the metadata and terms columns on `id`: an id that is not
stored, or a chunk deleted meanwhile, gets no row, and the text and vector are never read and
written back, so a concurrent `add` keeps its text.

A merge reports how many rows it updated, not which, and a delete reports no rows. So `set_metadata` reads the rows back after each merge and returns the ids whose rows hold the
metadata it wrote, and `delete` returns the ids a read just before each batch's delete finds; a
chunk that another writer deletes between that read and the delete is among them too. Both reads
match the hex-encoded `wardowl_key` column, as deletes do, so a row written by another tool without
it is not counted ([Checking that a change reached the chunks](../operations.md#checking-that-a-change-reached-the-chunks)).

## Rows written by other tools

A row with no `wardowl_terms` is invisible to a pre-filtered search, though post-filtering still
finds it and checks its metadata. Fill the column in your ingestion pipeline:

```python
from wardowl.backends.lancedb import permission_terms

row["wardowl_terms"] = permission_terms(metadata)
```

The terms are derived from the metadata: recompute them with `permission_terms` in the same write
as every change to a row's metadata, as `set_metadata` does. A tool that changes the metadata alone
leaves the old terms. Terms that grant more than the metadata let the pre-filtered search find the
row, and the re-check drops it and counts it in `violations`; terms that grant less hide the row
from pre-filtered searches, and nothing reports it.

A row whose `metadata` is not a JSON object carries no permissions, so the re-check denies it.

## Keyword search and hybrid search

`mode="keyword"` searches the chunks' text with LanceDB's full-text index (BM25), under the same
permission filter, applied before the results are ranked. Build the index with
`create_indexes(table, content_field="content")`, which keeps every word (no stop words are
removed). One table then serves both halves of [hybrid search](../hybrid.md):

```python
from wardowl import RankFusion
from wardowl.backends.lancedb import create_indexes

create_indexes(table, content_field="content")
vector = LanceDBBackend(table, embed=embed)
keyword = LanceDBBackend(table, mode="keyword")  # needs no embed
retriever = PermissionedRetriever(RankFusion(vector, keyword), authorizer)
```

Rows added after the index was built are found at once, by a scan of the rows the index does not
hold yet; `table.optimize()` adds them to the index, which keeps keyword search fast as the table
grows. Scores are LanceDB's BM25, higher for better matches. A keyword backend without `embed`
writes chunks with no vector, which keyword search finds and vector search does not. CI runs the
conformance kit in keyword mode and fused with vector search, with the index built before and
after the rows arrive.
