"""What `AccessLevels` costs a search: `python levels_cost.py --store qdrant --out levels.json`.

A model of a Confluence site: 20 spaces, each open to one group; 15% of the pages restricted to a
second group, and 5% to a second and a third. The same chunks and readers are stored in three ways:
with every reader's id copied onto the chunk, so that one list is enough, and with `AccessLevels(3)`
and `AccessLevels(5)`. A fourth, `spaces only`, leaves the restrictions out and stores the space's group
alone, the usual way to store group permissions. Recall is against an exact search over the chunks the
subject may read.

`--embeddings file.npz` takes real text instead of synthetic vectors (arrays `docs` and `queries`).
`--by topic` gives each space the chunks nearest to one of them, instead of random ones. On Qdrant,
`--settings all` also tries what its guide recommends for low recall.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import time
import urllib.request

import numpy as np

from wardowl import Document, MetadataACLAuthorizer, PermissionedRetriever, Query, Subject
from wardowl.sync import Access, AccessLevels

SPACES, RESTRICTIONS, USERS, DIM, K = 20, 40, 200, 256, 10


def site(spaces: list[int], rng: random.Random) -> tuple[list[list[str]], dict[str, set[str]]]:
    """The groups each chunk asks for, one a level, and the groups each user is in."""
    asks = []
    for space in spaces:
        levels = [f"space-{space}"]
        deep = rng.random()
        if deep < 0.20:
            levels += [f"team-{n}" for n in rng.sample(range(RESTRICTIONS), 2 if deep < 0.05 else 1)]
        asks.append(levels)
    members = {
        f"user-{n}": {f"space-{s}" for s in rng.sample(range(SPACES), 4)}
        | {f"team-{t}" for t in rng.sample(range(RESTRICTIONS), 6)}
        for n in range(USERS)
    }
    return asks, members


def vectors(count: int, centres: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    v = centres[rng.integers(len(centres), size=count)] + rng.normal(scale=0.6, size=(count, DIM))
    return (v / np.linalg.norm(v, axis=1, keepdims=True)).astype(np.float32)


def settings(store: str, every: bool) -> dict:
    if store != "qdrant" or not every:
        return {"defaults": None}
    from qdrant_client import models as m

    acorn = m.AcornSearchParams(enable=True, max_selectivity=1.0)
    return {
        "defaults": None,
        "hnsw_ef=256": m.SearchParams(hnsw_ef=256),
        "hnsw_ef=512": m.SearchParams(hnsw_ef=512),
        "ACORN": m.SearchParams(acorn=acorn),
        "ACORN, hnsw_ef=256": m.SearchParams(acorn=acorn, hnsw_ef=256),
        "exact": m.SearchParams(exact=True),
    }


def searched(store: str) -> collections.Counter:
    """How Qdrant has searched its segments so far, from its telemetry."""
    counts: collections.Counter = collections.Counter()
    if store != "qdrant":
        return counts

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, dict) and isinstance(value.get("count"), int) and "filter" in key:
                    counts[key] += value["count"]
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    with urllib.request.urlopen("http://127.0.0.1:6333/telemetry?details_level=10", timeout=60) as answer:
        walk(json.load(answer))
    return counts


def backend_for(store: str, name: str, fields: tuple[str, ...], dim: int):
    if store == "qdrant":
        from qdrant_client import QdrantClient

        from wardowl.backends.qdrant import QdrantBackend, create_collection

        client = QdrantClient(url="http://127.0.0.1:6333", check_compatibility=False, timeout=600)
        create_collection(client, name, dim, keyword_fields=fields)
        return QdrantBackend(client, name), client
    from psycopg_pool import ConnectionPool

    from wardowl.backends.pgvector import PgVectorBackend, create_schema

    pool = ConnectionPool(os.environ["WARDOWL_TEST_DATABASE_URL"], min_size=1, max_size=2, open=True)
    create_schema(pool, dim, table=name)
    return PgVectorBackend(pool, table=name), pool


def settle(store: str, handle, name: str) -> None:
    if store == "qdrant":
        while str(handle.get_collection(name).status.value) != "green":
            time.sleep(2)
        return
    with handle.connection() as connection:
        connection.autocommit = True
        connection.execute(f"VACUUM ANALYZE {name}")
        connection.autocommit = False


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--store", choices=["qdrant", "pgvector"], required=True)
    p.add_argument("--chunks", type=int, default=100_000)
    p.add_argument("--subjects", type=int, default=20)
    p.add_argument("--queries", type=int, default=50)
    p.add_argument("--embeddings")
    p.add_argument("--by", choices=["chance", "topic"], default="chance")
    p.add_argument("--settings", choices=["defaults", "all"], default="defaults")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    rng, nrng = random.Random(1), np.random.default_rng(1)
    if a.embeddings:
        with np.load(a.embeddings) as saved:
            stored = saved["docs"][: a.chunks].astype(np.float32)
            queries = saved["queries"][: a.queries].astype(np.float32)
    else:
        centres = nrng.normal(size=(500, DIM))
        stored, queries = vectors(a.chunks, centres, nrng), vectors(a.queries, centres, nrng)
    a.chunks = len(stored)
    if a.by == "topic":
        seeds = stored[nrng.choice(a.chunks, SPACES, replace=False)]
        spaces = np.argmax(stored @ seeds.T, axis=1).tolist()
    else:
        spaces = [rng.randrange(SPACES) for _ in range(a.chunks)]
    asks, members = site(spaces, rng)

    three, five = AccessLevels(3), AccessLevels(5)
    plain = MetadataACLAuthorizer()
    arms = {
        "one list": (plain, ("allowed_users", "allowed_groups")),
        "spaces only": (plain, ("allowed_users", "allowed_groups")),
        "AccessLevels(3)": (three.authorizer(), three.fields),
        "AccessLevels(5)": (five.authorizer(), five.fields),
    }
    readable = {u: np.array([groups.issuperset(levels) for levels in asks]) for u, groups in members.items()}
    open_to = {u: np.array([levels[0] in groups for levels in asks]) for u, groups in members.items()}
    readers: list[list[str]] = [[] for _ in range(a.chunks)]
    for user, mask in readable.items():
        for i in np.flatnonzero(mask):
            readers[i].append(user)
    people = list(members)[: a.subjects]

    def nearest(user: str, mask: np.ndarray) -> list[set[str]]:
        ids = np.flatnonzero(mask)
        best = np.argsort(-(queries @ stored[ids].T), axis=1)[:, :K]
        return [{f"c{ids[j]}" for j in row} for row in best]

    truth = {
        arm: {u: nearest(u, (open_to if arm == "spaces only" else readable)[u]) for u in people}
        for arm in ("one list", "spaces only")
    }
    result: dict = {
        "store": a.store,
        "chunks": a.chunks,
        "vectors": "real text" if a.embeddings else "synthetic",
        "dimensions": stored.shape[1],
        "spaces by": a.by,
        "readable share": round(float(np.mean([readable[u].mean() for u in people])), 4),
        "arms": {},
    }
    retrievers = {}
    for n, (arm, (authorizer, fields)) in enumerate(arms.items()):
        name = f"levels_cost_{n}"
        backend, handle = backend_for(a.store, name, fields, stored.shape[1])
        began = time.perf_counter()
        for start in range(0, a.chunks, 1000):
            documents = []
            for i in range(start, min(start + 1000, a.chunks)):
                if arm == "one list":
                    metadata = Access(users=readers[i]).metadata()
                elif arm == "spaces only":
                    metadata = Access(groups=asks[i][:1]).metadata()
                else:
                    metadata = (three if arm.endswith("(3)") else five).with_access(
                        {}, [Access(groups=[group]) for group in asks[i]]
                    )
                documents.append(Document(f"c{i}", "a page", metadata))
            backend.add(documents, stored[start : start + 1000].tolist())
        settle(a.store, handle, name)
        row = {"seconds to load": round(time.perf_counter() - began), "settings": {}}
        if a.store == "qdrant":
            info = handle.get_collection(name)
            row |= {"segments": info.segments_count, "vectors indexed": info.indexed_vectors_count}
        result["arms"][arm] = row
        print(arm, json.dumps(row), flush=True)
        retrievers[arm] = {
            label: PermissionedRetriever(
                backend if params is None else type(backend)(handle, name, search_params=params),
                authorizer,
                strategy="prefilter",
            )
            for label, params in settings(a.store, a.settings == "all").items()
        }
    for round_ in range(3):  # the first warms the caches and is not kept
        for arm, by_setting in retrievers.items():
            allowed = open_to if arm == "spaces only" else readable
            right = truth["spaces only" if arm == "spaces only" else "one list"]
            for label, retriever in by_setting.items():
                times, found, total, wrong, before = [], 0, 0, 0, searched(a.store)
                for user in people:
                    subject = Subject(user, members[user])
                    for q, vector in enumerate(queries):
                        query = Query("", vector=vector.tolist())
                        began = time.perf_counter()
                        hits = retriever.retrieve(query, subject, k=K).hits
                        times.append(time.perf_counter() - began)
                        found += len({hit.id for hit in hits} & right[user][q])
                        total += len(right[user][q])
                        wrong += sum(not allowed[user][int(hit.id[1:])] for hit in hits)
                if round_:
                    times.sort()
                    row = {
                        "median ms": round(times[len(times) // 2] * 1e3, 2),
                        "p99 ms": round(times[int(len(times) * 0.99)] * 1e3, 2),
                        "recall@10": round(found / total, 4),
                        "chunks the reader may not see": wrong,
                    }
                    if a.store == "qdrant":
                        row["segment searches"] = dict(searched(a.store) - before)
                    result["arms"][arm]["settings"].setdefault(label, []).append(row)
                    print(arm, "|", label, json.dumps(row), flush=True)
    with open(a.out, "w") as f:
        json.dump(result, f, indent=1)
    os._exit(0)


if __name__ == "__main__":
    main()
