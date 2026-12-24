# Hybrid search

Keyword search finds exact terms, product codes and names that embeddings blur; vector search
finds meaning that shares no words with the query. Most production RAG combines both.
Use `RankFusion` directly as the backend of `PermissionedRetriever`. The retriever checks
candidates from each source before combining their rankings. A direct call to
`RankFusion.search` or `asearch` has no subject and performs no authorization.

```python
from wardowl import PermissionedRetriever, RankFusion
from wardowl.backends.elasticsearch import ElasticsearchBackend

vector = ElasticsearchBackend(client, "docs", embed)  # kNN search
keyword = ElasticsearchBackend(client, "docs", None, mode="keyword")  # BM25 on the same index
retriever = PermissionedRetriever(RankFusion(vector, keyword), authorizer)
```

Any backends combine: two indexes, two stores, or a store and a LangChain retriever. `mode="keyword"`
needs no embedding function and runs under the same permission filter as the vector search:

- **Elasticsearch and OpenSearch:** a BM25 `match` query on the text.
- **Weaviate:** Weaviate's own BM25 on the text property, with the same permission filter as its
  vector search, so one collection serves both.
- **Redis:** the Query Engine's BM25 on the text, in an index created with
  `create_index(..., content_field="content")`, so one index serves both
  ([Redis](integrations/redis.md#keyword-search-and-hybrid-search)).
- **Qdrant:** BM25 on a sparse vector of term weights the backend writes, with Qdrant's IDF
  modifier, in a collection created with `create_collection(..., text_search=True)`, so one
  collection serves both ([Qdrant](integrations/qdrant.md#keyword-search-and-hybrid-search)).
- **Milvus:** BM25 on a sparse vector Milvus derives from the text, in a collection created with
  `create_collection(..., text_search=True)`, so one collection serves both
  ([Milvus](integrations/milvus.md#keyword-search-and-hybrid-search)).
- **LanceDB:** LanceDB's full-text index (BM25) on the text, built by
  `create_indexes(table, content_field="content")`, so one table serves both
  ([LanceDB](integrations/lancedb.md#keyword-search-and-hybrid-search)).
- **MongoDB:** Atlas Search's BM25 on the text, in an index `create_text_index` creates beside
  the vector index, so one collection serves both
  ([MongoDB](integrations/mongodb.md#keyword-search-and-hybrid-search)).
- **Vespa:** Vespa's BM25 on the text, which the schema written by `schema(dim)` indexes with
  `enable-bm25`, so one schema serves both ([Vespa](integrations/vespa.md#search-modes)).
- **PostgreSQL + pgvector:** PostgreSQL full-text search, so one table serves both searches:

```python
from wardowl.backends.pgvector import PgVectorBackend, create_schema

create_schema(pool, dim=768, text_search="english")  # adds the full-text index
vector = PgVectorBackend(pool, embed)
keyword = PgVectorBackend(pool, None, mode="keyword", text_search="english")
retriever = PermissionedRetriever(RankFusion(vector, keyword), authorizer)
```

### Shared indexes and privacy

Only permitted candidates earn ranks during fusion. A bounded search can still miss a
permitted document if other results occupy the candidate window. BM25 statistics, approximate
search, timings and result counts can also depend on the rest of the index. Hiding scores
alone leaves the ordering visible. Where this matters, use separate indexes for each
permission domain and keep diagnostic counts private.

## How results are fused

Reciprocal rank fusion scores a chunk by its rank in each backend's results, not by the backends'
own scores, which are not comparable (cosine similarity and BM25 have different scales):

```
score(chunk) = sum over backends that returned it of  weight / (rank_constant + rank)
```

- `weights` (one per backend, default 1) favour one kind of search.
- `rank_constant` (default 60) damps the advantage of the very top ranks.
- `depth` sets the target number of permitted hits per source and defaults to the requested k.
  Post-filtering can fetch more candidates to fill each ranking. The retriever shares
  `max_candidates` across distinct chunk IDs from all sources.

`aretrieve` searches the backends concurrently.

## Why fused results stay permitted

- With a full filter the retriever sends it to every backend and checks the candidates again
  before scoring. With `recheck=False` it evaluates the filter locally.
- Without a full filter the retriever checks candidates against the authorizer before assigning
  ranks. This includes automatic fallback and searches restricted by a partial scope.
- Use one `RankFusion` over the individual sources. Nesting fusion backends would combine
  rankings before authorization, so the retriever rejects it.
- A chunk returned with **different text or metadata** is left out and logged on the
  `wardowl` logger. That happens when one index has not caught up with a permission change: the
  chunk's permissions are uncertain, so it is not returned with whichever version came first.
  Monitor the warning; it means your indexes have drifted apart.

`RankFusion` never declares `exact_search`, even over exact backends, so a fused result with fewer
than k hits says `complete=False`. A short fused list does not prove that the backends ran out: the
chunks left out for differing metadata are removed after each backend filled its list, and a
`depth` below k cuts every list short ([What a result tells you](concepts.md#what-a-result-tells-you)).
