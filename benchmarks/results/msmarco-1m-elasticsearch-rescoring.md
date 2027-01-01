# Elasticsearch 9.5.5 on a million chunks: the old default and three others

Kaggle, 4 virtual CPUs, 2027-01-01, all in one session, with `load_bench.py` as in msmarco-1m-every-store.md.
The second is wardowl's default since 3.5.

## Up to wardowl 3.4: Elasticsearch's own `bbq_hnsw` (rescoring 3 times k), 100 candidates

### Load: 1000000 chunks in elasticsearch

Loaded in 1140.8 s, then 0.2 s until the index was built. 1000000 documents, 2.4 GiB. Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.937 | 100% | 17.98 | 31.68 | 0 |
| 0.1% | postfilter | 0.090 | 0% | 159.46 | 257.2 | 0 |
| 1.0% | prefilter | 0.655 | 100% | 12.52 | 36.75 | 0 |
| 1.0% | postfilter | 0.823 | 54% | 148.05 | 194.01 | 0 |
| 10.0% | prefilter | 0.806 | 100% | 6.94 | 17.04 | 0 |
| 10.0% | postfilter | 0.930 | 100% | 22.96 | 63.92 | 0 |
| 100.0% | prefilter | 0.874 | 100% | 8.25 | 10.97 | 0 |
| 100.0% | postfilter | 0.955 | 100% | 7.2 | 8.92 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 152.7 (144.6 to 153.2) | 6.37 | 7.6 | 9.7 | 0 | 90110 | 0 |
| 1.0% | 2 | 215.5 (198.1 to 217.9) | 9.14 | 11.42 | 12.91 | 0 | 126320 | 0 |
| 1.0% | 4 | 267.8 (264.2 to 268.9) | 14.42 | 21.21 | 24.71 | 0 | 160250 | 0 |
| 1.0% | 8 | 295.9 (293.0 to 297.7) | 25.82 | 42.93 | 53.3 | 0 | 177430 | 0 |
| 1.0% | 16 | 294.2 (293.0 to 294.5) | 32.3 | 57.28 | 78.56 | 0 | 176630 | 0 |

## Since 3.5: `bbq_hnsw`, rescoring 10 times k, 1,000 candidates

### Load: 1000000 chunks in elasticsearch

Loaded in 1155.5 s, then 2.8 s until the index was built. 1000000 documents, 2.5 GiB. Search breadth: 1000. Index type: {"type": "bbq_hnsw", "rescore_vector": {"oversample": 10}}.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.997 | 100% | 5.54 | 10.2 | 0 |
| 0.1% | postfilter | 0.094 | 0% | 175.22 | 200.78 | 0 |
| 1.0% | prefilter | 0.989 | 100% | 9.29 | 11.0 | 0 |
| 1.0% | postfilter | 0.862 | 57% | 166.92 | 196.0 | 0 |
| 10.0% | prefilter | 0.941 | 100% | 10.37 | 16.93 | 0 |
| 10.0% | postfilter | 0.982 | 100% | 25.5 | 39.97 | 0 |
| 100.0% | prefilter | 0.972 | 100% | 6.98 | 9.47 | 0 |
| 100.0% | postfilter | 0.989 | 100% | 8.46 | 9.51 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 131.4 (107.7 to 132.2) | 7.3 | 8.62 | 9.91 | 0 | 74270 | 0 |
| 1.0% | 2 | 182.1 (179.4 to 183.5) | 10.9 | 13.09 | 14.26 | 0 | 109030 | 0 |
| 1.0% | 4 | 229.4 (225.7 to 230.7) | 17.0 | 24.1 | 28.54 | 0 | 137260 | 0 |
| 1.0% | 8 | 248.6 (243.7 to 249.5) | 30.96 | 48.83 | 61.06 | 0 | 148520 | 0 |
| 1.0% | 16 | 246.0 (245.2 to 246.3) | 39.36 | 65.05 | 88.75 | 0 | 147830 | 0 |

## `int8_hnsw`, 1,000 candidates

### Load: 1000000 chunks in elasticsearch

Loaded in 1163.9 s, then 2.1 s until the index was built. 1000000 documents, 3.0 GiB. Search breadth: 1000. Index type: int8_hnsw.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.989 | 100% | 5.23 | 9.05 | 0 |
| 0.1% | postfilter | 0.094 | 0% | 143.53 | 166.88 | 0 |
| 1.0% | prefilter | 0.982 | 100% | 8.43 | 17.77 | 0 |
| 1.0% | postfilter | 0.828 | 54% | 122.78 | 153.32 | 0 |
| 10.0% | prefilter | 0.931 | 100% | 10.87 | 102.6 | 0 |
| 10.0% | postfilter | 0.965 | 100% | 35.79 | 184.5 | 0 |
| 100.0% | prefilter | 0.974 | 100% | 7.11 | 9.3 | 0 |
| 100.0% | postfilter | 0.974 | 100% | 8.44 | 10.77 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 140.6 (139.8 to 141.9) | 6.87 | 7.91 | 9.0 | 0 | 84480 | 0 |
| 1.0% | 2 | 186.4 (184.0 to 188.6) | 10.5 | 12.8 | 14.13 | 0 | 111840 | 0 |
| 1.0% | 4 | 229.3 (227.6 to 229.8) | 17.01 | 24.28 | 28.66 | 0 | 137410 | 0 |
| 1.0% | 8 | 245.3 (241.2 to 249.5) | 31.6 | 48.9 | 60.84 | 0 | 147330 | 0 |
| 1.0% | 16 | 248.6 (247.0 to 248.8) | 38.79 | 65.27 | 85.08 | 0 | 149160 | 0 |

## `int8_hnsw`, rescoring 3 times k, 500 candidates

### Load: 1000000 chunks in elasticsearch

Loaded in 1176.1 s, then 2.2 s until the index was built. 1000000 documents, 3.0 GiB. Search breadth: 500. Index type: {"type": "int8_hnsw", "rescore_vector": {"oversample": 3}}.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 1.000 | 100% | 7.62 | 8.92 | 0 |
| 0.1% | postfilter | 0.094 | 0% | 152.07 | 176.03 | 0 |
| 1.0% | prefilter | 1.000 | 100% | 7.26 | 8.34 | 0 |
| 1.0% | postfilter | 0.853 | 57% | 128.07 | 135.99 | 0 |
| 10.0% | prefilter | 0.941 | 100% | 8.07 | 10.65 | 0 |
| 10.0% | postfilter | 0.971 | 100% | 22.28 | 37.81 | 0 |
| 100.0% | prefilter | 0.988 | 100% | 6.19 | 7.26 | 0 |
| 100.0% | postfilter | 0.988 | 100% | 7.5 | 8.32 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 136.5 (100.6 to 140.9) | 7.09 | 8.01 | 9.14 | 0 | 75620 | 0 |
| 1.0% | 2 | 186.2 (181.0 to 187.9) | 10.61 | 12.92 | 14.35 | 0 | 111040 | 0 |
| 1.0% | 4 | 229.0 (228.9 to 230.0) | 16.94 | 24.25 | 28.82 | 0 | 137650 | 0 |
| 1.0% | 8 | 249.7 (236.2 to 251.1) | 30.88 | 48.97 | 58.72 | 0 | 147510 | 0 |
| 1.0% | 16 | 250.4 (250.4 to 251.0) | 38.38 | 64.45 | 87.96 | 0 | 150670 | 0 |
