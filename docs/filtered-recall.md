---
description: Vector search with a metadata or permission filter can miss most of the best results without an error. Measured on ten vector stores, with the settings that repair those that fall short.
---

# When a filter makes vector search miss results

Add a filter to a vector search, such as a tenant, a group or a permission, and the store can return ten
results that match the filter and still not return the best ten. Nothing tells you: there is no error, and the
results look right. This page shows how often that happens on ten stores, and the settings that repair the
five that fall short. You don't need wardowl to use them.

## What we measured

200,000 real passages from MS MARCO, embedded with bge-small-en-v1.5 (384 dimensions), and 200 real questions.
Each passage belongs to one tenant, which holds 1% to 50% of them, and to one of 10 groups inside it. Users are in
1, 3 or 8 groups. That makes 60 cases for each store. Recall@10 is the share of the true top 10 among
what the user may read, found by comparing the question with every passage.

| Store | Settings | Worst case | Cases under 0.95 |
|---|---|---|---|
| Qdrant 1.21.0 | its defaults | **0.36** | 15 |
| LanceDB 0.42, IVF_PQ index | its defaults | **0.43** | 60 |
| Elasticsearch 9.5.5 | its index defaults, `num_candidates=100` | 0.83 | 52 |
| Redis 8.10.2 | its defaults | 0.85 | 15 |
| pgvector 0.8.7 | its defaults and `iterative_scan = relaxed_order` | 0.88 | 40 |
| Milvus 3.0.2 | HNSW index, `ef=100` | 0.96 | 0 |
| Chroma 1.5.9 | its defaults | 0.97 | 0 |
| Weaviate 1.39.12 | its defaults | 0.98 | 0 |
| MongoDB Atlas Local 8.0.30 | `numCandidates=100` | 0.98 | 0 |
| OpenSearch 3.9.0, Lucene engine | its defaults | 0.99 | 0 |

No store returned a passage that the filter should have kept out. The problem is only what is missing.

Chroma finds the right passages but takes long: 0.83 seconds for the median search, where the others took 3
to 24 milliseconds, with these settings or the ones below. wardowl 3.11 sends Chroma
[fewer conditions](integrations/chroma.md#how-the-filter-becomes-where), which shortens this; the figure is from before.

## Why it happens

An HNSW index is a graph: a search starts at one point and walks to nearer and nearer neighbours. A filter
takes points out of that graph. When it takes out many, the walk runs into dead ends and stops early.

Most stores know this, and search exactly when a filter admits few points. The trouble is in between: **too many
points for the exact search, too few to keep the graph connected.** On Qdrant the worst case was a user in
three groups that each hold 2% of the passages, which is an ordinary employee.

Two other causes look the same from outside:

- **The search stops too soon.** Redis keeps 10 candidates by default, and pgvector's iterative scan stops at
  the first ten rows that match, which need not be the nearest ten.
- **The index compares shortened vectors.** LanceDB's IVF_PQ and Elasticsearch's `bbq_hnsw` are smaller and
  faster because they keep an approximation of each vector. Without ranking more candidates again with the full
  vectors, near results change places.

## The settings that repair it

Each of these found at least 0.96 in all 60 cases. They cost speed, so measure both. The
last column is on a million passages, for users who may read 1% of them.

| Store | Setting | Worst case | Most searches a second |
|---|---|---|---|
| Qdrant | `full_scan_threshold` of 60,000 KB, and ACORN above it | 0.97 | 224 instead of 239 |
| LanceDB | 100 partitions, 500 rows ranked again | 0.97 | 52 instead of 236 |
| Elasticsearch | 1,000 candidates, 10 times k ranked again | 0.97 | 249 instead of 296 |
| Redis | `EF_RUNTIME` 200 | 0.97 | 324 instead of 327 |
| pgvector | take the nearest 10 of 100 rows | 0.97 | 33 instead of 91 |

On a million passages two of them still fell short of 0.95 at one share: Elasticsearch found 0.94 for
users who may read 10%, and pgvector 0.949 at 1%.

### Qdrant

```python
from qdrant_client import models

client.update_collection("docs", hnsw_config=models.HnswConfigDiff(full_scan_threshold=60_000))

client.query_points(
    "docs",
    query=vector,
    query_filter=permissions,
    limit=10,
    search_params=models.SearchParams(acorn=models.AcornSearchParams(enable=True, max_selectivity=1.0)),
)
```

The threshold is a size, so it depends on your vectors: 60,000 KB is 40,000 vectors of 384 dimensions, or
10,000 of 1,536, in each segment. Raising `hnsw_ef` alone did not repair the worst case: 512 left it at 0.60.
ACORN needs Qdrant 1.16; older servers ignore it without an error. [More on Qdrant](integrations/qdrant.md#permission-filters-and-recall)

### LanceDB

```python
table.search(vector).where(permissions, prefilter=True).nprobes(100).refine_factor(50).limit(10)
```

`refine_factor` multiplies the limit, so 50 ranks 500 rows again. [More on LanceDB](integrations/lancedb.md#search-depth)

### Elasticsearch

```python
client.indices.put_mapping(
    index="docs",
    properties={
        "embedding": {
            "type": "dense_vector",
            "dims": 384,
            "similarity": "cosine",
            "index_options": {"type": "bbq_hnsw", "rescore_vector": {"oversample": 10}},
        }
    },
)
client.search(
    index="docs",
    knn={"field": "embedding", "query_vector": vector, "k": 10, "num_candidates": 1000, "filter": permissions},
)
```

This is for vectors of 384 dimensions or more on Elasticsearch 9.1 and later, which index them with
`bbq_hnsw`. The mapping changes in place; nothing is indexed again.
[More on Elasticsearch](integrations/elasticsearch.md#what-the-defaults-find)

### Redis

```text
FT.SEARCH docs "(@groups:{hr | eng})=>[KNN 10 @embedding $vec EF_RUNTIME 200]" PARAMS 2 vec ... DIALECT 2
```

Or set `EF_RUNTIME 200` on the field in `FT.CREATE`; an existing index cannot be changed.
[More on Redis](integrations/redis.md#search-breadth)

### PostgreSQL with pgvector

Ask for more rows than you need, inside a transaction, and keep the nearest:

```postgresql
SET LOCAL hnsw.iterative_scan = relaxed_order;

WITH candidates AS MATERIALIZED (
    SELECT id, content, embedding <=> $1 AS distance
    FROM chunks WHERE groups && $2
    ORDER BY distance LIMIT 100
)
SELECT id, content FROM candidates ORDER BY distance LIMIT 10;
```

[More on pgvector](integrations/pgvector.md#search-depth)

## Measure your own

Your vectors, groups and sizes differ from ours. Take 200 real questions and some real users, and compare each answer
with an exact one:

```python
import numpy as np


def recall(found_ids, question, vectors, ids, readable, k=10):
    """The share of the true top k that the store returned. `vectors` are normalized."""
    allowed = np.flatnonzero(readable)
    nearest = allowed[np.argsort(-(vectors[allowed] @ question))[:k]]
    return len({ids[i] for i in nearest} & set(found_ids)) / len(nearest)
```

Choose the users with care, and look at the worst one, not the average. On Qdrant's defaults more than half of the
cases found over 0.99 of the true top 10, while one kind of user got 0.36. Measure again after permissions
have been changing for a while, and after the collection has grown.

With wardowl, `recall_sample_rate=0.01` does this in production for one search in a hundred, on stores that can
also search exactly ([Short results](concepts.md#short-results)). Since 3.5 its defaults for Qdrant, LanceDB,
Elasticsearch and Redis are the settings above, and `PgVectorBackend(candidates=100)` is the one for pgvector.

## Limits

One corpus, one embedding model and a machine with 4 virtual CPUs, on 2027-01-01, in several sessions. The
passages are real; the tenants and groups were assigned, by chance and by topic. Other data will give other
numbers. The [scripts, the criteria written before each run and the raw
results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation) are V18 to V26, and [Benchmarks](benchmarks.md#tenant-and-group-filters-by-store) has every setting we tried.
