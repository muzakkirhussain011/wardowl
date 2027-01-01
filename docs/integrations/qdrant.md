# Qdrant

```bash
pip install "wardowl[qdrant]"
```

The permission filter becomes Qdrant's `query_filter`, so Qdrant returns the nearest points the
subject may read. Qdrant applies filters inside its HNSW search and plans restrictive filters with
its payload indexes, which suits large collections where a user may read only a small share.

## Set up

```python
from qdrant_client import QdrantClient

from wardowl.backends.qdrant import QdrantBackend, create_collection

client = QdrantClient(url="http://localhost:6333")  # or QdrantClient(":memory:") for tests
create_collection(client, "docs", dim=768)
backend = QdrantBackend(client, "docs", embed=embed)  # embed: str -> list[float], your embedding model
```

`create_collection(client, name, dim, keyword_fields=("allowed_users", "allowed_groups"))` creates
a cosine-distance collection if it does not exist, and keyword payload indexes on the permission
fields and on `wardowl_id`, which `set_metadata` and `delete` filter on. Without the indexes Qdrant
still filters correctly, but has to check every point; a collection in strict mode refuses filtered
updates on a field without an index, so index `wardowl_id` in collections you create yourself.

On a collection that already exists, `create_collection` first reads its first 16 points (in point
id order, payload keys `wardowl_id` and `needtoknow_id` only) and raises `ValueError`, creating no
index, if one of them holds `needtoknow_id` and no `wardowl_id`: a point that needtoknow 1.x wrote.
Unless its chunk id is a UUID, such a point sits at a point id derived another way, so
`set_metadata` and `delete` by chunk id would not reach it, and a revocation would change nothing
without saying so. The backend makes the
same check before its first `add`, `set_metadata` or `delete` that has something to write, and
writes nothing if it fails; once a check passes it does not check again. Write such a collection's
chunks into a new one ([Upgrading](../upgrading.md#2-index-your-chunks-again)). The check reads a
sample, so older points after the first 16 are not found; searches are not checked.

On a new collection it also raises Qdrant's `full_scan_threshold`, so that searches by users who may
read little are exact ([why](#permission-filters-and-recall)).

The default `keyword_fields` do not include `tenant`, the field
[`TenantAuthorizer`](../combining.md#tenant-isolation) filters on. In a collection that holds
several tenants, add it, so that Qdrant plans the tenant condition with an index:

```python
create_collection(client, "docs", dim=768, keyword_fields=("allowed_users", "allowed_groups", "tenant"))
```

A keyword index serves string tenant ids; for integer ids, create an integer index on
`metadata.tenant` yourself (`field_schema=models.PayloadSchemaType.INTEGER`). Qdrant can also
arrange its storage by tenant when you create the index yourself with
`field_schema=models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD, is_tenant=True)`
([Qdrant's multitenancy guide](https://qdrant.tech/documentation/guides/multiple-partitions/)).

## How points are stored

`QdrantBackend` stores and reads points in the layout of LangChain's Qdrant integration: the text
under `page_content`, the metadata under `metadata`. A collection built with LangChain can therefore
be searched with permissions without re-indexing, as long as its metadata carries the permission
fields. Pass `content_key=` and `metadata_key=` for another layout, and `vector_name=` for a named
vector.

Qdrant point ids are unsigned integers or UUIDs. `add` derives a stable UUID from the SHA-256 of
every document id (`point_id`), a document id that is already a UUID included, and keeps the
original under `wardowl_id` in the payload. Search results report that id, or the point id for
points written by something else. A point without a `metadata` object carries no permissions, so
the re-check denies it.

One id never stands for two points in results. A point written by something else at the UUID `u`,
reported as `u`, and a chunk added with the id `u`, stored at `point_id(u)`, would both be reported
as `u`; so would a point holding `wardowl_id` `x` at a point id other than `point_id("x")`, next to
the chunk `x`. When an answer holds a point that is not at `point_id` of the id it would be reported
under, the search looks up that point id with one `retrieve` call. If the point there holds the id,
the other point is left out, and the search asks Qdrant again for as many more points as it left
out, so leaving points out never by itself makes a result shorter than k. When no chunk holds the
id where `add` writes it, the point is reported as before. A collection holding only points that
`add` wrote never needs the extra call.

`set_metadata` and `delete` select points with a filter that also requires `wardowl_id` to equal
the id asked for, so they never change or remove a point that holds another id. A point written by
something else has no `wardowl_id`: it is reached by its UUID written exactly as search results
report it (lower case, with hyphens). `set_metadata` sets only the payload's `metadata` key; the
text and any other payload keys stay as they are, and a point deleted meanwhile is not recreated.

Qdrant answers an update or a delete with an
[`UpdateResult`](https://api.qdrant.tech/api-reference/points/set-payload) that says the
operation was applied, not which points it changed. So `set_metadata` reads the points back after
each batch of changes, in one `retrieve`, and returns the ids whose points all hold the new
metadata, compared as JSON; `delete` reads the points before each batch's delete and returns the
ids a point held, every one of whose points the delete then removes. A point that another writer
deletes between that read and the delete is counted too
([Checking that a change reached the chunks](../operations.md#checking-that-a-change-reached-the-chunks)).

```python
from wardowl import Document

backend.add([Document("salaries-1", "Salary bands for 2026 ...", {"allowed_groups": ["hr"]})])
backend.delete(["salaries-1"])
```

## How filters are translated

| wardowl | Qdrant |
|---|---|
| `In("allowed_groups", ["hr", "eng"])` | `FieldCondition(key="metadata.allowed_groups", match=MatchAny(any=["eng", "hr"]))` |
| `In("level", ["a", 1])` | one `MatchAny` for the strings and one for the integers, under `should` |
| `And(...)` / `Or(...)` | `Filter(must=[...])` / `Filter(should=[...])` |
| `In(field, [])` | matches nothing: the backend returns no hits without calling Qdrant, and `filter_to_qdrant` raises `NothingMatches` |

For a list field, Qdrant matches when any element matches, which is the reference semantics of `In`.
Strings and integers are never mixed in one `MatchAny`, and an empty value list is handled before the
query is built rather than left to Qdrant's handling of empty lists. Field names used in filters
may not contain `.`, `[`, `]` or `"`, which Qdrant reads as path syntax; such a filter raises
`ValueError`, so retrieval fails closed.

The backend passes wardowl's [conformance kit](../extending.md#test-it-with-the-conformance-kit)
in CI against a real Qdrant server (v1.19.2) and against Qdrant's local mode. Both also store
permission values of 4,000 and 40,000 characters and find each one's chunk with a filter, while a
value that differs only in its last character matches only its own chunk, before and after
`set_metadata` changes it.

## Search quality and async

Without `search_params`, wardowl searches with ACORN when there is a filter, because Qdrant's
defaults can miss many of the chunks a user may read ([below](#permission-filters-and-recall)).
`search_params=` takes a `qdrant_client.models.SearchParams`, which is then used as it is for every
search. `SearchParams(hnsw_ef=128)` searches deeper for higher recall,
`SearchParams(acorn=models.AcornSearchParams(enable=True, max_selectivity=1.0))` is what wardowl
uses by itself, and `SearchParams(exact=True)` searches by brute force. With `exact=True` (and
without `indexed_only=True`, which skips segments still being indexed), the backend declares
`exact_search`, so a result shorter than k proves that the user may read no more and says
`complete=True`. Pass `async_client=AsyncQdrantClient(...)` for a native `aretrieve`; without it,
async calls run the sync search in a thread.

## Qdrant on the same machine

For a server at `localhost` or `127.0.0.1`, Qdrant's client opens a new connection for most requests instead
of reusing one. With several threads searching at once, its HTTP library can very rarely close a connection
that another thread is about to use. When we called the client directly, without wardowl, 2 of 305,000
searches failed this way, with `Bad file descriptor`
([script and results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation)). Through
wardowl such a search raises `SearchError` and returns nothing, so search again.

`QdrantClient(url, limits=httpx.Limits(max_connections=100))` keeps connections for reuse. None of 221,000
searches failed then, but each took about 43 ms with 8 threads, where the default took 16. On any other
host name the client reuses connections by default.

## Permission filters and recall

Qdrant estimates how many points a filter admits. When they are few, it scans them exactly. When they
are many, it walks its graph and follows only the points that pass. To keep those connected, it adds
links between points that share a value, but
([Qdrant's explanation](https://qdrant.tech/articles/filtered-vector-search-acorn/)):

- **not for small groups:** a user in several of them passes too many points to scan, and none are linked,
- **not for values that most points share**, such as a shared corpus or `"*"`,
- **never for combinations**, such as a tenant and a group.

The search can then miss many of the points the user may read. You get k chunks, all of them
permitted, but not the best ones, and `complete` cannot tell you: it says whether you got k chunks,
not which ([Concepts](../concepts.md#what-a-result-tells-you)).

Since 3.5, wardowl therefore changes two settings:

1. **`create_collection` raises the collection's `full_scan_threshold`** from Qdrant's 10,000 KB to 60,000. A
   filter that admits less is answered by an exact scan: in each of the collection's segments up to
   40,000 vectors of 384 dimensions, or 10,000 of 1,536.
2. **Above it, a search with a filter uses ACORN**, which also looks at the neighbours of the points it
   skips, unless you pass `search_params`.

Recall@10 on real text, 200,000 chunks:

| Setting | Tenant and group: lowest case, and how many under 0.95 | One field: lowest case, and how many under 0.95 |
|---|---|---|
| Qdrant's defaults, which wardowl used up to 3.4 | 0.831, 19 of 90 | **0.360**, 6 of 30 |
| `SearchParams(hnsw_ef=256)` | 0.933, 2 of 90 | 0.508, 3 of 30 |
| `SearchParams(hnsw_ef=512)` | 0.958, 0 of 90 | 0.602, 3 of 30 |
| ACORN alone | 0.989, 0 of 90 | 0.966, 0 of 30 |
| **wardowl's defaults since 3.5** | 0.974, 0 of 30 | 0.975, 0 of 30 |
| `SearchParams(exact=True)` | 0.993, 0 of 90 | 0.995, 0 of 30 |

The worst case is an ordinary one: a user in three groups that each hold 2% of the chunks.

**It costs time on large collections.** On a million chunks, with users in several groups (medians
of 15 cases, searches a second from eight threads):

| | Lowest recall@10 | Median latency | Searches a second |
|---|---|---|---|
| Tenant and group, Qdrant's defaults | 0.850 | 9.8 ms | 200 |
| Tenant and group, wardowl's since 3.5 | 0.979 | 19.5 ms | 81 |
| One field, Qdrant's defaults | 0.878 | 7.3 ms | 248 |
| One field, wardowl's since 3.5 | 0.972 | 12.2 ms | 153 |

For users with a single group, which Qdrant's defaults serve well, the difference is smaller. In the
[published
benchmark](https://github.com/muzakkirhussain011/wardowl/blob/main/benchmarks/results/msmarco-1m-qdrant-scan-threshold.md),
both in one session:

| Share of a million chunks the user may read | Qdrant's defaults: recall@10, median | wardowl's since 3.5: recall@10, median |
|---|---|---|
| 0.1% | 0.998, 5.0 ms | 0.998, 5.0 ms |
| 1% | 0.990, 7.4 ms | 0.996, 8.0 ms |
| 10% | 0.973, 7.5 ms | 0.986, 28.9 ms |
| 100% | 0.969, 8.4 ms | 0.973, 7.5 ms |
| Most searches a second, at 1% | 239 | 224 |

- **A collection you already have keeps its threshold.** Raise it once. Qdrant took 11 seconds for
  200,000 chunks:

  ```python
  client.update_collection("docs", hnsw_config=models.HnswConfigDiff(full_scan_threshold=60_000))
  ```

  Until then, ACORN also searches what an exact scan would answer faster: at 1% of a million chunks, 62 ms
  instead of 9.
- **To keep Qdrant's defaults, undo both settings:** `full_scan_threshold=None` on `create_collection`, and
  `search_params=models.SearchParams()` on the backend. Do not undo only the second: with the higher
  threshold Qdrant links fewer groups, and its plain search then found as little as 0.56.
- **Your own `search_params` are used as they are**, so add `acorn=` to them. The same goes for
  searches you send to Qdrant yourself with a filter from `filter_to_qdrant`.
- **If you need more searches a second**, name tenant and group in one field, such as `acme/hr`.
- **Servers before 1.16 ignore ACORN**, without an error. Upgrade them, or use `exact=True`.

MS MARCO passages, bge-small-en-v1.5 embeddings, 200 questions, tenants that hold 1% to 50% of the
chunks, users in 1, 3 or 8 of 10 groups, groups given by chance and, at 200,000, by topic. Qdrant
1.21.0 with 4 virtual CPUs, 2027-01-01. The rows come from several sessions, except where it says
one ([scripts, criteria and
results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation), V18, V20 and V21). No
search returned a chunk its user may not read.

Permissions that keep changing matter too. We changed permissions, replaced chunks, and measured
recall@10 again, on real text and on synthetic vectors, which are much harder to search:

| Setting | Real text: lowest of 32 cases | Synthetic: just loaded | Synthetic: after 10 minutes of changes |
|---|---|---|---|
| Qdrant's defaults | 0.97 | 0.67 | 0.36 |
| A higher `hnsw_ef` | 0.99 (256) | 0.89 (512) | 0.45 (512) |
| ACORN, `max_selectivity=1.0` | 0.97 | 1.00 | 0.79 |
| ACORN and the higher `hnsw_ef` | 0.99 | 1.00 | 0.98 |
| `exact=True` | 0.99 | 1.00 | 1.00 |

Real text: 200,000 passages, one field, users who can read 1%, 10%, 30% or all of the chunks, before
and after every chunk's permission changed one and three times and half the chunks were written
again. Synthetic: 50,000 chunks, users who can read about 17%. Both on Qdrant 1.19.2, 2026-12-30.
These 32 cases made us keep Qdrant's defaults in 3.4; none of them had a user in several small
groups.

Measure recall on your own chunks and permissions against `exact=True`, also after permissions have
been changing for a while.

If it is still low:

- **A higher `hnsw_ef` with ACORN**, such as
  `SearchParams(hnsw_ef=256, acorn=models.AcornSearchParams(enable=True, max_selectivity=1.0))`. Keep
  `max_selectivity=1.0`: with Qdrant's 0.4, a filter that admits more than 40% of the points is searched
  without ACORN.
- **Per-tenant graphs.** A keyword index on the tenant field with `is_tenant=True`, and the
  collection's `hnsw_config` set to `m=0` with `payload_m=16`, builds a graph per tenant and no
  global one ([Multitenancy](https://qdrant.tech/documentation/manage-data/multitenancy/)). Keep a
  corpus that every tenant shares in a collection of its own rather than tagging it with every
  tenant.
- **Exact search**, `SearchParams(exact=True)`, ranks every point the filter admits, at the cost of
  scoring every one of them. The backend then declares `exact_search`, so a result shorter than k
  says `complete=True`.
- **Exact search only when needed**: [`short_results`](#short-results) searches again exactly when
  a count shows that the graph search missed points the user may read.

## Short results

In vector mode the backend offers what [`short_results`](../concepts.md#short-results) uses:

- `count(filter, limit)` asks Qdrant for an exact count of the points the filter admits
  (`client.count(..., count_filter=..., exact=True)`). Qdrant counts them all; `limit` is not
  used. Points that hold only the keyword vector, in a collection created with `text_search=True`,
  are counted too, which can make a short result look missed but never makes one complete.
- `search(..., exact=True)` searches with a copy of `search_params` that sets `exact=True` and
  `indexed_only=False`; the rest, `hnsw_ef` and ACORN included, is kept, and Qdrant ignores it for
  an exact search.

```python
retriever = PermissionedRetriever(backend, authorizer, short_results="exact", max_exact_rows=10_000)
```

Misses that come back as k other chunks, which is how most of Qdrant's misses showed in the
acceptance run, are not short, so `short_results` does not see them. `recall_sample_rate` does: it
runs the exact search for a share of retrievals and reports how much of its top k came back
([Concepts](../concepts.md#short-results)). To compare ACORN with exact search, give
`short_results="widen"` a second backend on the same collection with ACORN on:

```python
acorn = models.SearchParams(hnsw_ef=128, acorn=models.AcornSearchParams(enable=True, max_selectivity=1.0))
wider = QdrantBackend(client, "docs", embed=embed, search_params=acorn)
retriever = PermissionedRetriever(backend, authorizer, short_results="widen", wider=wider)
```

## Keyword search and hybrid search

`mode="keyword"` ranks the chunks by BM25, under the same `query_filter`, with no model to run.
`create_collection(..., text_search=True)` adds a sparse vector, `wardowl_bm25`, with Qdrant's
IDF modifier. The backend writes each chunk's BM25 term weights there, and Qdrant multiplies in the
inverse document frequency of each word at search time, so the score is BM25 and it stays right as
the collection grows. One collection then serves both halves of [hybrid search](../hybrid.md):

```python
from wardowl import RankFusion

create_collection(client, "docs", dim=768, text_search=True)
vector = QdrantBackend(client, "docs", embed=embed, text_search=True)  # writes both vectors
keyword = QdrantBackend(client, "docs", mode="keyword")
retriever = PermissionedRetriever(RankFusion(vector, keyword), authorizer)
```

Words are runs of letters, digits and underscores, lowercased, and every word is kept: there is no
stemming and no stop-word list. Each word's index in the sparse vector is its CRC-32, and its weight
is BM25's term-frequency part with k1 = 1.2, b = 0.75 and Qdrant's average length of 256 words.
`bm25_terms(text)` computes the same weights, for points written by other tools. Write chunks
through a backend with `text_search=True` (or `mode="keyword"`), or keyword search will not find
them. CI runs the conformance kit in keyword mode and fused with vector search, in Qdrant's local
mode and against Qdrant 1.19.2.
