# Chroma

```bash
pip install "wardowl[chroma]"
```

The permission filter becomes Chroma's `where` clause, so Chroma filters inside the search.

```{warning}
Use the in-process Chroma client below for deployments on Chroma 1.5.9. The self-hosted Chroma
HTTP server has unresolved upstream authorization and code-execution advisories. Direct requests
to that server are outside wardowl's enforcement boundary. If your deployment needs a remote
vector store, use another supported backend while the advisories remain unpatched.
[GHSA-36p7-vc44-83pf](https://github.com/advisories/GHSA-36p7-vc44-83pf),
[GHSA-f4j7-r4q5-qw2c](https://github.com/advisories/GHSA-f4j7-r4q5-qw2c),
[GHSA-2wm9-hf6c-p5cr](https://github.com/advisories/GHSA-2wm9-hf6c-p5cr),
[GHSA-xph7-9rjv-w5fr](https://github.com/advisories/GHSA-xph7-9rjv-w5fr).
```

## Set up

```python
import chromadb

from wardowl.backends.chroma import ChromaBackend

client = chromadb.PersistentClient(path="./chroma")
collection = client.get_or_create_collection("docs", configuration={"hnsw": {"space": "cosine"}})
backend = ChromaBackend(collection)  # uses the collection's embedding function
```

Pass `embed=` to embed queries and documents with your own model instead of the collection's
embedding function. Scores are `1 - distance`, so create the collection with cosine distance for
scores between -1 and 1. `add(documents, embeddings=None)` upserts by id and `delete(ids)` removes
chunks.

Chroma refuses a write of more records than its maximum batch size (about 5,400 for a local
client), so `add`, `delete` and `set_metadata` send at most `batch_size` records per call. It
defaults to the client's own maximum (`client.get_max_batch_size()`), or 1,000 when the collection
does not report one; pass `ChromaBackend(collection, batch_size=500)` to choose. Each write is
checked whole before its first batch is sent, but the batches are separate calls: one that fails
part way leaves the batches before it written, so repeat the call.

With a Chroma server (`chromadb.HttpClient`), give the retriever a
[`search_timeout`](../operations.md#when-the-vector-store-stops-answering): the client sets no timeout,
and a server that stopped answering held a search for more than 5 minutes when we measured it.

## How metadata is stored

wardowl does not use Chroma's array metadata, and the reason is a real leak. In chromadb 1.5.x
(local mode), deleting a collection leaves its array metadata behind, and because SQLite reuses
record ids, new records in *other* collections come back with those arrays and are matched by
`where` filters ([chroma-core/chroma#7594](https://github.com/chroma-core/chroma/issues/7594)).
For permission data, that means a chunk can appear to belong to groups it was never shared with.

So the backend stores metadata in a form that bug cannot affect:

| Your metadata | Stored in Chroma |
|---|---|
| `team: "eng"` (a string or integer) | `team: "eng"`, unchanged |
| `allowed_groups: ["hr", "eng"]` (a list) | One boolean field per value: `allowed_groups::s:hr: true`, `allowed_groups::s:eng: true` |
| The same list, if it has at most 64 values | One text field per position: `allowed_groups::0: "s:hr"`, `allowed_groups::1: "s:eng"` |
| Every list | Its length: `allowed_groups::n: 2` |
| Every chunk | `wardowl::layout: 2`, which says that the two rows above hold |
| Everything | An exact JSON copy under `wardowl_metadata` |

Search results are rebuilt from the JSON copy, never from the fields Chroma returns, so the
retriever's re-check always sees the true permissions. Records written by something other than
wardowl have no copy and are treated as having no permissions. So is a record whose
`wardowl_metadata` is not JSON text for an object, such as one another tool or a manual edit
wrote; before, such a record failed every search that returned it. A search with a filter applies
the filter to each hit's copy, so such a record is dropped there, never reaches the retriever and
is not counted; a search without one returns it with empty metadata, and the re-check denies it.

needtoknow 1.x kept the copy under `needtoknow_metadata`. Read as records without a copy, every
chunk of such a collection would be denied, and a pre-filtered search would find nothing, with no
error. So a search that returns a record holding `needtoknow_metadata` and no `wardowl_metadata`
raises `ValueError`, which the retriever raises as `SearchError` with it as the cause. Write such a
collection's chunks into a new one ([Upgrading](../upgrading.md#2-index-your-chunks-again)). The
check costs nothing extra: it reads the metadata the search returns. A record of that kind that no
search returns is not found.

Field names, in metadata and in filters, may not contain `::`, and `wardowl_metadata` is
reserved: a filter on such a name would test a list field or the JSON copy, and `filter_to_where`
refuses it with `ValueError`. Values that are not strings or integers are kept in the JSON copy
only, which matches the reference semantics: no filter matches them. A long value in a list makes a
long field name: CI stores values of 4,000 and 40,000 characters in an `allowed_groups` list and
finds each one's chunk with a filter, while a value that differs only in its last character matches
only its own chunk, before and after `set_metadata` changes it.

`set_metadata` is an update, which Chroma applies to stored records only, so a chunk deleted
meanwhile is not recreated, and its text and vector are never read and written back. Fields of the
stored metadata that the new metadata lacks are removed in the same update, so no old list field
survives. Reading the stored fields and updating them are two calls, though, so an `add` of the same
chunk between them can leave list fields the update does not know of. Every search therefore
checks each hit's JSON copy against the filter, and drops a hit that the filter matches only
through such a field.

Chroma's update [logs](https://docs.trychroma.com/docs/collections/update-data) an id it does not
find and ignores it, and its delete names no ids. So `set_metadata` reads the records back after
each update and returns the ids whose JSON copy is the one it wrote: a chunk deleted between the
first read and the update is not among them. `delete` returns the ids a read just before each
batch's delete finds; a chunk that another writer deletes between that read and the delete is
among them too ([Checking that a change reached the chunks](../operations.md#checking-that-a-change-reached-the-chunks)).

## One writer at a time

`ChromaBackend` takes no `revision`, unlike pgvector and MongoDB: chromadb's `add`, `upsert` and
`update` take no condition on the stored record, so there is no write that compares a revision and
writes in one step. Its `add` (a delete, then an add) and its `set_metadata` (a read, then an
update) are each two calls, and the write that lands last wins. When an indexer and a permission
sync write the same document, a late write from data read before a revocation undoes it, so run
the writes for each document one after another
([One writer at a time for each document](../operations.md#one-writer-at-a-time-for-each-document)).
`set_metadata` is not made a single call: that would mean reading each chunk's text and vector and
writing them back, which opens a race of its own with an `add` of new text in between.

## How the filter becomes `where`

`And` and `Or` become `$and` and `$or`. `In(field, values)` becomes an `$or` of these clauses:

- `$in` on the field itself, one per value type, since Chroma's `$in` lists hold a single type;
- `$in` on each position of the field's list, as far as the lists go: `allowed_groups::0`, `allowed_groups::1`, ...;
- `$gt` on the list's length, which also lets through the chunks with a longer list.

The last clause means that Chroma can return chunks the filter does not match. The backend applies the filter to
every hit itself, so they go no further. If too few hits are left, it asks for more, and if they are still too few it asks more
positions, and remembers how many it needed. The first searches of a process therefore take longer.

Chroma tests each clause for every chunk. That is why the number of clauses matters and the number of values hardly
does. Until 3.10, each value of a filter was a clause of its own.

A list field is still asked value by value, with one `$eq: true` for each, in three cases: the filter has few
values and the lists are long; many chunks have lists of more than 64 values; or the collection holds
chunks of an earlier version (see below). `filter_to_where` always gives this form, which finds the chunks
of every version.

A filter that can match nothing, such as `In(field, [])`, skips the query entirely; `filter_to_where` raises `NothingMatches`
for it rather than return `{}`, which Chroma reads as no filter at all.

## Collections filled by an earlier version

Nothing has to be changed for every search to find the same chunks as before. But searches with many values are as slow as
before, and get about 1.6 times slower as 3.11 writes chunks again. The backend says so once in the log
(`wardowl.backends.chroma`, as a warning). To make them fast, call this once, after every process that writes to
the collection runs 3.11 or later:

```python
changed = backend.upgrade()
```

It adds the fields for positions and lengths to each chunk that lacks them, and changes nothing else: text, vectors and permissions stay.
Searches and writes can go on meanwhile. If it was interrupted, call it again. It returns how many chunks it changed.

A search asks at most every five minutes whether a chunk of an earlier version is in the collection. So if a process that still runs
3.10 writes to an upgraded collection, searches can miss its chunks for up to five minutes, and are slow
afterwards, until you call `upgrade()` again. Processes on 3.10 can still search an upgraded collection. They find the same
chunks, but took 1.5 to 1.7 times as long.

## Very large filters

A subject in many groups gives a large filter. Chroma 1.5 turns a `where` into one SQLite statement,
and two of its limits matter:

- **Depth.** Chroma writes each `$and` and `$or` as a chain of binary ANDs or ORs, one per clause
  (`CompositeExpression::eval` in Chroma's
  [`rust/segment/src/sqlite_metadata.rs`](https://github.com/chroma-core/chroma/blob/1.5.9/rust/segment/src/sqlite_metadata.rs)),
  so a flat `$or` of n clauses is an expression n levels deep, and SQLite refuses one more than
  1,000 deep ([SQLite limits](https://sqlite.org/limits.html)). Up to 2.1.0, wardowl sent one flat
  `$or`, so every search by a subject in about 1,000 or more groups failed with
  `Expression tree is too large (maximum depth 1000)`. With 40,000 groups, the first search ended
  the Python process with a segmentation fault, without an exception or a message (chromadb 1.5.9,
  embedded client).
- **Parameters.** Chroma binds every value as an SQL parameter, and SQLite allows 32,766 in one
  statement by default.

wardowl now nests clauses 16 to a node. Chroma keeps a nested `$or` as a subtree of its own (in
parentheses), so the depth grows with the logarithm of the number of clauses: about 50 levels for
1,000 groups, 70 for 50,000. And wardowl sends a `where` only within bounds well below what Chroma
and SQLite refuse, or crashed on:

| Bound | Limit | Why |
|---|---|---|
| SQL parameters | 30,000, or 10,000 with a clause for each value | SQLite's default limit is 32,766 |
| Depth of the SQL expression | 250 | SQLite refuses more than 1,000 |
| Levels of `$and` and `$or` | 32 | Chroma parses `where` with serde_json, which refuses more than 128 levels of JSON, two per level |
| Characters of JSON | 500,000 | The `where` that crashed Chroma had 2.66 million |

The first bound is reached by a list of 30,000 documents, or by a subject in 30,000 groups divided by the number of
positions asked and one more: 3,300 groups where chunks list up to eight, and 10,000 where they list up to two. With a clause for each value it is
3,200 groups. Long names reach the last bound sooner. Beyond the bounds:

- `ChromaBackend.search` sends only the part of the filter that every match must meet and that
  fits, or no `where` at all: for `And(In("tenant", ["acme"]), In("allowed_groups", groups))`, the
  tenant. It asks Chroma for `fallback_candidates` chunks (1,000 by default, or `k` if more), and
  applies the whole filter to them itself, against the exact JSON copy of each chunk's metadata.
  It never returns a chunk the filter excludes, but it can return **fewer than `k` hits, or none,
  though more chunks match**: when the subject may read few of those candidates. The backend does
  not declare `exact_search`, so the retriever reports such a short result as `complete=False`.
- `filter_to_where` raises `FilterTooLarge`, a `ValueError`, rather than return a `where` that
  Chroma would refuse or crash on.

To keep such searches complete, give the authorizer only the groups that grant access to chunks,
put a condition every match must meet in the filter (a tenant), or raise `fallback_candidates`:
`ChromaBackend(collection, fallback_candidates=5000)`. The crash was seen with the embedded client;
a Chroma server on a single node runs the same Rust core and SQLite statement, so the bounds apply
whichever client you use.

## Exact or approximate

Chroma searches an HNSW index, and the backend has no switch for exact search, so treat a filtered
search as approximate, like an unfiltered one. In the [benchmarks](../benchmarks.md) (local Chroma
1.5.9, default settings), pre-filtered searches found 0.995 to 1.000 of the true top 10 for users
who may read 0.06% to 20% of the collection, and 0.986 with everything readable, which is the
index's own recall: high, but not exact. A result of `k` chunks can then miss a chunk the user may
read and still say `complete=True`; a shorter one says `complete=False`, since the index may have
stopped early ([Concepts](../concepts.md#what-a-result-tells-you)). In 2 of 3,600 small collections whose chunks were deleted and changed
again and again, Chroma's index did not return a stored chunk even without any filter. Many chunks with the same vector, such as a
repeated notice, make this likelier: of 450 new collections with 100 equal vectors each, 62 did not return all of them,
and none of 450 with 100 different vectors. Chroma's HNSW settings,
such as `ef_search` in the collection's `hnsw` configuration, trade latency for recall.

## Performance

On 200,000 chunks, each readable by one to eight of 5,000 groups, in the same process on 4 virtual CPUs (median search,
ten chunks asked for):

| The filter names | Readable chunks | 3.10 | 3.11 |
|---|---|---|---|
| 1 group | 182 | 0.42 s | 0.41 s |
| 8 groups | 1,360 | 1.6 s | 0.41 s |
| 30 groups | 5,245 | 5.6 s | 0.47 s |
| 300 groups | 47,101 | 54 s | 0.95 s |
| 1,000 groups | 116,881 | 190 s | 1.8 s |
| 3,000 groups | 183,241 | 526 s | 3.7 s |
| 30 documents | 30 | 5.0 s | 0.31 s |
| 300 documents | 300 | 47 s | 0.23 s |
| 3,000 documents | 3,000 | 524 s | 0.24 s |
| 25,000 documents | 25,000 | 0.23 s, among 1,000 candidates only | 0.52 s, among all |

Every case found at least 98% of the true ten nearest. Without a filter, a search took 0.04 s. The first search of a process took about 4 s,
because it learns how long the lists are. Writing took 1.2 times as long as with 3.10, and the
collection 1.2 times the space. `upgrade()` took two and a half minutes for these 200,000 chunks
([raw results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation/results/chroma_lists)).

- Searches with a filter that many chunks match take longest, because Chroma collects all of them first.
  When users may read most of the collection, `strategy="postfilter"` sends no `where` and is far faster. That holds
  for `MetadataACLAuthorizer`. An `AllOf` whose parts all give filters sends its whole filter as a
  scope even with `strategy="postfilter"` ([Concepts](../concepts.md#what-the-store-receives)).
- When users may read a small part of the collection, keep the default (`auto`, which pre-filters):
  it is the only strategy that finds their documents.
- Keep the lists short. Each position in use is one more clause for every search, so a few broad groups on a chunk
  are faster than dozens of narrow ones.

## Chroma's own tenants and access control

wardowl applies permissions itself, as a filter inside each query and a check of each result, so
it never relies on Chroma's tenants, databases or authorization providers. Do not rely on them to
separate your tenants either: as of October 2026, Chroma 1.5.9 (the latest release) has unfixed
advisories in which an authenticated user can reach any tenant's collections
([CVE-2026-45830](https://osv.dev/PYSEC-2026-3813), [CVE-2026-45831](https://osv.dev/PYSEC-2026-3815)),
and two that let a request run code on a Chroma server
([CVE-2026-45829](https://osv.dev/PYSEC-2026-311), [CVE-2026-45833](https://osv.dev/PYSEC-2026-3814)).
If you run a Chroma server, keep it on a private network, reachable only by your application.
