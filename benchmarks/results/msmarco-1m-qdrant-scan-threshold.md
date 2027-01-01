# Qdrant 1.21.0 on a million chunks, before and after wardowl's new defaults

Kaggle, 4 virtual CPUs, 2027-01-01, both in one session, with `load_bench.py` as in msmarco-1m-qdrant.md.
Before: wardowl 3.4.0, Qdrant's own search settings. After: `create_collection` with `full_scan_threshold=60_000`, and ACORN above it.

## Before

### Load: 1000000 chunks in qdrant

Loaded in 498.5 s, then 349.9 s until the index was built. 1000000 points, 1000000 indexed vectors. Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.998 | 100% | 5.0 | 5.93 | 0 |
| 0.1% | postfilter | 0.095 | 0% | 156.06 | 177.44 | 0 |
| 1.0% | prefilter | 0.990 | 100% | 7.36 | 8.61 | 0 |
| 1.0% | postfilter | 0.855 | 57% | 143.36 | 151.68 | 0 |
| 10.0% | prefilter | 0.973 | 100% | 7.45 | 8.69 | 0 |
| 10.0% | postfilter | 0.955 | 100% | 23.55 | 69.04 | 0 |
| 100.0% | prefilter | 0.969 | 100% | 8.36 | 9.8 | 0 |
| 100.0% | postfilter | 0.969 | 100% | 7.42 | 8.25 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 135.8 (135.2 to 140.8) | 7.23 | 8.34 | 9.34 | 0 | 82380 | 0 |
| 1.0% | 2 | 202.4 (201.8 to 203.0) | 9.81 | 12.38 | 13.45 | 0 | 121470 | 0 |
| 1.0% | 4 | 235.4 (233.5 to 235.6) | 16.66 | 23.78 | 26.69 | 0 | 140960 | 0 |
| 1.0% | 8 | 239.0 (230.9 to 241.3) | 32.46 | 49.89 | 58.41 | 0 | 142350 | 0 |
| 1.0% | 16 | 197.5 (142.1 to 233.3) | 73.38 | 112.69 | 134.63 | 1 | 114840 | 0 |

## After

### Load: 1000000 chunks in qdrant

Loaded in 508.5 s, then 248.7 s until the index was built. 1000000 points, 1000000 indexed vectors. Search breadth: the store default.

### Recall and latency by selectivity (one query at a time)

| Selectivity | Strategy | Recall@k | Complete | p50 ms | p95 ms | Leaks |
|---|---|---|---|---|---|---|
| 0.1% | prefilter | 0.998 | 100% | 5.04 | 6.32 | 0 |
| 0.1% | postfilter | 0.093 | 0% | 155.22 | 179.84 | 0 |
| 1.0% | prefilter | 0.996 | 100% | 7.98 | 8.99 | 0 |
| 1.0% | postfilter | 0.852 | 56% | 144.02 | 153.18 | 0 |
| 10.0% | prefilter | 0.986 | 100% | 28.93 | 40.42 | 0 |
| 10.0% | postfilter | 0.954 | 100% | 23.72 | 27.23 | 0 |
| 100.0% | prefilter | 0.973 | 100% | 7.53 | 8.76 | 0 |
| 100.0% | postfilter | 0.970 | 100% | 7.3 | 8.2 | 0 |

### Throughput with concurrent users

Each row is the median of 3 runs of 20.0 s; requests/s also gives the slowest and fastest run. Errors, chunks checked and leaks are totals over the runs.

| Selectivity | Users | Requests/s | p50 ms | p95 ms | p99 ms | Errors | Chunks checked | Leaks |
|---|---|---|---|---|---|---|---|---|
| 1.0% | 1 | 101.4 (78.7 to 121.9) | 8.24 | 17.5 | 24.61 | 0 | 60420 | 0 |
| 1.0% | 2 | 180.4 (180.4 to 182.4) | 10.89 | 13.9 | 14.96 | 0 | 108660 | 0 |
| 1.0% | 4 | 213.3 (204.7 to 216.6) | 18.38 | 25.85 | 29.06 | 0 | 126990 | 0 |
| 1.0% | 8 | 223.3 (212.1 to 224.0) | 34.97 | 52.5 | 61.2 | 0 | 131990 | 0 |
| 1.0% | 16 | 223.5 (223.3 to 224.3) | 70.79 | 92.99 | 113.66 | 2 | 134520 | 0 |
