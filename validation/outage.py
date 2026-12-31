"""How long does a search take to fail when its store is gone? (validation/README.md, V11, V12 and V14)

A TCP proxy stands between the client and a real, healthy server, and fails the way the server would:

- "dead": new connections are refused and open ones are reset, as when the process was killed;
- "silent": connections are accepted and bytes acknowledged, and nothing ever answers, as when it hangs.

Each store is measured with its client as that client's own defaults make it, and with the limits its page in
the documentation recommends (5 seconds). One retriever and one client live through the whole outage: a search
before it, two during it, one that its caller bounds with `asyncio.timeout(2)`, and then as many as it takes
until the store's answers are back.

With `--search-timeout` it measures wardowl's own bound instead, on clients left at their defaults, and adds a
crowd: 100 searches from 50 threads, then 100 from one event loop, during the outage.

With `--async-client` as well, every search goes through the store's own asynchronous client, on one event loop:
two one after another, one that its caller bounds with 1 second, and 100 at once.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from wardowl import Document, MetadataACLAuthorizer, PermissionedRetriever, Query, Subject

DOCS, DIM, LIMIT, CALLER = 300, 32, 5, 2
BOUND = 3 * LIMIT  # a client may retry a search that met its limit
USER = Subject("ana", ["even"])
now = time.monotonic


class Proxy:
    def __init__(self, port: int, target: int) -> None:
        self.port, self.target, self.open = port, target, set()
        self.loop, self.server = asyncio.new_event_loop(), None
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.answers = asyncio.Event()
        self.set("up")

    def set(self, state: str) -> None:
        asyncio.run_coroutine_threadsafe(self._set(state), self.loop).result(10)

    async def _set(self, state: str) -> None:
        if state == "silent":
            self.answers.clear()
        else:
            self.answers.set()
        if state == "dead":
            self.server.close()
            self.server = None
            for transport in list(self.open):
                transport.abort()
        elif self.server is None:
            self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)

    async def _serve(self, reader, writer) -> None:
        self.open.add(writer.transport)
        other = None
        try:
            await self.answers.wait()
            from_store, other = await asyncio.open_connection("127.0.0.1", self.target)
            self.open.add(other.transport)
            await asyncio.wait(
                [asyncio.create_task(self._pump(reader, other)), asyncio.create_task(self._pump(from_store, writer))],
                return_when=asyncio.FIRST_COMPLETED,
            )
        except OSError:
            pass
        finally:
            for w in (writer, other):
                if w is not None:
                    self.open.discard(w.transport)
                    w.close()

    async def _pump(self, reader, writer) -> None:
        try:
            while data := await reader.read(65536):
                await self.answers.wait()
                writer.write(data)
                await writer.drain()
        except OSError:
            pass


# ---- the stores: `load(port)` fills the server, `connect(port, limited)` returns a backend and its close ----


def documents() -> tuple[list[Document], list[list[float]]]:
    vectors = np.random.default_rng(7).normal(size=(DOCS, DIM))
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    groups = ("even", "odd")
    return [Document(f"d{i}", f"text {i}", {"allowed_groups": [groups[i % 2]]}) for i in range(DOCS)], vectors.tolist()


class PgVector:
    def pool(self, port: int, limited: bool):
        from psycopg_pool import ConnectionPool

        url = f"postgresql://bench:bench@127.0.0.1:{port}/bench"
        if not limited:
            return ConnectionPool(url, open=True)
        limits = "?connect_timeout=5&tcp_user_timeout=5000&keepalives_idle=10&keepalives_interval=5&keepalives_count=3"
        return ConnectionPool(url + limits, open=True, timeout=LIMIT, check=ConnectionPool.check_connection)

    def load(self, port: int) -> None:
        from wardowl.backends.pgvector import PgVectorBackend, create_schema

        with self.pool(port, False) as pool:
            create_schema(pool, DIM)
            PgVectorBackend(pool).add(*documents())

    def connect(self, port: int, limited: bool, **more):
        from wardowl.backends.pgvector import PgVectorBackend

        pool = self.pool(port, limited)
        return PgVectorBackend(pool, statement_timeout=2.0 if limited else None, **more), pool.close

    async def aclient(self, port: int) -> dict:
        from psycopg_pool import AsyncConnectionPool

        pool = AsyncConnectionPool(f"postgresql://bench:bench@127.0.0.1:{port}/bench", open=False)
        await pool.open(wait=True)
        return {"async_pool": pool}


class Redis:
    def client(self, port: int, limited: bool):
        import redis

        limits = {"socket_connect_timeout": 2, "socket_timeout": LIMIT} if limited else {}
        return redis.Redis.from_url(f"redis://127.0.0.1:{port}", protocol=3, **limits)

    def load(self, port: int) -> None:
        from wardowl.backends.redis import RedisBackend, create_index

        client = self.client(port, False)
        create_index(client, "outage", DIM)
        RedisBackend(client, "outage").add(*documents())

    def connect(self, port: int, limited: bool, **more):
        from wardowl.backends.redis import RedisBackend

        client = self.client(port, limited)
        return RedisBackend(client, "outage", **more), client.close

    async def aclient(self, port: int) -> dict:
        from redis.asyncio import Redis

        return {"async_client": Redis.from_url(f"redis://127.0.0.1:{port}", protocol=3)}


class Qdrant:
    def client(self, port: int, limited: bool):
        from qdrant_client import QdrantClient

        return QdrantClient(url=f"http://127.0.0.1:{port}", **({"timeout": LIMIT} if limited else {}))

    def load(self, port: int) -> None:
        from wardowl.backends.qdrant import QdrantBackend, create_collection

        client = self.client(port, False)
        create_collection(client, "outage", DIM)
        QdrantBackend(client, "outage").add(*documents())

    def connect(self, port: int, limited: bool, **more):
        from wardowl.backends.qdrant import QdrantBackend

        client = self.client(port, limited)
        return QdrantBackend(client, "outage", **more), client.close

    async def aclient(self, port: int) -> dict:
        from qdrant_client import AsyncQdrantClient

        return {"async_client": AsyncQdrantClient(url=f"http://127.0.0.1:{port}")}


class Elasticsearch:
    def client(self, port: int, limited: bool):
        from elasticsearch import Elasticsearch

        return Elasticsearch(f"http://127.0.0.1:{port}", **({"request_timeout": LIMIT} if limited else {}))

    def backend(self, client, **more):
        from wardowl.backends.elasticsearch import ElasticsearchBackend

        return ElasticsearchBackend(client, "outage", **more)

    async def aclient(self, port: int) -> dict:
        from elasticsearch import AsyncElasticsearch

        return {"async_client": AsyncElasticsearch(f"http://127.0.0.1:{port}")}

    def load(self, port: int) -> None:
        from wardowl.backends.elasticsearch import create_index

        client = self.client(port, False)
        create_index(client, "outage", DIM)
        self.backend(client).add(*documents())

    def connect(self, port: int, limited: bool, **more):
        client = self.client(port, limited)
        return self.backend(client, **more), client.close


class OpenSearch(Elasticsearch):
    def client(self, port: int, limited: bool):
        from opensearchpy import OpenSearch

        return OpenSearch(hosts=[f"http://127.0.0.1:{port}"], **({"timeout": LIMIT} if limited else {}))

    def backend(self, client, **more):
        from wardowl.backends.opensearch import OpenSearchBackend

        return OpenSearchBackend(client, "outage", **more)

    async def aclient(self, port: int) -> dict:
        from opensearchpy import AsyncOpenSearch

        return {"async_client": AsyncOpenSearch(hosts=[f"http://127.0.0.1:{port}"])}

    def load(self, port: int) -> None:
        from wardowl.backends.opensearch import create_index

        client = self.client(port, False)
        create_index(client, "outage", DIM)
        self.backend(client).add(*documents())


class Weaviate:
    """Two ports: searches go over gRPC, the rest over HTTP. The proxy's second port is its first plus 1."""

    def client(self, port: int, limited: bool):
        import weaviate
        from weaviate.classes.init import AdditionalConfig, Timeout

        limits = {"additional_config": AdditionalConfig(timeout=Timeout(query=LIMIT))} if limited else {}
        return weaviate.connect_to_local(host="127.0.0.1", port=port, grpc_port=port + 1, **limits)

    def load(self, port: int) -> None:
        from wardowl.backends.weaviate import WeaviateBackend, create_collection

        with self.client(port, False) as client:
            create_collection(client, "Outage")
            WeaviateBackend(client, "Outage").add(*documents())

    def connect(self, port: int, limited: bool, **more):
        from wardowl.backends.weaviate import WeaviateBackend

        client = self.client(port, limited)
        return WeaviateBackend(client, "Outage", **more), client.close

    async def aclient(self, port: int) -> dict:
        import weaviate

        client = weaviate.use_async_with_local(host="127.0.0.1", port=port, grpc_port=port + 1)
        await client.connect()
        return {"async_client": client}


class Chroma:
    """Its HTTP client has no timeout and no setting for one: both cases use the same client."""

    def collection(self, port: int):
        import chromadb

        client = chromadb.HttpClient(host="127.0.0.1", port=port)
        return client.get_or_create_collection("outage", configuration={"hnsw": {"space": "cosine"}})

    def load(self, port: int) -> None:
        from wardowl.backends.chroma import ChromaBackend

        ChromaBackend(self.collection(port)).add(*documents())

    def connect(self, port: int, limited: bool):
        from wardowl.backends.chroma import ChromaBackend

        return ChromaBackend(self.collection(port)), lambda: None


class Milvus:
    """Only `MilvusClient.search(timeout=...)` bounds a search, and the backend does not pass one: the client's own
    `timeout` is all an application can set today."""

    def client(self, port: int, limited: bool):
        from pymilvus import MilvusClient

        return MilvusClient(uri=f"http://127.0.0.1:{port}", **({"timeout": LIMIT} if limited else {}))

    def load(self, port: int) -> None:
        from wardowl.backends.milvus import MilvusBackend, create_collection

        client = self.client(port, False)
        create_collection(client, "outage", DIM)
        MilvusBackend(client, "outage").add(*documents())

    def connect(self, port: int, limited: bool, **more):
        from wardowl.backends.milvus import MilvusBackend

        client = self.client(port, limited)
        return MilvusBackend(client, "outage", **more), client.close

    async def aclient(self, port: int) -> dict:
        from pymilvus import AsyncMilvusClient

        return {"async_client": AsyncMilvusClient(uri=f"http://127.0.0.1:{port}")}


class MongoDB:
    def collection(self, port: int, limited: bool):
        from pymongo import MongoClient

        client = MongoClient(
            f"mongodb://127.0.0.1:{port}/?directConnection=true", **({"timeoutMS": LIMIT * 1000} if limited else {})
        )
        return client["outage"]["chunks"]

    def load(self, port: int) -> None:
        from wardowl.backends.mongodb import MongoDBBackend, create_search_index

        collection = self.collection(port, False)
        create_search_index(collection, DIM)
        MongoDBBackend(collection).add(*documents())

    def connect(self, port: int, limited: bool, **more):
        from wardowl.backends.mongodb import MongoDBBackend

        collection = self.collection(port, limited)
        return MongoDBBackend(collection, **more), collection.database.client.close

    async def aclient(self, port: int) -> dict:
        from pymongo import AsyncMongoClient

        client = AsyncMongoClient(f"mongodb://127.0.0.1:{port}/?directConnection=true")
        return {"async_collection": client["outage"]["chunks"]}


class Cassandra:
    def session(self, port: int, limited: bool):
        from cassandra.cluster import EXEC_PROFILE_DEFAULT, Cluster, ExecutionProfile

        limits = {"execution_profiles": {EXEC_PROFILE_DEFAULT: ExecutionProfile(request_timeout=LIMIT)}}
        return Cluster(["127.0.0.1"], port=port, **(limits if limited else {})).connect()

    def load(self, port: int) -> None:
        from wardowl.backends.cassandra import CassandraBackend, create_table

        session = self.session(port, False)
        replication = "{'class': 'SimpleStrategy', 'replication_factor': 1}"
        session.execute(f"CREATE KEYSPACE IF NOT EXISTS outage WITH replication = {replication}")
        create_table(session, "outage", "chunks", DIM)
        CassandraBackend(session, "outage", "chunks", None).add(*documents())

    def connect(self, port: int, limited: bool):
        from wardowl.backends.cassandra import CassandraBackend

        session = self.session(port, limited)
        return CassandraBackend(session, "outage", "chunks", None), session.cluster.shutdown


STORES = {
    c.__name__.lower(): c()
    for c in (PgVector, Redis, Qdrant, Elasticsearch, OpenSearch, Weaviate, Chroma, Milvus, MongoDB, Cassandra)
}


# ---- one outage ----


def timed(call: Callable[[], list[str]], cap: float) -> dict:
    """What `call` did, in a thread of its own, waiting at most `cap` seconds for it."""
    found: dict = {}

    def run() -> None:
        began = now()
        try:
            found["ids"] = call()
        except BaseException as e:
            found["error"] = type(e).__name__
            found["cause"] = f"{type(e.__cause__).__name__}: {str(e.__cause__)[:200]}" if e.__cause__ else None
        found["seconds"] = round(now() - began, 2)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(cap)
    return dict(found) if not thread.is_alive() else {"still waiting after": cap}


def crowd(search: Callable[[], list[str]], asearch: Callable, cap: float) -> dict:
    """What 100 searches at once do to their callers, to the process's threads and to its event loop."""
    with ThreadPoolExecutor(50) as pool:
        done = list(pool.map(lambda _: timed(search, cap), range(100)))
    most = sum(t.name == "wardowl-search" for t in threading.enumerate())

    async def together() -> tuple[list, float]:
        answers = await asyncio.gather(*(asearch() for _ in range(100)), return_exceptions=True)
        began = now()  # is there still a thread for the rest of the application?
        await asyncio.wait_for(asyncio.to_thread(int), 30)
        return answers, now() - began

    known, began = set(threading.enumerate()), now()
    answers, other = asyncio.new_event_loop().run_until_complete(together())
    more = sum(t.name == "wardowl-search" and t not in known for t in threading.enumerate())
    return {
        "slowest from 50 threads": max(d.get("seconds", 1e9) for d in done),
        "all 100 from one event loop": round(now() - began, 2),
        "searches still running in threads": most,
        "and of the event loop's 100": more,
        "other work waited for a thread": round(other, 3),
        "returned something": sum("ids" in d for d in done) + sum(isinstance(a, list) for a in answers),
    }


def outage(
    store, port: int, proxies: list[Proxy], limited: bool, state: str, cap: float, search_timeout: float | None
) -> dict:
    query = Query("x", vector=documents()[1][0])
    backend, close = store.connect(port, limited)
    options = {"search_timeout": search_timeout} if search_timeout else {}
    retriever = PermissionedRetriever(backend, MetadataACLAuthorizer(), **options)
    # The crowd on the event loop gets one of its own: by then the first refuses searches after 32 late ones.
    another = PermissionedRetriever(backend, MetadataACLAuthorizer(), **options)

    def search() -> list[str]:
        return [h.id for h in retriever.retrieve(query, USER, k=10).hits]

    async def asearch(retriever=retriever) -> list[str]:
        return [h.id for h in (await retriever.aretrieve(query, USER, k=10)).hits]

    async def bounded() -> list[str]:
        async with asyncio.timeout(CALLER):
            return await asearch()

    # Not asyncio.run: it waits for the abandoned worker thread before it returns.
    loop = asyncio.new_event_loop()
    before = search()
    for proxy in proxies:
        proxy.set(state)
    r: dict = {"first search": timed(search, cap)}
    if "seconds" in r["first search"]:
        r["second search"] = timed(search, cap)
    r["bounded by the caller"] = timed(lambda: loop.run_until_complete(bounded()), 60)
    if search_timeout:
        r["crowd"] = crowd(search, lambda: asearch(another), cap)
    for proxy in proxies:
        proxy.set("up")
    back, tries = now(), 0
    while True:
        after, tries = timed(search, 60), tries + 1
        if after.get("ids") == before or now() - back > 120:
            break
        time.sleep(0.1)
    r["searches until it answered again"] = tries
    r["seconds until it answered again"] = round(now() - back, 2) if after.get("ids") == before else None
    searches = [r[s] for s in ("first search", "second search") if s in r]
    during = [*searches, r["bounded by the caller"]]
    r["checks"] = {
        "nothing returned": len(before) == 10 and not any("ids" in d for d in during),
        "only SearchError": all(d.get("error") in ("SearchError", None) for d in searches),
        "caller's bound held": r["bounded by the caller"].get("seconds", 99) < CALLER + 1,
        "recovers": r["seconds until it answered again"] is not None and r["seconds until it answered again"] < 60,
    }
    if limited:
        r["checks"][f"ends within {BOUND} s"] = all(d.get("seconds", 1e9) <= BOUND for d in searches)
    if search_timeout:
        late = search_timeout + 1
        r["checks"][f"ends within {late:g} s"] = all(d.get("seconds", 1e9) <= late for d in searches)
        c = r["crowd"]
        r["checks"]["the crowd's searches do too"] = (
            c["slowest from 50 threads"] <= late and c["all 100 from one event loop"] <= late
        )
        r["checks"]["nothing returned to the crowd"] = c["returned something"] == 0
        # The 50 callers may all start before the first is late; after that 32 are the most, and one trial.
        r["checks"]["late searches do not pile up"] = c["searches still running in threads"] <= 50 + 33
        r["checks"]["nor those of an event loop"] = c["and of the event loop's 100"] <= 64
        r["checks"]["other work still finds a thread"] = c["other work waited for a thread"] < 1
    threading.Thread(target=close, daemon=True).start()  # some clients wait for their own open calls
    return r


async def atimed(call: Callable, cap: float) -> dict:
    """`timed`, for a coroutine function."""
    began, task = now(), asyncio.create_task(call())
    await asyncio.wait({task}, timeout=cap)
    if not task.done():
        task.cancel()
        return {"still waiting after": cap}
    found: dict = {"seconds": round(now() - began, 2)}
    if (e := task.exception()) is None:
        return {"ids": task.result(), **found}
    cause = f"{type(e.__cause__).__name__}: {str(e.__cause__)[:200]}" if e.__cause__ else None
    return {"error": type(e).__name__, "cause": cause, **found}


async def aoutage(store, port: int, proxies: list[Proxy], state: str, cap: float, search_timeout: float) -> dict:
    """One outage as the store's own asynchronous client meets it, all on this event loop."""
    query, caller, late = Query("x", vector=documents()[1][0]), 1, search_timeout + 1
    backend, close = store.connect(port, False, **await store.aclient(port))
    one, another = (
        PermissionedRetriever(backend, MetadataACLAuthorizer(), search_timeout=search_timeout) for _ in range(2)
    )

    async def search(retriever=one) -> list[str]:
        return [h.id for h in (await retriever.aretrieve(query, USER, k=10)).hits]

    async def bounded() -> list[str]:
        async with asyncio.timeout(caller):
            return await search()

    stalls = [0.0]

    async def ticks() -> None:  # how long does anything hold the event loop?
        while True:
            began = now()
            await asyncio.sleep(0.02)
            stalls.append(now() - began - 0.02)

    before = await search()
    ticking = asyncio.create_task(ticks())
    for proxy in proxies:
        proxy.set(state)
    r: dict = {"first search": await atimed(search, cap)}
    r["second search"] = await atimed(search, cap)
    r["bounded by the caller"] = await atimed(bounded, cap)
    crowd = await asyncio.gather(*(atimed(lambda: search(another), cap) for _ in range(100)))
    r["slowest of 100 at once"] = max(d.get("seconds", 1e9) for d in crowd)
    r["longest stall of the event loop"] = round(max(stalls), 3)
    ticking.cancel()
    for proxy in proxies:
        proxy.set("up")
    back, recovered = now(), []
    for retriever in (one, another):
        while (after := await atimed(lambda r=retriever: search(r), 60)).get("ids") != before and now() - back < 120:
            await asyncio.sleep(0.1)
        recovered.append(round(now() - back, 2) if after.get("ids") == before else None)
    r["seconds until each retriever answered again"] = recovered

    def left() -> int:
        return sum("Calls.arun" in t.get_coro().__qualname__ for t in asyncio.all_tasks())

    while left() and now() - back < 60:
        await asyncio.sleep(0.5)
    r["searches still running after 60 s"] = left()
    alone = [r["first search"], r["second search"]]
    during = [*alone, r["bounded by the caller"], *crowd]
    r["checks"] = {
        "nothing returned": len(before) == 10 and not any("ids" in d for d in during),
        "only SearchError": all(d.get("error") in ("SearchError", None) for d in [*alone, *crowd]),
        "caller's bound held": r["bounded by the caller"].get("seconds", 99) < caller + 1,
        f"ends within {late:g} s": all(d.get("seconds", 1e9) <= late for d in alone),
        "100 at once do too": r["slowest of 100 at once"] <= late,
        "the event loop goes on": r["longest stall of the event loop"] < 1,
        "both recover": all(s is not None and s < 60 for s in recovered),
        "nothing is left running": r["searches still running after 60 s"] == 0,
    }
    threading.Thread(target=close, daemon=True).start()
    return r


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("store", choices=sorted(STORES))
    p.add_argument("--port", type=int, required=True, help="the store's own port")
    p.add_argument("--grpc-port", type=int, help="Weaviate's second port")
    p.add_argument("--proxy-port", type=int, required=True)
    p.add_argument("--cap", type=float, default=300)
    p.add_argument("--search-timeout", type=float, help="measure wardowl's bound (V12) instead of the client's (V11)")
    p.add_argument("--async-client", action="store_true", help="search through the store's async client (V14)")
    p.add_argument("--loaded", action="store_true", help="the store still holds the documents of an earlier run")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    store, result = STORES[a.store], {}
    if a.async_client and not (a.search_timeout and hasattr(store, "aclient")):
        p.error("--async-client needs --search-timeout, and a store with an async client")
    ports = [a.port] + ([a.grpc_port] if a.grpc_port else [])
    proxies = [Proxy(a.proxy_port + i, port) for i, port in enumerate(ports)]
    if not a.loaded:
        store.load(a.proxy_port)
    for limited in (False,) if a.search_timeout else (False, True):
        for state in ("dead", "silent"):
            limits = "documented limits" if limited else "client defaults"
            name = f"{state}, {f'search_timeout={a.search_timeout:g}' if a.search_timeout else limits}"
            try:
                if a.async_client:
                    # Not asyncio.run: it waits for whatever the client left behind.
                    result[name] = asyncio.new_event_loop().run_until_complete(
                        aoutage(store, a.proxy_port, proxies, state, a.cap, a.search_timeout)
                    )
                else:
                    result[name] = outage(store, a.proxy_port, proxies, limited, state, a.cap, a.search_timeout)
                result[name]["pass"] = all(result[name]["checks"].values())
            except Exception as e:
                result[name] = {"pass": False, "crashed": f"{type(e).__name__}: {e}"}
            for proxy in proxies:
                proxy.set("up")
            print(json.dumps({f"{a.store}: {name}": result[name]}, indent=1), flush=True)
            with open(a.out, "w") as f:
                json.dump(result, f, indent=1)
    os._exit(any(not r["pass"] for r in result.values()))  # threads that still wait would hold the exit


if __name__ == "__main__":
    main()
