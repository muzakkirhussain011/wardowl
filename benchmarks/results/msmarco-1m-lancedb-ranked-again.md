# LanceDB on a million chunks, before and after wardowl's new defaults

Kaggle, 4 virtual CPUs, 2027-01-01, both in one session, with `load_bench.py` as in msmarco-1m-lancedb.md.
Before: wardowl at 214e612, LanceDB's own search settings. After: `nprobes=100`, and 500 chunks ranked again with their full vectors.

## Before

### Load: 1000000 chunks in lancedb

Loaded in 18.7 s, then 48.3 s until the index was built. bulk-loaded with table.add; LanceDB's default vector index (IVF_PQ), cosine. Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.514 | 100% | 6.68 | 12.65 | 0 |
| 0.1% | postfilter | 0.083 | 0% | 92.01 | 119.25 | 0 |
| 1.0% | prefilter | 0.471 | 100% | 7.18 | 15.28 | 0 |
| 1.0% | postfilter | 0.442 | 53% | 90.64 | 120.03 | 0 |
| 10.0% | prefilter | 0.480 | 100% | 7.47 | 16.15 | 0 |
| 10.0% | postfilter | 0.481 | 100% | 23.13 | 36.23 | 0 |
| 100.0% | prefilter | 0.516 | 100% | 10.77 | 27.57 | 0 |
| 100.0% | postfilter | 0.516 | 100% | 8.41 | 14.06 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 121.0 (120.1 to 122.7) | 6.99 | 14.81 | 15.97 | 0 | 72790 | 0 |
| 1.0% | 2 | 170.5 (170.5 to 173.1) | 10.49 | 19.68 | 23.35 | 0 | 102860 | 0 |
| 1.0% | 4 | 206.4 (204.8 to 207.5) | 18.04 | 31.59 | 37.84 | 0 | 123830 | 0 |
| 1.0% | 8 | 229.3 (228.4 to 230.2) | 33.31 | 54.38 | 65.7 | 0 | 137720 | 0 |
| 1.0% | 16 | 236.1 (235.7 to 236.8) | 65.79 | 100.65 | 120.43 | 0 | 142110 | 0 |

## After

### Load: 1000000 chunks in lancedb

Loaded in 16.5 s, then 48.9 s until the index was built. bulk-loaded with table.add; LanceDB's default vector index (IVF_PQ), cosine. Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.996 | 100% | 27.29 | 28.72 | 0 |
| 0.1% | postfilter | 0.086 | 0% | 155.55 | 167.3 | 0 |
| 1.0% | prefilter | 0.989 | 100% | 30.87 | 32.48 | 0 |
| 1.0% | postfilter | 0.462 | 52% | 155.33 | 167.74 | 0 |
| 10.0% | prefilter | 0.967 | 100% | 32.04 | 33.39 | 0 |
| 10.0% | postfilter | 0.818 | 100% | 53.7 | 94.0 | 0 |
| 100.0% | prefilter | 0.955 | 100% | 45.67 | 47.78 | 0 |
| 100.0% | postfilter | 0.956 | 100% | 23.19 | 25.05 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 32.5 (32.5 to 32.6) | 30.57 | 31.8 | 33.49 | 0 | 19550 | 0 |
| 1.0% | 2 | 41.2 (40.5 to 42.7) | 48.37 | 55.44 | 59.99 | 0 | 24920 | 0 |
| 1.0% | 4 | 48.3 (47.9 to 48.3) | 82.16 | 103.25 | 114.77 | 0 | 28980 | 0 |
| 1.0% | 8 | 49.9 (48.9 to 50.8) | 159.19 | 195.81 | 213.96 | 0 | 30070 | 0 |
| 1.0% | 16 | 51.5 (51.5 to 52.2) | 308.76 | 383.93 | 419.21 | 0 | 31390 | 0 |
