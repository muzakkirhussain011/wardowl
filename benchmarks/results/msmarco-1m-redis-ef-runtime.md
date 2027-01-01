# Redis 8.10.2 on a million chunks, before and after wardowl's new default

Kaggle, 4 virtual CPUs, 2027-01-01, both in one session, with `load_bench.py` as in msmarco-1m-every-store.md.
Before: wardowl at 214e612, Redis's own `EF_RUNTIME` of 10. After: `create_index` sets `EF_RUNTIME` to 200.

## Before

### Load: 1000000 chunks in redis

Loaded in 456.5 s, then 0.0 s until the index was built. 1000000 documents, HNSW (M=16, EF_CONSTRUCTION=200). Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.998 | 100% | 2.42 | 3.01 | 0 |
| 0.1% | postfilter | 0.092 | 0% | 125.09 | 129.82 | 0 |
| 1.0% | prefilter | 0.996 | 100% | 10.57 | 12.2 | 0 |
| 1.0% | postfilter | 0.845 | 56% | 125.33 | 130.36 | 0 |
| 10.0% | prefilter | 0.899 | 100% | 2.38 | 3.15 | 0 |
| 10.0% | postfilter | 0.923 | 100% | 13.37 | 15.39 | 0 |
| 100.0% | prefilter | 0.758 | 100% | 1.6 | 2.13 | 0 |
| 100.0% | postfilter | 0.899 | 100% | 2.95 | 3.28 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 92.0 (88.7 to 92.9) | 10.82 | 11.42 | 11.96 | 0 | 54720 | 0 |
| 1.0% | 2 | 182.0 (181.6 to 182.4) | 10.81 | 12.51 | 13.13 | 0 | 109230 | 0 |
| 1.0% | 4 | 292.8 (289.8 to 295.5) | 13.18 | 17.19 | 19.46 | 0 | 175700 | 0 |
| 1.0% | 8 | 326.7 (326.3 to 327.7) | 24.16 | 30.53 | 34.8 | 0 | 196330 | 0 |
| 1.0% | 16 | 326.1 (325.7 to 327.7) | 48.62 | 55.69 | 62.55 | 0 | 196320 | 0 |

## After

### Load: 1000000 chunks in redis

Loaded in 458.8 s, then 0.0 s until the index was built. 1000000 documents, HNSW (M=16, EF_CONSTRUCTION=200). Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.998 | 100% | 2.55 | 3.01 | 0 |
| 0.1% | postfilter | 0.093 | 0% | 124.12 | 129.46 | 0 |
| 1.0% | prefilter | 0.996 | 100% | 11.02 | 12.13 | 0 |
| 1.0% | postfilter | 0.845 | 56% | 124.87 | 130.44 | 0 |
| 10.0% | prefilter | 0.953 | 100% | 3.11 | 4.36 | 0 |
| 10.0% | postfilter | 0.942 | 100% | 14.25 | 17.23 | 0 |
| 100.0% | prefilter | 0.972 | 100% | 2.81 | 3.77 | 0 |
| 100.0% | postfilter | 0.972 | 100% | 4.06 | 5.24 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 90.9 (90.6 to 91.3) | 10.92 | 11.56 | 12.2 | 0 | 54570 | 0 |
| 1.0% | 2 | 176.6 (176.2 to 178.7) | 11.04 | 12.9 | 13.49 | 0 | 106330 | 0 |
| 1.0% | 4 | 287.6 (287.1 to 289.7) | 13.44 | 17.4 | 19.82 | 0 | 172960 | 0 |
| 1.0% | 8 | 320.3 (319.6 to 321.5) | 24.66 | 31.03 | 35.85 | 0 | 192500 | 0 |
| 1.0% | 16 | 323.5 (322.8 to 325.3) | 49.19 | 55.4 | 59.33 | 0 | 194700 | 0 |
