# Validation under load and failure

What the unit, property and acceptance tests leave open, tested with pass criteria written down before the first run
(2026-12-29). A criterion that fails is reported as failed; it is not changed afterwards. The
[results](https://muzakkirhussain011.github.io/wardowl/validation.html) are in the documentation, and the raw numbers in
`results/`.

| # | Question | Script | Passes when |
|---|---|---|---|
| V1 | Do permissions hold while they change under load, and the database fails? | `soak.py` phase A | No hit that no version of the permissions valid during its retrieval allows; no write with an older revision accepted; the only errors are `SearchError`; after the run the stored permissions equal the last ones written |
| V2 | Does `invalidate()` hold under load? | `soak.py` phase B | No retrieval that starts after `invalidate()` returns uses an older answer |
| V3 | Would V1 and V2 notice a leak? | `soak.py` controls | Each deliberately broken retriever is caught |
| V4 | Does memory, or the number of threads or connections, grow? | `soak.py` phase C | After warm-up, resident memory grows by less than 5% over the phase; threads and connections stay constant |
| V5 | What does wardowl add to a query, and how does latency behave at a fixed arrival rate? | `soak.py` phase D | Reported, no threshold. Latency counts from when a request was due, so queueing is included |
| V6 | Would the tests notice a fault in the security code? | `mutation.py` | Reported as a share with its interval. Every surviving fault in `authz`, `filters`, `retriever`, `caching` and `fusion` is read and classed as harmless, or gets a test |
| V7 | Do the oldest client versions the extras allow work? | `oldest.py` | Every adapter test that can run without a server passes |
| V8 | Do OpenFGA and SpiceDB, as real servers, keep permissions right while group memberships change under load, and when the server hangs or dies? | `services.py` | No leak, allowing only the staleness the authorizer declares (none for OpenFGA with higher consistency and for fully consistent SpiceDB); no error while the server is healthy or after it recovers; only `AuthorizationError` while it hangs; no answer at all once it is dead |
| V9 | Do V1 to V4 hold on Qdrant and Redis too, when the server is killed again and again? | `soak_stores.py` | As V1 to V4: no leak, only `SearchError`, the stored permissions equal the last ones written, the controls are caught, no growth. Their backends have no revisions, so refusing an older write is not tested. Recall afterwards is reported, no threshold |
| V10 | Do V1 to V4 hold on Elasticsearch, OpenSearch and Weaviate too? | `soak_stores.py` | As V9, with nothing changed: each store at the settings wardowl's `create_index` or `create_collection` gives it, and the server killed about every two minutes |

Limits: one machine with 4 virtual CPUs runs the database, wardowl and the load generator; vectors are synthetic, so
recall and latency here do not stand for a real corpus (see `docs/benchmarks.md` for those); only the stores named above are soaked. OpenFGA and SpiceDB
keep their data in memory and hold 2,000 documents; V8 was added after V1 to V7 had started, before any result was seen; V9 on 2026-12-30, after the results of V1
to V8 and before its own; V10 on 2026-12-30, after the results of V9 and before its own.
