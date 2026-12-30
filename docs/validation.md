# Validation under load and failure

Do permissions still hold when they change under load, when the database is killed, and when a
permission service hangs? The unit tests cannot answer that, so these runs do, against real servers.
**The pass criteria were written down before each run and not changed afterwards. Two of them failed.**

Run on 2026-12-29 and 30 on machines with 4 virtual CPUs, on wardowl's code just after 3.3.1. The
Redis and Qdrant runs already had the fix to Redis's `create_index` that 3.3.2 released. The
[scripts, criteria and raw results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation)
are in the repository. The project ran these tests itself; nobody outside it has repeated them yet.

## Results

"Leak" means a returned chunk that no version of the permissions valid during that search allows.

| Question | Result |
|---|---|
| Do permissions hold while they change under load and the server is killed? | **Yes** on PostgreSQL with pgvector, Redis and Qdrant: 24.3 million returned chunks checked, no leak. The only error was `SearchError`, and the permissions stored at the end were the last ones written |
| Does `invalidate()` hold under load? | **Yes** on all three: 2.7 million returned chunks checked, none from an older answer |
| Would these tests notice a leak? | **Yes.** On every store, two retrievers broken on purpose were caught |
| Does memory grow, or the number of threads or connections? | **No** on PostgreSQL and Redis. **Failed on Qdrant:** its connections moved between 5 and 13 instead of staying constant. They did not keep growing, and memory grew by 0.3% |
| Do OpenFGA and SpiceDB keep permissions right while groups change, and when the service hangs or dies? | **Yes** for OpenFGA. **Failed for SpiceDB on 3.3.1:** a cache created just after a revocation kept the old answer ([advisory](https://github.com/muzakkirhussain011/wardowl/security/advisories/GHSA-xcrj-85h2-xwrp)). Fixed in 3.3.2 and in five older lines, and the same test then passes |
| Do the tests notice small faults planted in the security code? | 810 of 978 at first (82.8%), 899 (91.9%) with the tests added since. The other 79 were read one by one, and none changes anything a caller could rely on |
| Do the oldest client versions the extras allow work? | **Failed** for Qdrant's client and for Haystack. Both minimum versions were raised, and CI now tests the oldest versions |

## Cost

On pgvector, wardowl added 0.26 ms to a query that takes 4.2 ms (medians). Requests that arrive at a
fixed rate wait when the machine is busy, so latency depends on how close that rate is to the peak:

| Requests per second | Share of peak | Median | p99 |
|---|---|---|---|
| 116 | 30% | 5.6 ms | 12 ms |
| 233 | 60% | 6.9 ms | 39 ms |
| 310 | 80% | 82 ms | 358 ms |
| 368 | 95% | 14.4 s | 26.9 s |

At 95% the queue keeps growing. Plan for less than 80% of the peak you measure on your own machines.

## What this does not show

- **Other stores under load.** Only pgvector, Redis and Qdrant had these long runs. The others are
  tested against real servers in CI, but not for hours under change and failure.
- **Your recall or latency.** The vectors were synthetic, and one machine ran the database, wardowl and
  the load. [Benchmarks](benchmarks.md) measures a real corpus. After the run, Redis found 97.9% of the
  true top 10 and Qdrant, at its default settings, 47.6%. Qdrant gives the same recall without wardowl.
  These vectors are unusually hard: on 200,000 real passages, Qdrant's defaults found at least 96.9%.
- **An outside view.** No independent security audit has been carried out. See
  [For security reviewers](review.md).
