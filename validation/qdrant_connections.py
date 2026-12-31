"""Why do connections to a local Qdrant come and go, and why does a search very rarely fail? (validation/README.md, V13)

    python qdrant_connections.py --arm client --seconds 600

Eight threads share one client and search a small collection on 127.0.0.1:6333, calling Qdrant's client directly or
through wardowl, with the client as it is by default or with its connections kept for reuse.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import threading
import time

import httpx
import numpy as np
from qdrant_client import QdrantClient

from wardowl import Document, MetadataACLAuthorizer, PermissionedRetriever, Query, Subject
from wardowl.backends.qdrant import QdrantBackend, create_collection

CALLERS, DOCS, DIM, PORT = 8, 1000, 32, 6333


def established() -> int:
    """Open connections to the server, from Linux's own table."""
    with open("/proc/net/tcp") as f:
        rows = [line.split() for line in f.read().splitlines()[1:]]
    return sum(row[2] == f"0100007F:{PORT:04X}" and row[3] == "01" for row in rows)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--arm", choices=["client", "client, reuse", "wardowl", "wardowl, reuse"], required=True)
    p.add_argument("--seconds", type=float, default=600)
    a = p.parse_args()
    options = {"limits": httpx.Limits(max_connections=100)} if "reuse" in a.arm else {}
    client = QdrantClient(url=f"http://127.0.0.1:{PORT}", check_compatibility=False, **options)
    vectors = np.random.default_rng(1).normal(size=(DOCS, DIM))
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    create_collection(client, "race", DIM)
    backend = QdrantBackend(client, "race")
    backend.add([Document(f"d{i}", "t", {"allowed_groups": ["*"]}) for i in range(DOCS)], vectors.tolist())
    retriever, ana = PermissionedRetriever(backend, MetadataACLAuthorizer()), Subject("ana")
    stop, done = threading.Event(), [0] * CALLERS
    errors: collections.Counter = collections.Counter()
    seen: collections.Counter = collections.Counter()

    def work(i: int) -> None:
        while not stop.is_set():
            vector = vectors[done[i] % DOCS].tolist()
            try:
                if a.arm.startswith("client"):
                    client.query_points("race", query=vector, limit=10)
                else:
                    retriever.retrieve(Query("x", vector=vector), ana, k=10)
            except Exception as e:
                cause = e.__cause__ if type(e).__name__ == "SearchError" else e
                errors[f"{type(e).__name__}: {type(cause).__name__}: {str(cause)[:80]}"] += 1
            done[i] += 1

    threads = [threading.Thread(target=work, args=(i,)) for i in range(CALLERS)]
    for t in threads:
        t.start()
    end = time.monotonic() + a.seconds
    while time.monotonic() < end:
        time.sleep(1)
        seen[established()] += 1
    stop.set()
    for t in threads:
        t.join()
    row = {"arm": a.arm, "searches": sum(done), "errors": dict(errors), "connections seen": dict(sorted(seen.items()))}
    print(json.dumps(row), flush=True)
    os._exit(0)


if __name__ == "__main__":
    main()
