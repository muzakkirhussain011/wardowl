# Validation under load and failure

What the unit, property and acceptance tests leave open, tested with pass criteria written down before the first run
(2026-12-29). A criterion that fails is reported as failed; it is not changed afterwards, except once, in V29, which says so. The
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
| V11 | When a store dies or stops answering, does every search fail closed, how soon, and does the application recover by itself? | `outage.py` | During the outage no search returns anything, and `retrieve` raises only `SearchError`; an `aretrieve` its caller bounds with 2 seconds ends within 3; once the store answers again, the same client returns the same hits within 60 seconds. With the limits the documentation recommends, 5 seconds each, a search ends within 15. With each client's own defaults the time is reported, no threshold. A store whose client offers no limit fails that criterion |
| V12 | Does `search_timeout` hold on every store, with its client left at its own defaults? | `outage.py --search-timeout 2` | As V11, and: every search ends within 3 seconds, for one caller, for 50 threads making 100 searches and for 100 at once on one event loop; at most 83 searches are left running in threads (50 callers, and wardowl's own limit of 32 and one trial); after the 100, other work in the event loop's executor starts within a second |
| V13 | Do V9 and V10 hold for 2 hours, on 3.4.0, with a `search_timeout`? | `soak_stores.py --scale 4 --kill-every 120 --search-timeout 5` | As V9. The threads wardowl keeps for its searches are counted apart from the others: never more than the 8 callers |
| V14 | Does `search_timeout` hold for the asynchronous clients too, where an `aretrieve` needs no thread? | `outage.py --search-timeout 2 --async-client` | On the eight stores with an async client, left at its own defaults: during the outage no search returns anything and only `SearchError` is raised; two searches one after another and 100 at once on one event loop each end within 3 seconds; one its caller bounds with 1 second ends within 2; nothing holds the event loop for a second; both retrievers answer again within 60 seconds of the store's return, and by then no search is left running |
| V15 | Do the newest client versions work, which `pip install` gives a user today? | `.github/scripts/check_client_versions.py newest` | As V7, with each extra installed alone and everything at its newest release |
| V16 | Does the Confluence connector let in the people the site lets in? | `tests/test_sync_confluence.py`, on many more random sites | On a model of a site that answers in the documented shapes: nobody reads a page the site forbids, with any number of levels; where `fits` is true, everybody the site lets in reads it. The model's answers agree with Atlassian's published API description, or each difference is named. Every planted fault is found, or read and explained. A live site is not covered |
| V17 | What do several permission levels cost a search? | `levels_cost.py` | No chunk the reader may not see. Latency and recall are reported against one list with the same readers, no threshold |
| V18 | Does a search by tenant and group find the right chunks on Qdrant? | `tenant_recall.py` | On real text, recall@10 of at least 0.95 with Qdrant's defaults for every tenant size and number of groups, and no chunk the reader may not see. If the defaults miss it, the fastest setting that meets it is recommended, or becomes the default. Then the same with wardowl's defaults, on the same cases, on two tenants whose readers may read up to 90%, and on a million chunks |
| V19 | The same on the other stores | `tenant_recall_stores.py` | As V18, with each store's defaults in wardowl. Beside it the same readers through one field that names tenant and group together, to tell what the combination costs from what the index costs anyway. A miss of 0.95 is reported with the setting that repairs it, or with the store's own explanation |
| V20 | Are Qdrant's defaults enough for a filter on one field? | `tenant_recall.py --filter one` | As V18, with tenant and group named in one field. If the lowest case is under 0.90, the default changes for these filters too |
| V21 | Does a higher scan threshold, with ACORN above it, keep the recall without ACORN's cost? | `tenant_recall.py --full-scan-threshold`, with 30,000, 60,000 and 120,000 KB, and `benchmarks/load_bench.py` | As V18 and V20, and in the published benchmark at 1% readable at least 80% of the searches a second of Qdrant's defaults. The fastest threshold that passes becomes the default of `create_collection`; if none does, ACORN is recommended and not made the default |
| V22 | Do better defaults on PostgreSQL, Redis and LanceDB find the right chunks? | V19 again, and `benchmarks/load_bench.py` before and after, in one session | recall@10 of at least 0.95 in every case of V19, and at every share readable in the published benchmark. PostgreSQL: of `candidates=100`, and `candidates=50` with `max_scan_tuples=200_000` and `scan_mem_multiplier=4`, the one with the most searches a second among those that pass. Redis: `ef_runtime=200`. LanceDB: `nprobes=100, refine_factor=50`. A store that misses keeps its defaults, and its guide gives the setting |
| V23 | The same as V19 on Milvus, Chroma and MongoDB | `tenant_recall_stores.py` | As V19. Tried beside the defaults: a search breadth of 400 |
| V24 | Does a better default on Elasticsearch find the right chunks? | As V22, with four settings, and today's default beside those that pass V19 | As V22. Of the settings that pass both, the one with the most searches a second becomes the default for new indexes. If none does, the one with the best lowest recall becomes it only when that is at least 0.90 and today's default is under it at every share; the guide then names the case under 0.95 |
| V25 | Does LanceDB keep the recall when a fixed number of chunks is ranked again, whatever k is? | As V22 | `nprobes=100`, and 500 chunks ranked again. As V22, and a post-filtered search at 1% readable takes at most twice as long as before |
| V26 | Does the code that came out of V24 do what was measured? | `tenant_recall_stores.py`, with no setting given | As V19, for an index `create_index` makes, and for one filled with Elasticsearch's own options and changed with `put_mapping` afterwards |
| V27 | Does the Confluence connector agree with a live Confluence Cloud site? | `confluence_live.py`, with seeds 1 and 4 for pages and folders, and 2 and 3 for blog posts, whiteboards and databases too | No difference between the connector's answer and Confluence's `permission/check`, for an administrator and a second user, while access changes |
| V28 | Does the Jira connector agree with a live Jira Cloud site? | `jira_live.py --seeds 1 2 3 4`, and `tests/test_sync_jira.py` on many more random sites | No difference, in either direction, between the connector's answer and Jira's `permissions/check`, for an administrator and a second user, while access changes: at least 3 seeds, 1,000 answers and 200 refusals, with every kind of holder the site lets the script set. Before that, on a simulated site, ignored security levels and ignored groups of a role are found with every seed |
| V29 | Does `wardowl mcp` give each user exactly what the same objects built in Python give? | `mcp_command.py`, on pgvector, Qdrant, Elasticsearch, OpenSearch and Chroma, and on pgvector with OpenFGA; `tests/test_cli.py` with planted faults; the guide's own example | For each store, through the MCP SDK's own client, over stdio and over HTTP with signed tokens: the same answer as `PermissionedRetriever` for at least 200 random users and questions, and no chunk the user may not read. Every request or file that must be refused is refused, and nothing is searched for it. Every planted fault is noticed. The guide's example, word for word, starts from a wheel in an empty environment. No secret, token, question or group name in anything the command writes |
| V30 | Can people sign in to `wardowl mcp` through a real identity provider? | `mcp_sign_in.py`, with Keycloak 26.8.0 set up as the guide says, and with `--hydra` Ory Hydra 26.2.0, whose address has no path; seeds 1 and 2; `mcp_claude_code.py` | Given only the server's address and an application's id, the MCP SDK's own client and `mcp-remote` sign a person in on the provider's login page and search. 12 people with random groups get the same answers as from `PermissionedRetriever`, 25 questions each, and no chunk they may not read. No token, another application's, an ID token, another realm's and a changed one are refused with 401, and nothing is searched for them; so is a token once it has expired or its key was withdrawn. Someone who leaves a group loses its chunks with the next token, and someone who is disabled gets no new one. The controls are noticed. No password, token, question or group name in what the command writes |
| V31 | Do people who sign in find Confluence's and Jira's content, each under their own Atlassian account? | `tests/test_sync_atlassian.py` on many more random sites; `mcp_atlassian.py` with Keycloak 26.8.0 and a model of Atlassian's APIs, seeds 1 and 2; `atlassian_people_live.py` on a live site | At least 10,000 lookups agree with a model of the site. Behind Keycloak, 12 people with 25 questions each get the ten nearest of the chunks they may read, computed without wardowl, and no other chunk. Without an address verified on both sides they get the company's own chunks only. Someone who leaves a group loses its chunks within `remember` seconds and one more. While Atlassian does not answer, a search ends with an error. Three planted faults each give forbidden chunks. No address, account id, question, token or key in the log. On the live site each address finds its own account, and the comparisons of V27 and V28 find no difference with readers found by address |
| V32 | Does `wardowl sync` keep the store equal to what Confluence and Jira let each person read? | `tests/sync_model.py`, a model of both sites that changes, fails and stops between and in the middle of passes, with `tests/test_sync_pass.py` on many more seeds; `tests/test_sync_command.py`; faults planted one at a time; `sync_live.py` on a live site, seeds 1 and 2 | On the model, at least 300 seeds of at least 10 passes. After every pass without a change in the middle, each person finds the present text of exactly the items the site lets them read. At no moment does the store hold a text with readers that the item did not have while it had that text. After an end at any single request or write, the next pass brings both back. After a failing request nothing is removed, and the exit code says so. Every planted fault fails a test. On the live site, after each of 4 rounds of changes, a search as each of the two people finds exactly what Atlassian's own permission checks allow, and no passage of a page holds the text of a closed page that it includes |

Limits: one machine with 4 virtual CPUs runs the database, wardowl and the load generator; vectors are synthetic, so
recall and latency here do not stand for a real corpus (see `docs/benchmarks.md` for those); only the stores named above are soaked. OpenFGA and SpiceDB
keep their data in memory and hold 2,000 documents; V8 was added after V1 to V7 had started, before any result was seen; V9 on 2026-12-30, after the results of V1
to V8 and before its own; V10 on 2026-12-30, after the results of V9 and before its own; V11 on 2026-12-31, before its first run. V12 on the same day, with the setting it tests, before any result of V11 or its own was seen. Its first run passed on nine stores
(`results/search_timeout_first_run`), but by the time the event loop's 100 searches began, wardowl was already refusing them because of the threads' late ones.
The second run gave them a retriever of their own and **failed on all nine** (`results/search_timeout_second_run`): late searches held the event loop's few worker
threads, so the last of the 100 ended after 4 seconds, not 2. wardowl was changed to run them in threads of its own, 64 at most, before any release had the setting. The
third run kept every criterion and added one, set before it began: the event loop's 100 leave at most 64 searches running. It passed on all ten stores, and so did
the fourth, made after wardowl began to reuse its threads (`results/search_timeout`). From then on the threads counted as running include those that wait for
their next search. `search_timeout_cost.py` measures what the setting costs a search that is in time; it has no criterion. Reading the clients' code
had already shown that Chroma's and Milvus's would probably fail it. A proxy plays the outage, so what a failing disk or a network that drops packets does is
not covered.

V13 was added on 2026-12-31, after the results of V12 and before its own. Qdrant and OpenSearch missed one criterion of V4 before, that connections stay constant,
and will probably miss it again; it stays as it is. V14 was added on the same day, before its first run, after reading in psycopg's code that
it waits for the server again when a search is cancelled. It is run on the code before the change that followed and on the code after it.
The code before it, as first merged for 3.4.0, **failed on PostgreSQL** (`results/search_timeout_async_first_run`): with the server silent, a search with
`search_timeout=2` ended after 12 seconds, and one its caller bounded with 1 second after 2. The code after it passed on all eight stores
(`results/search_timeout_async`). V13 ran on the code before that change, which does not touch the synchronous searches it makes (`results/two_hours`).
As expected, Qdrant and OpenSearch missed the criterion on connections. Qdrant missed the one on threads as well: two of the 8 callers ended when a search
raised `SearchError` on a running server, caused by `Bad file descriptor`. `qdrant_connections.py` was written then, to find out why
(`results/qdrant_connections.jsonl`, each arm 10 minutes): Qdrant's client does the same without wardowl, since it does not reuse connections to `localhost`.
V15 was added on 2026-12-31, before its first run, when Dependabot could not move the lock to httpx 0.29, which `wardowl[pinecone]` already installs.
It passed on the code of 3.4.0 (`results/newest-clients-2026-12-31.txt`).

V16 and V17 were added on 2027-01-01, before any result of either was seen. V16 **passed on the model** (`results/confluence`): 62,387 random sites and 2.8 million decisions for
each of 1, 2, 3 and 6 levels, and nobody was let in whom the site keeps out. With three levels, 157 of the 711,169 permitted reads were lost to merging, and `fits` named each of those pages.
The model differs from Atlassian's API description in one thing: the description does not say that the parent of a page at the top of a space can be null. Of 44 planted
faults 41 fail a test. Two (11 and 24) remove a guard against an endless loop, and the tests hang, which counts as noticed; one (36) changes nothing. A live site is V27.
V17 (`results/levels`) leaked nothing. With wardowl's defaults since 3.5 (`qdrant-scan-threshold-*`) the lowest recall@10 on Qdrant was 0.977. Levels cost more there than with
ACORN alone (25 ms instead of 16 for three, 33 instead of 19 for five), because the exact scan checks every level of each chunk.

V18 to V21 were added on 2027-01-01, each before its first run, after a run on synthetic vectors had found 14% of the right chunks on Qdrant with filters
that combine fields. All results are in `results/tenant_recall`; no search of any of them returned a chunk its reader may not see.
V18 **failed on Qdrant's defaults** (`qdrant_first_run`): 19 of 90 cases under 0.95, the lowest 0.831. ACORN passed (0.989), also on two tenants and on a
million chunks (`qdrant_second_run_*`, lowest 0.984). V20 **failed too**, with a lowest case of 0.360 (`qdrant_one_field`), and again only ACORN passed
(0.966). But in the published benchmark ACORN alone took 62 ms instead of 9 at 1% readable and finished 54 searches a second instead of 235 at 16 users, so
it did not become the default by itself. V21 **passed** with all three thresholds (`qdrant_threshold_*`, lowest 0.968). 60,000 KB had the most searches a second, but
each threshold ran on a machine of its own, so the choice between them is not sharp. In the published benchmark it kept 89% to 113% of the searches a second
with 2 to 16 users. **With one user it kept 75%**, in runs from 79 to 122 a second; the criterion did not say which row counts.
V19 **failed on pgvector, Redis, Elasticsearch and LanceDB** at their defaults and passed on Weaviate and OpenSearch. `docs/benchmarks.md` has the
setting that repairs each. For pgvector the settings tried were `ef_search` 100 to 1000, 30, 50 or 100 chunks asked for, and a higher `max_scan_tuples`.

V22 to V25 were added on the same day, each before its first run. All three stores of V22 pass V19's cases (`pgvector_new`, `pgvector_50_scan`, `redis_new`,
`lancedb_new`); the published benchmark decided (`benchmarks/results/msmarco-1m-*`). **Redis passed**, with the same peak. **PostgreSQL failed with both settings**:
`candidates=100` found 0.949 at 1% readable, and `candidates=50` with the longer scan 0.937 at 100%. So its default stays, and `candidates` is an option.
**LanceDB passed**, but at 1% readable a post-filtered search took 1.4 seconds instead of 0.1, because `refine_factor` multiplies the 1,000 chunks it asks for.
V22 had not asked about that, so the setting was not used, and V25 was written for a fixed 500 chunks. **V25 passed** (`lancedb_500_ranked_again`): the
post-filtered search takes 1.7 times as long as before. The peak falls from 236 searches a second to 52; no criterion covered that, and the guide says so.
V23 **passed on Milvus, MongoDB and Chroma** at wardowl's defaults (`milvus`, `mongodb`, `chroma`). Chroma's first run reached its time limit after 26 of the 30 rows. A second one
(`--skip`) did the rest and repeated the 26th, with the same recall, and the file holds both. Its lowest case is 0.9735, and 0.9895 with a breadth of 400 (`chroma_ef400`).
V24: three of the four settings pass V19's cases (`elasticsearch_bbq_x10_1000`, `elasticsearch_int8_1000`, `elasticsearch_int8_x3_500`), and **none passes the
published benchmark**: at 10% readable they found 0.9410, 0.9307 and 0.9407. Full-precision `hnsw` had found 0.928 there in November, so quantization is not the
reason. By the rule for that case `bbq_hnsw`, rescoring 10 times k, with 1,000 candidates became the default. Its lead over the third setting is one chunk in 3,000.
V26 **missed its criterion in its first run** (0.885), because `benchmarks/stores.py` asked for 100 candidates whenever none were given, and so did not test the
default. With that repaired it **passed** (`elasticsearch_new` 0.968, `elasticsearch_upgraded` 0.965). Earlier runs are not affected: 100 was the default then.

The harness of V9 and V10 raised its own `StaleRevision` wrongly until 2026-12-31, so the late writes it refused are counted as `late writes failed` in
those five result files. They were refused all the same, and no verdict depends on the name.

V27 was run on 2027-01-01, with its criterion in the script from the start, and **passed** (`results/confluence/live_seed*.json`): 1,632 answers compared, 470 of them refusals, in 24 rounds of changes
with 60 pages moved, and no difference. A first attempt compared nothing: `permission/check` refuses a folder, and the script had asked about one. It now asks about an
unrestricted page inside each folder, whiteboard and database instead. Seeds 2 and 3 were added after 1 and 4 had passed, because those had only pages and folders. Before
each pair of runs, faults planted in a simulated site were found by at least one of its seeds. The site gives access to spaces through roles alone (`ROLES`), so the other
two modes, anonymous access, guests, Smart Links and the trash rest on V16.

V28 was written down on 2027-01-01, before any run, and **passed** (`results/jira/live_seeds.json`): 3,200 answers compared, 675 of them refusals, in 40 rounds of rules, and no difference.
All refusals are the second user's, since the rules always let the administrator in. Without the security levels 325 answers would have been wrong. The site has comments for
groups switched off, and Jira has no call that says whether another user may read a comment, so the 480 comments were compared with the role they were given.
The **first run that compared anything had 35 differences** in 240 answers (`results/jira/live_first_run.json`), each time access that the connector gave and Jira did not. Jira's own answers
were not settled: for eight minutes after a user had joined a group, `permissions/check` gave the old and the new answer in turn, with nothing else changed, and then the new one for the
30 minutes that were watched (`results/jira/steady.txt`). The criterion stayed as it was, and the script changed: it fills the groups once, waits ten minutes, and
before each comparison waits until Jira has given the same answer for 45 seconds, whatever the connector says. Who is in a group therefore no longer changes between rounds; the sync does not read that.
The same change let it set groups in a level and custom fields, which Jira had refused. Before the run that counts, on a simulated site that also answers late, ignored levels, groups of a role, people of a role,
assignees, reporters and custom fields were found with 8 of 8 seeds, and a wrong project lead with 7. On the model in
`tests/test_sync_jira.py`, 29,872 random sites and 1.8 million decisions, 1.4 million of them refusals, had no wrong answer in either direction, the model's answers fit Atlassian's API
description, and all 21 planted faults fail a test. Team-managed and archived projects, readers who are not signed in, customers of a service portal and comments for groups rest on that model.

V29 was written down on 2027-01-01, before any code of the command. **The first two runs failed on Elasticsearch**: 3 and then 6 of 540 answers had the same chunks in the same order as the
library's, and one score each that differed in the fifth decimal, where the script rounded. `results/mcp_command/elasticsearch_scores.txt` shows why: at full precision the command's 480 answers
equal the library's, bit for bit, and after three minutes Elasticsearch moved a quarter of its own scores by up to a millionth, for the library too, with one segment and nothing written. What sets
that off was not looked into. **The criterion was loosened then**: chunks, texts, order and `complete` must still be the same, and a score may differ by 0.00001. Those runs also had two mistakes of the script's own: it did not
wait for the end of an answer when it counted questions, and the OpenFGA part did not start. With both repaired it **passed** on all five stores, with seeds 1 and 2:
5,800 answers, 400 of them with OpenFGA, and no other chunk, text or order. The largest difference in a score was 0.0000008 on Elasticsearch and 0.0000001 on OpenSearch; there was none on the other three.
Three faults planted in the running server (the first caller's identity kept, groups left out, the tenant ignored) changed between 78 and 100 of 100 answers. All 38 faults planted
in the command's code fail a test. The guide's example was followed word for word with Qdrant 1.19.2 and Ollama. Identity providers are played by the script, whose keys are fetched over HTTPS; V30 covers real ones.

V30 was written down on 2027-01-02, before its first run, and the part with Ory Hydra on the same day, before its own. **wardowl 3.8.0 failed it**: nobody could sign in with the MCP SDK's client.
With Keycloak, because the command announced an empty list of scopes, from which the client makes a request that Keycloak refuses (`results/mcp_sign_in/first_run_as_3.8.0.txt`, without one-time values).
With Hydra, because the command added a `/` to the provider's address and the client compares it exactly; a unit test and the client's code showed this first, and the control with the old behaviour
fails in the same way. `mcp-remote` accepts that `/`. With both repaired it **passed** for both seeds: 24 of 24 people signed in through Keycloak, 600 answers, 50 more after someone left a group and 52 through Hydra,
without a difference or a forbidden chunk. All 44 faults planted in the command's code fail a test. Without `scopes`, a token holds the audience and the groups only if the provider puts them into every token of the application,
as Keycloak does for a scope added as default. Keycloak refused an application that registered itself. The withdrawn key was tried after a token with the new key had arrived; until then the command may accept it for as long as it keeps the
keys, which is 5 minutes at most. `mcp_claude_code.py` was added after that, without a criterion of its own: with the two commands from the guide, Claude Code 2.1.358 signed in through Keycloak and showed the server as connected
(`results/mcp_sign_in/claude-code.json`). No question was asked through it. Seed 3 was run with
wardowl 3.8.1 as installed from PyPI. The first try stopped before the signing key was withdrawn: the script signed in `person2`, whom this seed had disabled, and Keycloak refused. The script now uses someone who is
still enabled, and the repeated run passed: 300 answers, 25 after someone left a group and 26 through Hydra, without a difference or a forbidden chunk. Not covered: other providers, Microsoft Entra ID among them, other assistants' own screens, and sign-in with a second factor.

V31 was written down on 2027-01-02, before any code; its part with Keycloak, in numbers, before that script.
The model of the site agreed in all of 14,400 lookups, and all 80 faults planted in the code fail a test (97 after the review below). **The first run behind Keycloak failed for seed 1**: one of 300 answers was not the ten nearest. Two chunks of the test's data had
the same words and the same number, so they were equally near, and only one fitted into ten (`results/mcp_atlassian/first_data_chroma-1.json`). Each chunk then got a number of its own; the criterion stayed. The repeat **passed** for both seeds on
Chroma and on pgvector without a vector index: 1,660 answers, no difference, and no chunk the person may not read. Each of the three planted faults gave between 27 and 120 forbidden chunks in 96 answers. With pgvector's HNSW index, 9 of 750 answers in the
first data lacked a nearer chunk the person may read, as V19 had measured for such indexes, and held none they may not. Atlassian is played by the script here.

A review of the code then found that `email_verified` was also believed for an address from another claim than `email`, which it says nothing about, and nine smaller things. All were changed, so both parts ran again.
**Behind Keycloak that run failed its fifth criterion**: the planted fault "the address's verification is ignored" gave no forbidden chunk, because the stricter check undid it (`after_review_fault_undone_*.json`). All
other criteria held. The fault was planted one step earlier, where the claims are read, and the criterion stayed. The repeat with the same seeds **passed** on Chroma and pgvector (`after_review_*.json`): 830 answers, no
difference, no forbidden chunk, and 27 to 120 of them with each planted fault.

**On a live Atlassian site** (one organization, Confluence Cloud and Jira Cloud, two people) the first try ended at once, because the organization's key had not been pasted. The second (seed 31) compared
everything without a difference, but its part about access **reported two differences**, both from a wrong expectation in the script: the second person is in no group that gives access to Jira, so finding no Jira account for them is right
(`results/mcp_atlassian/live_seed31_old_expectation.json`). The script now expects that, and lends and takes back the access itself. The repeat of that part, and a complete run with seed 32 on the code after the review, **passed**
(`live_people.json`, `live_seed32.json`). In these runs every reader's account and groups were found by email address only. 768 answers for Confluence, of which 270 were refusals, 1,600 for Jira, of which 391 were
refusals, and 240 comments agreed with Atlassian's own permission checks; 175 of Jira's answers would have been wrong without the issues' security levels. 97 lookups found the right account or none. Access to a product that was taken away
or given back counted after at most 31 seconds, which is Atlassian's own delay. Not covered: a second organization, accounts managed by the company, and guests.

V32 was written down on 2027-01-02, before any code. **The first run broke its rules for 219 of 300 seeds**: 180 through a mistake in the model, which compared the title in a comment's chunk with the readers of the
issue alone, and 39 through changes the sync did not see. **The second run stored a text with readers it never had, for 1 of 400 seeds**: the text came from Confluence's list of pages, which can be older than the permissions read
after it. The sync now reads a text from the page's own address, between two readings of the permissions that must be equal, and looks at live docs in every pass, because their edits can share a version. A planted
fault for the check of the version went with that check. The third run, 400 seeds, and 6,000 more **passed**: 70,548 passes and 2.26 million decisions, of which 1.02 million may read.

Ending a pass, or answering with an error, at every single request and write in turn **then failed for 14 of 40 seeds**: after a 404 while comments were read, those comments stayed out of the store, in later passes too. Nobody could
read more than they should. An item is now stored only when its text and its permissions have the same comments. The repeat with the same seeds and 40 more **passed**: 116,220 passes, 12.1 million requests and writes, 4.3 million decisions.
All 54 faults planted in the code fail a test. In earlier counts one of them only ended the tests, because the changed file was no longer Python, and one was not noticed; the first was planted again properly, the second got a stronger test.
The guide's example was followed word for word on an empty machine with Qdrant 1.21.0, Ollama and six sites of the model played under Atlassian's addresses: four people found all 915 words they may read and no other. Two tries before that
seemed to miss words: the script searched the answer's JSON text, where a line break hides the word after it. With `confluence_levels = 1` the command named the pages stored for too few people on the three sites that have them, and the number it gave brought every word back.
**On a live site** one run with seed 1 passed on the code before the last correction. With that correction **both seeds passed** (`results/sync_command/seed1.json`, `seed2.json`): in each, 8 passes, 63 texts edited in 4 rounds, and 288 searches as
the two people without a difference, and no passage held the text of the closed page that another page includes. Between them lies a run with seed 2 that **did not finish**: Atlassian answered one request for a person's account with HTTP 400, and wardowl
ended that search with an error, as it should. The three rounds before it had no difference. The same seed was then run again from the start, with the code unchanged. Why Atlassian answered that way is not known; it did not do so again. After these runs the
command learned to name the items it stores for fewer people than may read them, which changes what it prints and not what it stores; the released code is otherwise the one that ran.
