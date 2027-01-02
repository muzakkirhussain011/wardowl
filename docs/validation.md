# Validation under load and failure

Do permissions still hold when they change under load, when the database is killed, and when a
permission service hangs? The unit tests cannot answer that, so these runs do, against real servers.
**The pass criteria were written down before each run. One was loosened afterwards, and the table says
which. Failures are marked in bold below.**

Run from 2026-12-29 to 2027-01-02 on machines with 4 virtual CPUs. The runs on PostgreSQL and the permission
services used wardowl's code just after 3.3.1. Those on the five other stores used the code of 3.4, with a
`search_timeout` of 5 seconds, before its last change, which concerns asynchronous clients only: these
runs search synchronously. The main run, with permissions changing under load and the server killed,
lasted 2 hours on each store, after a first one of 30 minutes on the five. The figures below are from
the 2-hour runs. PostgreSQL was killed once, and connections to it more than 1,900 times; the other
servers were killed 39 to 59 times each. The
[scripts, criteria and raw results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation)
are in the repository. The project ran these tests itself; nobody outside it has repeated them yet.

## Results

"Leak" means a returned chunk that no version of the permissions valid during that search allows.

| Question | Result |
|---|---|
| Do permissions hold while they change under load and the server is killed? | **Yes** on PostgreSQL with pgvector, Redis, Qdrant, Elasticsearch, OpenSearch and Weaviate: 75.4 million returned chunks checked, no leak. The only error was `SearchError`, and the permissions stored at the end were the last ones written |
| Does `invalidate()` hold under load? | **Yes** on all six: 11.0 million returned chunks checked, none from an older answer |
| Would these tests notice a leak? | **Yes.** On every store, two retrievers broken on purpose were caught |
| Does memory grow, or the number of threads or connections? | **No** on PostgreSQL, Redis, Elasticsearch and Weaviate. **Failed on Qdrant and OpenSearch:** their connections moved between 6 and 13, and between 8 and 13, instead of staying constant. They did not keep growing. On Qdrant 2 of 492,671 searches also failed while the server was running, and each ended one of the test's 8 callers. That comes from Qdrant's client, which [does not reuse connections to `localhost`](integrations/qdrant.md#qdrant-on-the-same-machine). Memory grew by at most 0.6% |
| When a store dies or stops answering, does every search fail closed, and how soon? | **Yes** on ten stores: no search returned anything. **"How soon" failed on four**, even with the limits we recommend for each client. A search waited 70 seconds on Milvus, and more than 5 minutes on PostgreSQL and the Chroma server, once they stopped answering. It waited 63 seconds on a Weaviate that was down, and Weaviate's client needed another minute to recover ([all times](operations.md#when-the-vector-store-stops-answering)) |
| Does `search_timeout` bound the wait on every store? | **Yes** on all ten, as released in wardowl 3.4. With `search_timeout=2`, 100 searches from 50 threads and then 100 at once on one event loop all ended within 2.6 seconds. **An earlier version failed on nine:** its late searches held the event loop's threads, and the last of the 100 took 4 seconds |
| Does it hold with the stores' asynchronous clients too? | **Yes** on all eight stores that have one. **An earlier version failed on PostgreSQL:** psycopg waits for the server again when a search is cancelled, so once PostgreSQL stopped answering, a limit of 2 seconds took 12 |
| Does a filtered search find the right chunks, for users in several groups of a tenant? | **Failed at the defaults** of Qdrant (as little as 36% of the true top 10), LanceDB (43%), Elasticsearch (83%), Redis (85%) and pgvector (88%). Weaviate, OpenSearch and MongoDB found at least 98%, Chroma 97% and Milvus 96%. No store returned a chunk the user may not read. Since 3.5 wardowl's defaults find at least 96% on Qdrant, Redis, LanceDB and Elasticsearch. For pgvector, [other settings](benchmarks.md#tenant-and-group-filters-by-store) reach 95% |
| Does the Confluence sync let in exactly the people the site lets in? | **Yes.** On a live Confluence Cloud site its answers were compared with Confluence's own 1,632 times, for pages, blog posts, folders, whiteboards and databases, while groups, restrictions, space access and places in the tree changed. There was no difference, and 470 of the answers were refusals. On a model of a site, 62,387 random sites: nobody was let in whom the site keeps out, and with three levels 0.02% of the permitted reads were refused |
| Does the Jira sync let in exactly the people the site lets in? | **Yes.** On a live Jira Cloud site its answers were compared with Jira's own 3,200 times, while permission schemes, project roles, security levels, project leads, assignees, reporters and custom fields changed. There was no difference, and 675 of the answers were refusals. The first attempt had 35 differences: Jira's own answers were still changing, minutes after a user had joined a group, and the test now waits until they are steady. On a model of a site, 29,872 random sites: nobody was let in whom the site keeps out, and nobody it lets in was refused |
| Does `wardowl mcp` answer exactly as the same objects built in Python? | **Yes** in every passage and its order, on PostgreSQL, Qdrant, Elasticsearch, OpenSearch and Chroma: 5,800 answers to random users, over stdio and over HTTP with signed tokens, through the MCP SDK's own client, and no passage the user may not read. **Scores differed on Elasticsearch in the first two runs**, in the fifth decimal. Elasticsearch moves its own scores by up to a millionth within minutes, for the library too, so the criterion now accepts a difference of 0.00001 in a score. The 18 requests and files that must be refused were refused on every store, and nothing was searched for them |
| Can people sign in to `wardowl mcp` through a real identity provider? | **Failed on 3.8.0:** with the MCP SDK's own client nobody could sign in, neither through Keycloak nor through Ory Hydra. **Yes** since 3.8.1, and with `mcp-remote` and Claude Code too. With the SDK's client, 24 people with random groups signed in on Keycloak's login page and got 600 answers, the same as from the library. Tokens of another application or realm, changed and expired ones were refused. Someone who left a group lost its passages with the next token. Other providers are not tested |
| Do people who sign in find Confluence's and Jira's content, each under their own Atlassian account? | **Yes.** On a live Atlassian site, with each person known by email address only, 2,368 answers were compared with Atlassian's own, and there was no difference; 661 of them were refusals. Behind Keycloak, with a model of Atlassian's APIs, 830 answers were the same as those computed without wardowl. **Two runs failed before that**, both from mistakes in the test: equal passages in its data, and a planted fault that the code undid |
| Does `wardowl sync` keep the store equal to what Confluence and Jira let each person read? | **Failed at first, yes since.** On a model of both sites that changes while a pass runs, the first version stored a text once with readers it had never had. A later one left comments out after an error while they were read. Both were corrected before the first release. Since then no rule was broken with 6,400 random sites, or when each single request and write of a pass was made to fail or to end it, 12 million in all. On a live Atlassian site, two runs with 288 searches each, as two people and after 63 edits in 4 rounds, found exactly what Atlassian's own checks let each of them read. A third run stopped early, because Atlassian refused one request and wardowl then ended the search with an error |
| Does Chroma answer filters of many values fast, and still right? | **Mostly.** Since 3.11 a search for a user in 300 groups takes one second on 200,000 chunks instead of 54, and with a list of 3,000 documents a quarter of a second instead of 524. With 1,000 groups it takes 1.75 seconds, over the limit of 1.5 set before, and recall was 0.988, where the single search that 3.10 had time for found all ten; 0.01 less was allowed. In 3,600 random cases, with 3.10 and 3.11 writing to the same collection in turn, both gave the same answers. In 2 of them both missed a stored chunk, because Chroma's own index no longer returned it. No search returned a chunk the user may not read, also while permissions changed |
| Do OpenFGA and SpiceDB keep permissions right while groups change, and when the service hangs or dies? | **Yes** for OpenFGA. **Failed for SpiceDB on 3.3.1:** a cache created just after a revocation kept the old answer ([advisory](https://github.com/muzakkirhussain011/wardowl/security/advisories/GHSA-xcrj-85h2-xwrp)). Fixed in 3.3.2 and in five older lines, and the same test then passes |
| Do the tests notice small faults planted in the security code? | 810 of 978 at first (82.8%), 899 (91.9%) with the tests added since. The other 79 were read one by one, and none changes anything a caller could rely on |
| Do the oldest client versions the extras allow work? | **Failed** for Qdrant's client and for Haystack. Both minimum versions were raised, and CI now tests the oldest versions |
| Do the newest client versions work, which `pip install` gives you today? | **Yes** for all 22 extras on 2026-12-31, each installed alone. CI repeats this every week. Tests that need a running server ran only for PostgreSQL |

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

- **Other stores under load.** Only the six named above had these runs. The others are tested against
  real servers in CI, but not under load while permissions change and the server fails.
- **Days or weeks of running.** The longest run lasted 2 hours.
- **Many permission changes on Elasticsearch and OpenSearch.** Those runs held only about 11,900 and
  7,400 changes, against 165,000 to 554,000 on the other stores. Each write there waits for the index to
  refresh by default, which is probably why.
- **Failing disks, or a network that drops packets.** The servers were killed, or put behind a proxy
  that stopped answering.
- **Your recall or latency.** The vectors were synthetic, and one machine ran the database, wardowl and
  the load. [Benchmarks](benchmarks.md) measures a real corpus. After the run, OpenSearch found 100% of
  the true top 10, Weaviate 99.9%, Redis 98.9%, Elasticsearch 72.0% and Qdrant, at its default settings, 57.8%. Qdrant gives the same recall without wardowl.
  These vectors are unusually hard. [Real passages](benchmarks.md#tenant-and-group-filters-by-store)
  are easier, but users in several small groups lose many chunks there too.
- **An outside view.** No independent security audit has been carried out. See
  [For security reviewers](review.md).
