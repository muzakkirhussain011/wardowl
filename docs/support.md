# Supported configurations

What wardowl is tested with, in CI, on every change. This is library compatibility: it says the
code passes its tests against these versions, not that a deployment of yours has been verified.
Versions are as of January 2027 (3.11.0). The [CI workflow](https://github.com/muzakkirhussain011/wardowl/blob/main/.github/workflows/ci.yml)
and [`uv.lock`](https://github.com/muzakkirhussain011/wardowl/blob/main/uv.lock) are the current
record.

## Python

| Python | Tested |
|---|---|
| 3.11, 3.13, 3.14, 3.15 | The library without extras or external services: property tests, the reference backend, composition, caching |
| 3.12 | Every runtime extra, the examples and the benchmark harnesses |
| 3.13 | Documentation build with Sphinx 9.2 and Docutils 0.23.2 |

Python 3.10 reaches its end of life on 2026-10-31; 1.4.0 requires 3.11.

Python 3.15 is supported from 3.2.0. As of November 2026 the `chroma` extra cannot be installed on
it: chromadb requires onnxruntime, whose latest release (1.32.0) publishes wheels up to Python 3.14
and no source distribution.

## Operating systems

| System | Tested |
|---|---|
| Linux (Ubuntu) | Everything on this page |
| macOS, Windows | The library without external services, on Python 3.12 |

The stores and permission services run as servers on Linux only, so their suites run there.

## Vector stores

Each store runs as a real server (or embedded library) in CI, and its backend passes the
[conformance kit](extending.md#test-it-with-the-conformance-kit) against it, except Pinecone. Its
service tests run on `main` and by hand only when the repository's `PINECONE_API_KEY` secret is set,
and as of November 2026 it is not: CI tests that backend against a scripted stand-in for the API.

| Store | Server tested | Client tested | Client declared |
|---|---|---|---|
| PostgreSQL with pgvector | PostgreSQL 17, `pgvector/pgvector:pg17` | psycopg 3.3.6 | `psycopg>=3.2` |
| Chroma | in-process client 1.5.9 (no server) | chromadb 1.5.9 | `chromadb>=1.5` |
| Elasticsearch | 9.5.5 | elasticsearch 9.6.1 | `elasticsearch>=8.12` |
| OpenSearch | 3.9.0 | opensearch-py 3.2.0 | `opensearch-py>=2.4` |
| Qdrant | 1.19.2 | qdrant-client 1.20.0 | `qdrant-client>=1.19` |
| Milvus | 3.0.2 standalone | pymilvus 3.0.5 | `pymilvus>=2.6.2` |
| MongoDB Atlas Vector Search | Atlas Local 8.0.30 | pymongo 4.20.2 | `pymongo>=4.18.3` |
| Weaviate | 1.39.12 | weaviate-client 4.25.1 | `weaviate-client>=4.16` |
| Redis (Query Engine) | 8.10.2 | redis 8.2.0 | `redis>=5` |
| LanceDB | embedded 0.42.1 | lancedb 0.42.1 | `lancedb>=0.40` |
| FAISS | in process | faiss-cpu 1.16.1 | `faiss-cpu>=1.15` |
| Vespa | 8.763.13 | httpx 0.28.1 | `httpx>=0.27` |
| Apache Cassandra | 5.0.9 | cassandra-driver 3.30.1 | `cassandra-driver>=3.29` |
| Pinecone | none in CI without the secret; a scripted stand-in for API 2026-07 | httpx 0.28.1 | `httpx>=0.27` |

## Permission services

| Service | Version tested | How |
|---|---|---|
| Open Policy Agent | 1.21.2 | The example policy, compared with the reference answer and the conformance kit |
| OpenFGA | 1.22.0 | Compared with the reference answer |
| SpiceDB | 1.56.2, in-memory datastore | Compared with the reference answer and the conformance kit |
| Cerbos | 0.56.0 | The example policy, compared with the reference answer and the conformance kit |
| Cedar | cedarpy 4.12.2, in process | The metadata ACL model written in Cedar, compared with the reference answer and the conformance kit |
| Casbin | casbin 1.43.0, in process | The metadata ACL model written as Casbin policies, compared with the reference answer and the conformance kit |
| Ory Keto | 26.2.0, in-memory store | Direct and group relationships, groups from the token, and the conformance kit |

The HTTP authorizers use only the standard library to reach these services; the Cedar authorizer needs the `cedar` extra.

## Frameworks and tools

| Package | Version tested | Declared |
|---|---|---|
| langchain-core | 1.9.4 | `langchain-core>=1.3.3` |
| llama-index-core | 0.14.26 | `llama-index-core>=0.13` |
| haystack-ai | 3.6.0 | `haystack-ai>=2.24` |
| mcp (the MCP Python SDK) | 2.3.0 | `mcp>=2.3` |
| opentelemetry-api | 1.46.1 | `opentelemetry-api>=1.45.2` |

## Caching and deployment

- **One process**, with any number of threads or asyncio tasks: tested with concurrent subjects and
  tenants, every returned chunk checked ([security invariants](security.md)).
- **Several replicas sharing Redis** through `CachingAuthorizer(shared=RedisCache(...))`: tested
  against Redis 8.10.2, with signed values, and with three replicas revoking under load.
- Redis-compatible stores (Valkey, Dragonfly) and Redis Cluster are expected to work through the
  same client calls, and are not tested in CI.

## Not tested

- **Every client version.** CI tests the newest clients against real servers, and the declared
  minimums with the tests that need no server (pgvector's also against PostgreSQL). Versions in
  between are not tested. Pin within the tested versions for production, or run the
  [conformance kit](extending.md#test-it-with-the-conformance-kit) against your own.
- **Managed services**: Elastic Cloud, Amazon OpenSearch Service, Qdrant Cloud, Zilliz, MongoDB
  Atlas (the cloud service), Weaviate Cloud, Redis Cloud and the authorization vendors' hosted
  offerings use the same APIs as the servers above, but are not part of CI.
- **Production deployments.** No deployment has been independently verified; see the
  [security model](security.md) for the assumptions a deployment must meet.

## Versions, support and deprecation

wardowl follows [semantic versioning](https://semver.org). The public API is what the
[API reference](api.md) documents; names starting with an underscore are private.

- **Patch releases** (1.3.3) fix bugs and security problems. They change no documented behaviour,
  except to make it match the documentation.
- **Minor releases** (1.4.0) add features and may drop a Python version that has reached its end of
  life. They never remove a public name, and never weaken a default that keeps a protection on
  (invariant S8 in the [security model](security.md)).
- **Major releases** (2.0.0) are the only ones that remove or change a public API. Anything removed
  is deprecated first: it emits a `DeprecationWarning` naming its replacement for at least one minor
  release and at least six months, and the changelog lists it under Deprecated. The one exception is
  a security fix that cannot keep the old behaviour: it ships in the next major release without a
  deprecation period, and the changelog lists it under Security.
- **Security fixes** reach the latest minor release and, for six months after its successor came
  out, the one before it, as [SECURITY.md](https://github.com/muzakkirhussain011/wardowl/blob/main/SECURITY.md)
  describes. An end date that SECURITY.md has published is kept when a newer release comes out:
  2.0.x keeps getting security fixes until 2027-04-24, the date published when 2.1.0 came out, and
  2.1.x until 2027-05-14, the date published when 3.0.0 came out, and 3.0.x until 2027-05-14, the
  date published when 3.1.0 came out. The dates for 3.1.x (2027-05-21), 3.2.x (2027-06-16),
  3.3.x (2027-06-30), 3.4.x (2027-07-01), 3.5.x (2027-07-01) and 3.6.x (2027-07-01) also stand.
  Each advisory names the fixed version of every line that gets the fix.
- **Python versions** are supported until their upstream end of life; the first minor release after
  that date drops them.
- **Stores, permission services and frameworks** are supported at the versions in the tables above,
  which CI tests. Other versions with the same API usually work, but are not tested.
