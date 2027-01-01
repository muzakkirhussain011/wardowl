# Elasticsearch and OpenSearch

```bash
pip install "wardowl[elasticsearch]"   # or "wardowl[opensearch]"
```

Both backends run an approximate kNN search with the permission filter applied *during* the
search, so the k nearest chunks the subject may read come back however few of the index's
documents that is. Elasticsearch 8.12 or newer and OpenSearch 2.9 or newer are supported; CI runs
wardowl's [conformance kit](../extending.md#test-it-with-the-conformance-kit) against
Elasticsearch 9.5.5 and OpenSearch 3.9.0.

## Elasticsearch

```python
from elasticsearch import Elasticsearch

from wardowl.backends.elasticsearch import ElasticsearchBackend, create_index

client = Elasticsearch("http://localhost:9200", request_timeout=5)  # by default there is no limit
create_index(client, "docs", dim=768)
backend = ElasticsearchBackend(client, "docs", embed=embed)  # embed: str -> list[float]
```

The filter goes in the `knn` clause's `filter`. Elasticsearch documents that this filter "is
applied during approximate kNN search to ensure that k matching documents are returned"; a filter
placed beside the `knn` clause would apply afterwards and could return fewer, so wardowl never
does that. `num_candidates=` (default 1,000, at least k, at most 10,000) is how many neighbours each
shard considers: higher finds more of the true nearest chunks and takes longer.

Elasticsearch quantizes dense vectors by default (`int8_hnsw` below 384 dimensions, `bbq_hnsw`
from 384 in 9.1 and later). That saves memory and costs some recall, and [the defaults make up for
most of it](#what-the-defaults-find). For a native
`aretrieve`, pass `async_client=AsyncElasticsearch(...)` (install `elasticsearch[async]`).

## OpenSearch

```python
from opensearchpy import OpenSearch

from wardowl.backends.opensearch import OpenSearchBackend, create_index

client = OpenSearch(hosts=["http://localhost:9200"], timeout=5)
create_index(client, "docs", dim=768)  # engine="lucene" (default) or "faiss"
backend = OpenSearchBackend(client, "docs", embed=embed)
```

The filter goes in the `knn` query's `filter`, which the Lucene and Faiss engines apply during the
search (efficient k-NN filtering). `create_index` makes a `knn_vector` field with cosine similarity
and HNSW; pass `parameters={"m": 16, "ef_construction": 128}` to tune the graph. For a native
`aretrieve`, pass `async_client=AsyncOpenSearch(...)` (install `opensearch-py[async]`).

## Approximate search and recall

Both backends always run an approximate kNN search (HNSW, or a quantized form of it), and neither
has a switch for exact search. The engines may search exactly on their own when a filter admits few
documents, but the answer does not say which ran. A result of `k` chunks can therefore miss some of
the nearest chunks the user may read and still say `complete=True`; a shorter one says
`complete=False` ([Concepts](../concepts.md#what-a-result-tells-you)). To find more of them:

- **Elasticsearch:** raise `num_candidates` (1,000 by default), the neighbours each shard considers;
  the backend sends at least the `k` the retriever asks for. Keep more of each vector with
  `create_index(..., index_options={"type": "int8_hnsw"})` or `{"type": "hnsw"}`, or, on Elasticsearch
  8.13 and later, use `{"type": "flat"}`, which compares the query with every vector the filter
  admits: exact, and slower as the index grows.
- **OpenSearch:** the query takes no candidate count. With the Lucene engine (the default), HNSW
  examines as many neighbours as the query's `k`, which is the number of chunks the retriever asks
  for: `k`, more when post-filtering, or a [reranker's](../reranking.md) depth. With the Faiss
  engine, the index setting `index.knn.algo_param.ef_search` (100 by default) sets it, as in
  `create_index(..., engine="faiss", settings={"index": {"knn.algo_param.ef_search": 256}})`; it
  can also be changed on a live index.

### What the defaults find

With 384 dimensions or more, on Elasticsearch 9.1 and later, `create_index` makes the index that
Elasticsearch would choose, `bbq_hnsw`, which searches with one bit for each dimension. It asks for more
rescoring: a search ranks the best 10 times k again with their full vectors, instead of 3 times k. With the
1,000 candidates that is the default since wardowl 3.5. On a million chunks, searched for 10:

| User may read | Recall@10 up to 3.4 | since 3.5 | Median up to 3.4 | since 3.5 |
|---|---|---|---|---|
| 0.1% | 0.937 | 0.997 | 18.0 ms | 5.5 ms |
| 1% | 0.655 | 0.989 | 12.5 ms | 9.3 ms |
| 10% | 0.806 | 0.941 | 6.9 ms | 10.4 ms |
| everything | 0.874 | 0.972 | 8.3 ms | 7.0 ms |

The old defaults were measured first, before the server had warmed up, so their medians are too high: one user
searching for 20 seconds at 1% readable then saw 6.4 ms, against 7.3 with the new ones. The server finished 249
searches a second instead of 296, at 1% readable.

**Users who may read about 10% are
the weakest case**, and `int8_hnsw` found no more for them, with 500 candidates and rescoring (0.941) or with
1,000 and none (0.931). It holds 8 bits for each dimension in memory, where `bbq_hnsw` holds one
([full results](https://github.com/muzakkirhussain011/wardowl/blob/main/benchmarks/results/msmarco-1m-elasticsearch-rescoring.md)).
For users in several groups of a tenant, the old defaults found as little as 0.83 of the true top 10, and
the new ones at least 0.97 ([Benchmarks](../benchmarks.md#tenant-and-group-filters-by-store)).

**An index made before 3.5 keeps its rescoring** of 3 times k, and searches it with the new 1,000
candidates. Raise the rescoring once; Elasticsearch takes the change at once and builds nothing again:

```python
client.indices.put_mapping(
    index="docs",
    properties={
        "embedding": {
            "type": "dense_vector",
            "dims": 768,  # the index's own
            "similarity": "cosine",
            "index_options": {"type": "bbq_hnsw", "rescore_vector": {"oversample": 10}},
        }
    },
)
```

Do this only if `client.indices.get_mapping(index="docs")` shows the type `bbq_hnsw`. To search as before, pass
`num_candidates=100`, and `index_options={"type": "bbq_hnsw"}` when you create the index.

## How permissions are indexed

Keyword fields in both engines hold strings, so a `terms` query for the integer `1` also matches the
string `"1"`, and a field's type is fixed by the first document that used it. The reference
semantics keep `1` and `"1"` apart and never match booleans or floats. So both backends index one
keyword field, `wardowl_terms`, with a type-tagged term for every string and integer in the
chunk's metadata, scalars and list elements alike:

| Metadata | `wardowl_terms` |
|---|---|
| `{"allowed_groups": ["hr", "eng"]}` | `allowed_groups␟s:eng`, `allowed_groups␟s:hr` |
| `{"level": 1}` | `level␟i:1` |
| `{"level": "1"}` | `level␟s:1` |
| `{"public": true, "score": 0.9}` | none: no filter ever matches booleans or floats |

(`␟` is the ASCII unit separator, `\x1f`; field names may not contain it.) A filter becomes a
`terms` query on these tags, `And` a `bool` `filter`, `Or` a `bool` `should`, and an `In` with no
values matches nothing without a call to the engine. `filter_to_query` raises `NothingMatches` for
a filter that can match nothing, since a search without a filter matches everything. The metadata
itself is stored with `enabled: false`: kept in `_source` and returned exactly as written, so the
retriever's re-check sees the true permissions, but never indexed, so arbitrary metadata cannot add
mappings to the index. The index uses `dynamic: false` for the same reason.

### Long values

Lucene indexes a term of at most 32,766 bytes of UTF-8 and refuses a longer one
([`IndexWriter.MAX_TERM_LENGTH`](https://lucene.apache.org/core/10_3_0/core/org/apache/lucene/index/IndexWriter.html#MAX_TERM_LENGTH)).
`create_index` maps `wardowl_terms` as `keyword` without `ignore_above`, which in a standard index
takes strings of any length, and Elasticsearch documents the result: "Documents will be rejected if
this keyword exceeds `32766` UTF-8 encoded bytes"
([keyword field type](https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/keyword)).
Up to 3.1.0, a chunk whose metadata held a longer term, field name and value together, could not
be written. CI measured it on both engines: a term of 32,766 bytes was indexed and found, and one of
32,767 bytes, or of 32,768 bytes in three-byte characters, made `add` raise `RuntimeError`
(Elasticsearch 9.5.5 answered `document_parsing_exception`, OpenSearch 3.9.0 "Document contains at
least one immense term").

A term longer than 32,766 bytes is now stored and searched as its SHA-256 digest, 72 characters,
as the [MongoDB](mongodb.md#how-permissions-are-indexed) and
[Redis](redis.md#how-permissions-are-indexed) backends do with theirs. Its chunk is found like any
other, and a value that is only the first part of a longer one does not match it. Terms of 32,766
bytes or fewer are stored as before, and a keyword field cannot index a longer one, so an index
written by an earlier 3.x release needs nothing done. `permission_terms` writes the same form.

Do not give `wardowl_terms` an `ignore_above`, and do not create the index with the
`index.mapping.ignore_above` setting or in an index mode that sets one (`logsdb` sets 8,191). A
value longer than that, counted in characters, is left out of the index: Elasticsearch says such
strings "will not be indexed or stored"
([`ignore_above`](https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/ignore-above)),
and OpenSearch that they "do not match any query"
([keyword field type](https://docs.opensearch.org/latest/mappings/supported-field-types/keyword/)).
A filter then never finds the chunk, and nothing reports it.

## What writes return

`set_metadata` and `delete` send bulk requests, whose response reports each operation's status
and result. `set_metadata` returns the ids whose update succeeded; an update of a document that is
not stored fails with status 404 (`document_missing_exception`), which the backend ignores, as
before. `delete` returns the ids whose delete has the result `deleted`; a delete of a document that
is not stored succeeds with the result `not_found`. See the bulk API of
[Elasticsearch](https://www.elastic.co/guide/en/elasticsearch/reference/8.19/docs-bulk.html) and
[OpenSearch](https://docs.opensearch.org/latest/api-reference/document-apis/bulk/), and
[Checking that a change reached the chunks](../operations.md#checking-that-a-change-reached-the-chunks).

## Indexes written by other tools

A document without `wardowl_terms` is invisible to a pre-filtered search: its metadata may say it
is readable, but no tag matches. Post-filtering still finds it and checks its metadata. To make such
an index fully searchable, add the field to each document in your ingestion pipeline:

```python
from wardowl.backends.elasticsearch import TERMS_FIELD, permission_terms

document[TERMS_FIELD] = permission_terms(document["metadata"])
```

and map `wardowl_terms` as `keyword`, without `ignore_above` ([Long values](#long-values)). A
document without a `metadata` object carries no permissions, so the re-check denies it.

The terms are derived from the metadata: recompute them with `permission_terms` in the same write
as every change to a document's metadata, as `set_metadata` does. A tool that changes the metadata
alone leaves the old terms. Terms that grant more than the metadata let the pre-filtered search find
the document, and the re-check drops it and counts it in `violations`; terms that grant less hide
it from pre-filtered searches, and nothing reports it.

## Indexes created by needtoknow 1.x

needtoknow 1.x mapped its terms as `needtoknow_terms`, with `dynamic: false`, under which a field
the mapping lacks is kept in `_source` but never indexed
([Elasticsearch](https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/dynamic),
[OpenSearch](https://docs.opensearch.org/latest/mappings/mapping-parameters/dynamic/)), so no filter
on `wardowl_terms` can match a document of such an index, whoever wrote the document. Every
pre-filtered search would come back empty, with no error; CI shows this on both engines.
`create_index` on an index that exists reads its mapping and raises `ValueError` if it maps
`needtoknow_terms` and not `wardowl_terms`; for a name that resolves to several indexes, such as an
alias, it checks each of them. It changes nothing in the index. Write such an index's chunks into a
new one ([Upgrading](../upgrading.md#2-index-your-chunks-again)). The backend itself does not read
the mapping, so an application that never calls `create_index` is not checked.

## Limits

Both engines return at most 10,000 hits per search, so a search with `k` above 10,000 raises
`ValueError` rather than return 10,000 hits as if no more matched. A `terms` query holds at most
`index.max_terms_count` values (65,536 by default), which bounds how many groups a single
subject's filter can name; see [Operations](../operations.md#subjects-in-very-many-groups).

## Partial results

Every search sends `allow_partial_search_results=false`, so a shard that fails or times out fails
the search instead of leaving its hits out. An answer that still reports a failed shard
(`_shards.failed` above 0) or `timed_out: true` raises `RuntimeError` naming the engine, rather than
return its hits as complete.
