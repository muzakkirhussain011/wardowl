# PostgreSQL with pgvector on a million chunks: the defaults and two deeper searches

Kaggle, 4 virtual CPUs, 2027-01-01, all in one session, with `load_bench.py` as in msmarco-1m-every-store.md.

## Defaults

### Load: 1000000 chunks

COPY 39.7 s, GIN index 3.4 s, HNSW index 312.6 s, total size 4071 MB. hnsw.ef_search: default (40).

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.966 | 100% | 14.0 | 113.19 | 0 |
| 0.1% | postfilter | 0.094 | 0% | 95.97 | 118.49 | 0 |
| 1.0% | prefilter | 0.929 | 100% | 31.08 | 59.82 | 0 |
| 1.0% | postfilter | 0.835 | 57% | 91.53 | 111.56 | 0 |
| 10.0% | prefilter | 0.887 | 100% | 6.92 | 9.9 | 0 |
| 10.0% | postfilter | 0.916 | 100% | 15.34 | 40.51 | 0 |
| 100.0% | prefilter | 0.887 | 100% | 5.37 | 6.63 | 0 |
| 100.0% | postfilter | 0.887 | 100% | 5.01 | 6.16 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 29.3 (28.1 to 29.4) | 32.91 | 60.05 | 65.99 | 0 | 17370 | 0 |
| 1.0% | 2 | 57.2 (56.7 to 57.4) | 33.41 | 61.73 | 66.46 | 0 | 34310 | 0 |
| 1.0% | 4 | 91.2 (85.8 to 92.0) | 41.21 | 87.25 | 92.89 | 0 | 53940 | 0 |
| 1.0% | 8 | 87.4 (81.4 to 88.0) | 86.26 | 180.12 | 200.97 | 0 | 51500 | 0 |
| 1.0% | 16 | 83.4 (75.5 to 84.8) | 180.07 | 366.46 | 399.13 | 0 | 48990 | 0 |

## `candidates=100`

### Load: 1000000 chunks

COPY 35.1 s, GIN index 3.4 s, HNSW index 314.8 s, total size 4071 MB. hnsw.ef_search: default (40).

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.972 | 100% | 15.26 | 179.63 | 0 |
| 0.1% | postfilter | 0.093 | 0% | 100.96 | 125.04 | 0 |
| 1.0% | prefilter | 0.949 | 100% | 87.91 | 100.62 | 0 |
| 1.0% | postfilter | 0.834 | 55% | 95.32 | 119.72 | 0 |
| 10.0% | prefilter | 0.978 | 100% | 42.2 | 144.63 | 0 |
| 10.0% | postfilter | 0.913 | 100% | 19.64 | 65.97 | 0 |
| 100.0% | prefilter | 0.951 | 100% | 8.68 | 10.89 | 0 |
| 100.0% | postfilter | 0.951 | 100% | 7.54 | 9.55 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 11.0 (10.6 to 11.2) | 90.4 | 106.82 | 112.94 | 0 | 6570 | 0 |
| 1.0% | 2 | 22.1 (21.2 to 22.2) | 90.0 | 104.26 | 121.35 | 0 | 13150 | 0 |
| 1.0% | 4 | 32.9 (32.2 to 33.3) | 121.11 | 140.77 | 162.6 | 0 | 19750 | 0 |
| 1.0% | 8 | 29.9 (29.2 to 31.3) | 257.67 | 322.04 | 650.31 | 0 | 18290 | 0 |
| 1.0% | 16 | 29.8 (24.4 to 29.8) | 533.82 | 623.04 | 682.05 | 0 | 17050 | 0 |

## `candidates=50, max_scan_tuples=200_000, scan_mem_multiplier=4`

### Load: 1000000 chunks

COPY 49.6 s, GIN index 3.8 s, HNSW index 334.7 s, total size 4071 MB. hnsw.ef_search: default (40).

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.994 | 100% | 13.02 | 520.92 | 0 |
| 0.1% | postfilter | 0.093 | 0% | 102.13 | 124.62 | 0 |
| 1.0% | prefilter | 0.985 | 100% | 132.69 | 192.98 | 0 |
| 1.0% | postfilter | 0.836 | 56% | 100.61 | 126.22 | 0 |
| 10.0% | prefilter | 0.966 | 100% | 19.11 | 26.47 | 0 |
| 10.0% | postfilter | 0.915 | 100% | 18.26 | 23.85 | 0 |
| 100.0% | prefilter | 0.937 | 100% | 23.07 | 34.51 | 0 |
| 100.0% | postfilter | 0.937 | 100% | 8.97 | 29.51 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 7.4 (7.2 to 7.5) | 132.7 | 188.86 | 200.1 | 0 | 4440 | 0 |
| 1.0% | 2 | 14.1 (14.0 to 14.5) | 139.84 | 202.22 | 226.72 | 0 | 8570 | 0 |
| 1.0% | 4 | 23.1 (21.2 to 23.1) | 169.9 | 243.92 | 273.43 | 0 | 13560 | 0 |
| 1.0% | 8 | 22.0 (20.3 to 22.0) | 364.69 | 518.19 | 590.81 | 0 | 12990 | 0 |
| 1.0% | 16 | 20.5 (18.4 to 21.0) | 769.8 | 1077.66 | 1199.47 | 0 | 12200 | 0 |
