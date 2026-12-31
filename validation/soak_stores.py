"""The load test of `soak.py` (V1 to V4) on stores other than pgvector (validation/README.md, V9 and V10).

`--server` is the command that starts the store; this script starts it, kills it (SIGKILL) again and again under
load, and starts it on the same data. These stores' backends have no revisions, so the writers here do what the
documentation asks of an application: they write a document's changes in order and never send an older one.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import time
from collections import Counter

import numpy as np

os.environ.setdefault("WARDOWL_TEST_DATABASE_URL", "not used here")
import soak
from soak import CHUNKS, DIM, World, now, readers, writer

from wardowl import MetadataACLAuthorizer, Query
from wardowl.backends import StaleRevision


class Server:
    def __init__(self, store: str, command: str) -> None:
        self.store, self.command, self.process = store, shlex.split(command), None
        self.log = open(f"{store}-server.log", "ab")

    def start(self) -> None:
        self.process = subprocess.Popen(self.command, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)

    def kill(self) -> None:
        # The whole group: Elasticsearch's launcher runs the server as a process of its own.
        os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait()


class InOrder:
    """The backend for `soak.writer`: refuses what the application knows to be older, and sends no revision."""

    def __init__(self, backend) -> None:
        self.backend, self.last = backend, {}

    def _check(self, doc: str, revision: int) -> None:
        if revision < self.last.get(doc, 0):
            raise StaleRevision([doc], revision)
        self.last[doc] = revision

    def add(self, docs, vectors, revision) -> None:
        self._check(docs[0].metadata["doc"], revision)
        self.backend.add(docs, vectors)

    def set_metadata(self, metadata, revision) -> None:
        self._check(next(iter(metadata.values()))["doc"], revision)
        self.backend.set_metadata(metadata)

    def delete(self, ids) -> None:
        self.backend.delete(ids)


def qdrant(port: int):
    from qdrant_client import QdrantClient

    from wardowl.backends.qdrant import QdrantBackend, create_collection

    client = QdrantClient(url=f"http://127.0.0.1:{port}", timeout=5, check_compatibility=False)

    def stored() -> dict:
        found, offset = {}, None
        while True:
            points, offset = client.scroll("soak", limit=2000, offset=offset, with_payload=True)
            for p in points:
                found[p.payload["wardowl_id"]] = frozenset(p.payload["metadata"]["allowed_groups"])
            if offset is None:
                return found

    return (
        QdrantBackend(client, "soak"),
        lambda: create_collection(client, "soak", DIM),
        stored,
        lambda: client.get_collections(),
        None,
    )


def redis(port: int):
    import redis as r

    from wardowl.backends.redis import RedisBackend, create_index

    client = r.Redis(port=port, protocol=3, socket_connect_timeout=2, socket_timeout=5)

    def stored() -> dict:
        found = {}
        for key in client.scan_iter(match="soak:*", count=2000):
            i, metadata = client.hmget(key, "wardowl_id", "metadata")
            found[i.decode()] = frozenset(json.loads(metadata)["allowed_groups"])
        return found

    def ready() -> None:
        client.ping()
        info = client.execute_command("FT.INFO", "soak")
        fields = info if isinstance(info, dict) else dict(zip(info[::2], info[1::2], strict=False))
        if int(fields.get(b"indexing", fields.get("indexing", 0))):
            raise RuntimeError("still indexing")

    return (
        RedisBackend(client, "soak", prefix="soak:"),
        lambda: create_index(client, "soak", DIM, prefix="soak:"),
        stored,
        ready,
        lambda: client.execute_command("CLIENT", "KILL", "TYPE", "normal", "SKIPME", "yes"),
    )


def engine(client, backend, create, scan):
    """What Elasticsearch and OpenSearch share."""

    def stored() -> dict:
        client.indices.refresh(index="soak")
        found = scan(client, index="soak", size=2000, _source=["metadata"])
        return {h["_id"]: frozenset(h["_source"]["metadata"]["allowed_groups"]) for h in found}

    def ready() -> None:
        status = client.cluster.health(index="soak")["status"]
        if status == "red":
            raise RuntimeError("the index is not available yet")

    return backend, create, stored, ready, None


def elasticsearch(port: int):
    from elasticsearch import Elasticsearch
    from elasticsearch.helpers import scan

    from wardowl.backends.elasticsearch import ElasticsearchBackend, create_index

    client = Elasticsearch(f"http://127.0.0.1:{port}", request_timeout=10)
    return engine(client, ElasticsearchBackend(client, "soak"), lambda: create_index(client, "soak", DIM), scan)


def opensearch(port: int):
    from opensearchpy import OpenSearch
    from opensearchpy.helpers import scan

    from wardowl.backends.opensearch import OpenSearchBackend, create_index

    client = OpenSearch(f"http://127.0.0.1:{port}", timeout=10)
    return engine(client, OpenSearchBackend(client, "soak"), lambda: create_index(client, "soak", DIM), scan)


def weaviate(port: int):
    import weaviate as w
    from weaviate.classes.init import AdditionalConfig, Timeout

    from wardowl.backends.weaviate import WeaviateBackend, create_collection

    config = AdditionalConfig(timeout=Timeout(init=10, query=10, insert=10))
    client = until(lambda: w.connect_to_local(port=port, grpc_port=50051, additional_config=config))

    def stored() -> dict:
        found = client.collections.get("Soak").iterator(return_properties=["wardowl_id", "metadata_json"])
        return {
            o.properties["wardowl_id"]: frozenset(json.loads(o.properties["metadata_json"])["allowed_groups"])
            for o in found
        }

    def ready() -> None:
        if not client.is_ready():
            raise RuntimeError("not ready yet")

    return WeaviateBackend(client, "Soak"), lambda: create_collection(client, "Soak"), stored, ready, None


STORES = {f.__name__: f for f in (qdrant, redis, elasticsearch, opensearch, weaviate)}


def until(call, seconds: float = 120):
    end = now() + seconds
    while True:
        try:
            return call()
        except Exception:
            if now() > end:
                raise
            time.sleep(0.2)


class Connections:
    """Stands in for the pool that `soak.phase_c` watches: this process's open files, sockets included."""

    def get_stats(self) -> dict:
        return {"pool_size": len(os.listdir("/proc/self/fd"))}


def phase_a(world, backend, stored, ready, cut, server, seconds, every) -> dict:
    seen, retriever = Counter(), soak.retriever_for(backend, MetadataACLAuthorizer())

    def chaos(stop) -> None:
        while not stop.wait(every):
            if cut is not None:
                try:
                    cut()
                    seen["all connections cut"] += 1
                except Exception as e:
                    seen[f"chaos {type(e).__name__}"] += 1
                if stop.wait(every / 2):
                    return
            server.kill()
            time.sleep(1)
            server.start()
            seen["server killed"] += 1

    ordered = InOrder(backend)
    r = readers(world, retriever, 8, seconds, [(writer, world, ordered, p, 3, seen) for p in range(3)] + [(chaos,)])
    until(ready)
    r["events"], found = dict(seen), stored()
    last = {f"d{d}#{c}": h[-1][0] for d, h in enumerate(world.history) if h[-1][0] is not None for c in range(CHUNKS)}
    r["stored_differs_from_last_written"] = sum(found.get(i) != last.get(i) for i in found.keys() | last.keys())
    r["pass"] = (
        r["leaks"] == 0
        and set(r["errors"]) <= {"SearchError"}
        and not r["stored_differs_from_last_written"]
        and not seen["own write refused"]
        and seen["server killed"] > 0
    )
    r["recall@10 afterwards"] = recall(world, retriever)
    return r


def recall(world, retriever) -> float:
    """Against the exact answer, once all writes are done. Reported, no threshold: the indexes are approximate."""
    groups = [h[-1][0] or frozenset() for h in world.history]
    found = expected = 0
    for i in range(500):
        user, q = world.users[i], world.queries[i]
        may = np.repeat([bool(g & set(user.groups)) for g in groups], CHUNKS)
        order = np.argsort(-np.where(may, world.vectors @ q, -9.0))[: min(10, int(may.sum()))]
        best = {f"d{j // CHUNKS}#{j % CHUNKS}" for j in order.tolist()}
        hits = retriever.retrieve(Query("x", vector=q.tolist()), user, k=10).hits
        found, expected = found + len(best & {h.id for h in hits}), expected + len(best)
    return round(found / expected, 4)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("store", choices=sorted(STORES))
    p.add_argument("--server", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--docs", type=int, default=10_000)
    p.add_argument("--scale", type=float, default=1.0, help="multiplies the length of every phase")
    p.add_argument("--kill-every", type=float, help="seconds between two kills in phase A; default 120 times the scale")
    p.add_argument("--search-timeout", type=float, help="of every retriever, in seconds")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    every = a.kill_every or max(8.0, 120 * a.scale)
    if a.search_timeout:
        soak.OPTIONS["search_timeout"] = a.search_timeout
    server, world, result = Server(a.store, a.server), World(a.docs, 11), {}
    server.start()
    backend, create, stored, ready, cut = STORES[a.store](a.port)
    until(create)
    for s in range(0, a.docs, 100):
        parts = [world.chunks(d, world.history[d][0][0]) for d in range(s, min(a.docs, s + 100))]
        backend.add([x for docs, _ in parts for x in docs], np.concatenate([v for _, v in parts]).tolist())
    until(ready)
    print("loaded", len(stored()), flush=True)
    pool = Connections()
    soak.PgVectorBackend = lambda _: backend  # soak's phases make their backend from the pool they are given
    # its writers send revisions, which these backends do not take
    soak.writer = lambda stop, w, b, part, parts, seen: writer(stop, w, ordered, part, parts, seen)
    ordered = InOrder(backend)
    for name, run in (
        ("C growth", lambda: soak.phase_c(world, pool, 480 * a.scale)),
        ("controls", lambda: soak.controls(world, pool)),
        ("B invalidate under load", lambda: soak.phase_b(world, pool, 300 * a.scale)),
        (
            "A change, load and failure",
            lambda: phase_a(world, backend, stored, ready, cut, server, 1800 * a.scale, every),
        ),
    ):
        try:
            result[name] = run()
        except Exception as e:
            result[name] = {"pass": False, "crashed": f"{type(e).__name__}: {e}"}
        print(json.dumps({name: result[name]}, indent=1, default=str), flush=True)
        with open(a.out, "w") as f:
            json.dump(result, f, indent=1, default=str)
    server.kill()
    raise SystemExit(any(r.get("pass") is False for r in result.values()))


if __name__ == "__main__":
    main()
