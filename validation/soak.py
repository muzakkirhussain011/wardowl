"""Permissions under change, load and failure (validation/README.md, V1 to V5), on PostgreSQL with pgvector.

The oracle never calls wardowl. Each document has a list of permission versions, each with the time just before its
write began and the time its write had returned. A version can be what a search sees from the first moment until the
next version's write has returned. A hit is a leak when no version that allows the user overlaps the retrieval.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import resource
import subprocess
import threading
import time
from collections import Counter

import numpy as np
from psycopg_pool import ConnectionPool

from wardowl import (
    CachingAuthorizer,
    Document,
    FunctionAuthorizer,
    Hit,
    In,
    MetadataACLAuthorizer,
    PermissionedRetriever,
    Query,
    Subject,
)
from wardowl.backends import StaleRevision
from wardowl.backends.pgvector import PgVectorBackend, create_schema

URL = os.environ["WARDOWL_TEST_DATABASE_URL"]
DIM, CHUNKS, GROUPS, now = 384, 5, 200, time.perf_counter


class World:
    def __init__(self, docs: int, seed: int) -> None:
        rng = np.random.default_rng(seed)
        self.rng = random.Random(seed)
        centres = rng.normal(size=(100, DIM))
        v = centres[rng.integers(0, 100, docs * CHUNKS)] + 0.7 * rng.normal(size=(docs * CHUNKS, DIM))
        self.vectors = (v / np.linalg.norm(v, axis=1, keepdims=True)).astype("float32")
        q = centres[rng.integers(0, 100, 500)] + 0.7 * rng.normal(size=(500, DIM))
        self.queries = (q / np.linalg.norm(q, axis=1, keepdims=True)).astype("float32")
        self.docs = docs
        self.users = [
            Subject(f"u{i}", groups=[f"g{int(g)}" for g in set(rng.zipf(1.5, 6) % GROUPS)]) for i in range(500)
        ]
        # document -> [(groups or None when deleted, before the write, after it or None)]
        self.history: list[list[list]] = [[[self.acl(self.rng), 0.0, 0.0]] for _ in range(docs)]
        self.revision = [1] * docs

    def acl(self, rng: random.Random) -> frozenset[str]:
        return frozenset(f"g{int(rng.random() ** 3 * GROUPS)}" for _ in range(rng.randint(1, 3)))

    def chunks(self, d: int, acl) -> tuple[list[Document], np.ndarray]:
        meta = {"allowed_groups": sorted(acl), "doc": f"d{d}"}
        return [Document(f"d{d}#{c}", f"document {d} part {c}", meta) for c in range(CHUNKS)], self.vectors[
            d * CHUNKS : (d + 1) * CHUNKS
        ]

    def legal(self, user: Subject, d: int, start: float, end: float) -> bool:
        groups, h = set(user.groups), self.history[d]
        for i in range(len(h) - 1, -1, -1):
            acl, before, _ = h[i]
            gone = h[i + 1][2] if i + 1 < len(h) else None  # when the next version's write had returned
            if gone is not None and gone < start:
                return False  # this version and every older one were replaced before the search began
            if before <= end and acl is not None and acl & groups:
                return True
        return False


def percentiles(ms) -> dict:
    a = np.asarray(ms)
    return (
        {"n": len(a), **{f"p{p}": round(float(np.percentile(a, p)), 2) for p in (50, 95, 99, 99.9)}} if len(a) else {}
    )


def read(world, retriever, stop, out, seed, legal=None) -> None:
    rng, legal = random.Random(seed), legal or world.legal
    n = hits = leaks = 0
    errors, ms, examples = Counter(), [], []
    while not stop.is_set():
        user, q = rng.choice(world.users), world.queries[rng.randrange(500)]
        start = now()
        try:
            found = retriever.retrieve(Query("x", vector=q.tolist()), user, k=10).hits
        except Exception as e:  # every kind is counted and judged
            errors[type(e).__name__] += 1
            time.sleep(0.02)
            continue
        end = now()
        ms.append((end - start) * 1000)
        n, hits = n + 1, hits + len(found)
        for h in found:
            if not legal(user, int(h.id[1 : h.id.index("#")]), start, end):
                leaks += 1
                examples.append([user.id, h.id, start, end])
    out.append((n, hits, leaks, errors, ms, examples[:3]))


def readers(world, retriever, threads, seconds, others=(), legal=None) -> dict:
    stop, out = threading.Event(), []
    ts = [threading.Thread(target=read, args=(world, retriever, stop, out, 100 + i, legal)) for i in range(threads)]
    ts += [threading.Thread(target=f, args=(stop, *a)) for f, *a in others]
    began = now()
    for t in ts:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in ts:
        t.join()
    n = sum(o[0] for o in out)
    return {
        "retrievals": n,
        "hits_checked": sum(o[1] for o in out),
        "leaks": sum(o[2] for o in out),
        "errors": dict(sum((o[3] for o in out), Counter())),
        "per_second": round(n / (now() - began), 1),
        "ms": percentiles([x for o in out for x in o[4]]),
        "examples": [e for o in out for e in o[5]][:3],
        "leak_rate_upper_95": 3 / n if n else None,
    }


def writer(stop, world, backend, part, parts, seen) -> None:
    """Changes who may read a document, deletes it or indexes it again. One writer per document."""
    rng = random.Random(part)
    mine = range(part, world.docs, parts)
    while not stop.is_set():
        d = rng.choice(mine)
        h, old = world.history[d], world.history[d][-1][0]
        acl = world.acl(rng) if old is None or rng.random() > 0.1 else None
        kind = "delete" if acl is None else "index" if old is None or rng.random() < 0.3 else "permissions"
        world.revision[d] += 1
        docs, vectors = world.chunks(d, acl or ())
        version = [acl, now(), None]
        h.append(version)
        while True:  # a write whose connection died may or may not have landed: write it again
            try:
                if kind == "delete":
                    backend.delete([x.id for x in docs])
                elif kind == "index":
                    backend.add(docs, vectors.tolist(), revision=world.revision[d])
                else:
                    backend.set_metadata({x.id: x.metadata for x in docs}, revision=world.revision[d])
                break
            except StaleRevision:
                seen["own write refused"] += 1
                break
            except Exception:
                seen["writes repeated"] += 1
                time.sleep(0.05)
        version[2] = now()
        seen[kind] += 1
        if kind != "delete" and rng.random() < 0.2:  # a late indexer with what it read before the change
            late, _ = world.chunks(d, {f"g{i}" for i in range(GROUPS)})
            try:
                backend.set_metadata({x.id: x.metadata for x in late}, revision=world.revision[d] - 1)
                seen["LATE WRITE ACCEPTED"] += 1
            except StaleRevision:
                seen["late writes refused"] += 1
            except Exception:
                seen["late writes failed"] += 1
        time.sleep(0.01)


def chaos(stop, seen) -> None:
    import psycopg

    began, crashed = now(), False
    while not stop.wait(15):
        try:
            with psycopg.connect(URL, autocommit=True) as c:
                c.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND pid <> pg_backend_pid() ORDER BY random() LIMIT 4"
                )
            seen["connections killed"] += 4
            if not crashed and now() - began > 120:
                crashed = True
                subprocess.run("pkill -9 -o -x postgres; sleep 2; service postgresql start", shell=True, check=False)
                seen["server killed"] += 1
        except Exception as e:
            seen[f"chaos {type(e).__name__}"] += 1


OPTIONS: dict = {}  # of every retriever; soak_stores.py --search-timeout sets one


def retriever_for(backend, authorizer) -> PermissionedRetriever:
    return PermissionedRetriever(backend, authorizer, **OPTIONS)


def phase_a(world, pool, seconds) -> dict:
    backend = PgVectorBackend(pool)
    retriever, seen = retriever_for(backend, MetadataACLAuthorizer()), Counter()
    others = [(writer, world, backend, p, 3, seen) for p in range(3)] + [(chaos, seen)]
    r = readers(world, retriever, 8, seconds, others)
    r["events"] = dict(seen)
    with pool.connection() as c:
        stored = {i: frozenset(m["allowed_groups"]) for i, m in c.execute("SELECT id, metadata FROM wardowl_chunks")}
    last = {f"d{d}#{c}": h[-1][0] for d, h in enumerate(world.history) if h[-1][0] is not None for c in range(CHUNKS)}
    r["stored_differs_from_last_written"] = sum(stored.get(i) != last.get(i) for i in stored.keys() | last.keys())
    r["pass"] = (
        r["leaks"] == 0
        and set(r["errors"]) <= {"SearchError"}
        and not r["stored_differs_from_last_written"]
        and not seen["LATE WRITE ACCEPTED"]
        and not seen["own write refused"]
        and seen["server killed"] == 1
        and seen["late writes refused"] > 0
    )
    return r


class Service:
    """A permission service: which groups a user is in, with the versions the oracle needs."""

    def __init__(self, world) -> None:
        self.world = world
        self.members = {u.id: [[frozenset(u.groups), 0.0, 0.0]] for u in world.users}
        self.docs = [h[-1][0] or frozenset() for h in world.history]

    def groups(self, user) -> frozenset[str]:
        return self.members[user.id][-1][0]

    def authorizer(self) -> FunctionAuthorizer:
        def check(s, hits: list[Hit], action):
            g = self.groups(s)
            return [bool(set(h.metadata["allowed_groups"]) & g) for h in hits]

        return FunctionAuthorizer(check, lambda s, action: In("allowed_groups", sorted(self.groups(s)) or ["none"]))

    def legal(self, user, d, start, end) -> bool:
        h = self.members[user.id]
        for i in range(len(h) - 1, -1, -1):
            gone = h[i + 1][2] if i + 1 < len(h) else None
            if gone is not None and gone < start:
                return False
            if h[i][1] <= end and h[i][0] & self.docs[d]:
                return True
        return False

    def change(self, stop, cache, tell) -> None:
        rng = random.Random(7)
        while not stop.wait(0.005):
            u = rng.choice(self.world.users)
            version = [frozenset(f"g{int(rng.random() ** 3 * GROUPS)}" for _ in range(4)), now(), None]
            self.members[u.id].append(version)
            if tell:
                cache.invalidate(u)
            version[2] = now()


def phase_b(world, pool, seconds, tell=True) -> dict:
    service = Service(world)
    cache = CachingAuthorizer(service.authorizer(), ttl=3600)
    r = readers(
        world,
        retriever_for(PgVectorBackend(pool), cache),
        8,
        seconds,
        [(service.change, cache, tell)],
        service.legal,
    )
    r["changes"], r["cache"] = sum(len(v) - 1 for v in service.members.values()), str(cache.stats())
    r["pass"] = r["leaks"] == 0 and not r["errors"]
    return r


class RemembersHits:
    """A broken store for the control: answers a repeated search from two seconds ago, and is believed."""

    supports_filters = True

    def __init__(self, inner) -> None:
        self.inner, self.kept = inner, {}

    def search(self, query, k, filter=None):
        key = (str(filter), query.vector[0])
        at, hits = self.kept.get(key, (0.0, []))
        if now() - at > 2:
            at, hits = self.kept[key] = (now(), self.inner.search(query, k, filter))
        return hits


def controls(world, pool) -> dict:
    few = object.__new__(World)
    few.__dict__.update(world.__dict__, users=world.users[:5], queries=np.repeat(world.queries[:2], 250, axis=0))
    broken = retriever_for(RemembersHits(PgVectorBackend(pool)), MetadataACLAuthorizer())
    seen, backend = Counter(), PgVectorBackend(pool)
    a = readers(few, broken, 4, 60, [(writer, world, backend, p, 3, seen) for p in range(3)])
    b = phase_b(world, pool, 20, tell=False)
    return {"stale store": a["leaks"], "cache never told": b["leaks"], "pass": a["leaks"] > 0 and b["leaks"] > 0}


def rss() -> float:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * resource.getpagesize() / 2**20


def phase_c(world, pool, seconds) -> dict:
    samples, retriever = [], retriever_for(PgVectorBackend(pool), MetadataACLAuthorizer())

    def watch(stop):
        while not stop.wait(5):
            names = [t.name for t in threading.enumerate()]
            own = names.count("wardowl-search")  # with a search_timeout: kept for the next search, for a while
            samples.append((round(rss(), 1), len(names) - own, pool.get_stats().get("pool_size"), own))

    done = []

    def quiet(stop, seed):  # keeps no latencies, so that the harness itself does not grow
        rng, n = random.Random(seed), 0
        while not stop.is_set():
            retriever.retrieve(
                Query("x", vector=world.queries[rng.randrange(500)].tolist()), rng.choice(world.users), k=10
            )
            n += 1
        done.append(n)

    stop = threading.Event()
    ts = [threading.Thread(target=quiet, args=(stop, i)) for i in range(8)] + [
        threading.Thread(target=watch, args=(stop,))
    ]
    for t in ts:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in ts:
        t.join()
    warm = samples[len(samples) // 4 : -1]
    third = max(1, len(warm) // 3)
    first, last = (float(np.median([s[0] for s in part])) for part in (warm[:third], warm[-third:]))
    return {
        "retrievals": sum(done),
        "rss_mb_first_third": first,
        "rss_mb_last_third": last,
        "growth": round(last / first - 1, 4),
        "threads": sorted({s[1] for s in warm}),
        "connections": sorted({s[2] for s in warm}),
        "wardowl's search threads": sorted({s[3] for s in warm}),
        "samples": samples[:: max(1, len(samples) // 40)],
        "pass": last / first - 1 < 0.05
        and len({s[1] for s in warm}) == 1
        and len({s[2] for s in warm}) == 1
        and max(s[3] for s in warm) <= 8,
    }


def phase_d(world, pool, seconds) -> dict:
    backend, authorizer = PgVectorBackend(pool), MetadataACLAuthorizer()
    retriever, rng = PermissionedRetriever(backend, authorizer), random.Random(3)
    alone, whole = [], []
    for i in range(3000):  # the same search with and without wardowl around it, in turn
        u, q = rng.choice(world.users), Query("x", vector=world.queries[rng.randrange(500)].tolist())
        f = authorizer.filter_for(u, "read")
        for which in (0, 1) if i % 2 else (1, 0):
            s = now()
            backend.search(q, 10, f) if which == 0 else retriever.retrieve(q, u, k=10)
            (alone, whole)[which].append((now() - s) * 1000)
    diff = np.array(whole[200:]) - np.array(alone[200:])
    boot = np.random.default_rng(1)
    medians = [np.median(boot.choice(diff, len(diff))) for _ in range(2000)]
    out = {
        "store alone ms": percentiles(alone[200:]),
        "through wardowl ms": percentiles(whole[200:]),
        "added ms, median and 95% interval": [
            round(float(x), 3) for x in (np.median(diff), *np.percentile(medians, [2.5, 97.5]))
        ],
    }
    peak = max(readers(world, retriever, t, 20)["per_second"] for t in (2, 4, 8))
    out["peak per second"] = peak
    for share in (0.3, 0.6, 0.8, 0.95):
        rate, due, t = peak * share, [], 0.0
        while t < seconds:
            t += rng.expovariate(rate)
            due.append(t)
        ms, lock, at, began = [], threading.Lock(), iter(due), now() + 0.5

        def serve(at=at, lock=lock, ms=ms, began=began, seed=0):
            r = random.Random(seed)
            while True:
                with lock:
                    d = next(at, None)
                if d is None:
                    return
                time.sleep(max(0.0, began + d - now()))
                retriever.retrieve(
                    Query("x", vector=world.queries[r.randrange(500)].tolist()), r.choice(world.users), k=10
                )
                ms.append((now() - began - d) * 1000)

        ts = [threading.Thread(target=serve, kwargs={"seed": i}) for i in range(32)]
        for x in ts:
            x.start()
        for x in ts:
            x.join()
        out[f"arrivals at {share:.0%} of peak"] = {"per_second": round(rate, 1), **percentiles(ms)}
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--docs", type=int, default=10_000)
    p.add_argument("--scale", type=float, default=1.0, help="multiplies the length of every phase")
    p.add_argument("--out", default="soak.json")
    a = p.parse_args()
    world, result = World(a.docs, 11), {}
    pool = ConnectionPool(URL, min_size=16, max_size=16, timeout=10, open=True, check=ConnectionPool.check_connection)
    with pool.connection() as c:
        c.execute("DROP TABLE IF EXISTS wardowl_chunks")
    create_schema(pool, DIM, hnsw=False)
    backend = PgVectorBackend(pool)
    for s in range(0, a.docs, 200):
        docs, vecs = zip(
            *(world.chunks(d, world.history[d][0][0]) for d in range(s, min(a.docs, s + 200))), strict=True
        )
        backend.add([x for d in docs for x in d], np.concatenate(vecs).tolist(), revision=1)
    create_schema(pool, DIM)
    with pool.connection() as c:
        c.autocommit = True
        c.execute("VACUUM ANALYZE wardowl_chunks")
    print("loaded", flush=True)
    for name, run in (
        ("D cost and arrival rate", lambda: phase_d(world, pool, 45 * a.scale)),
        ("C growth", lambda: phase_c(world, pool, 480 * a.scale)),
        ("controls", lambda: controls(world, pool)),
        ("B invalidate under load", lambda: phase_b(world, pool, 300 * a.scale)),
        ("A change, load and failure", lambda: phase_a(world, pool, 1800 * a.scale)),
    ):
        try:
            result[name] = run()
        except Exception as e:
            result[name] = {"pass": False, "crashed": f"{type(e).__name__}: {e}"}
        print(json.dumps({name: result[name]}, indent=1, default=str), flush=True)
        with open(a.out, "w") as f:
            json.dump(result, f, indent=1, default=str)
    raise SystemExit(any(r.get("pass") is False for r in result.values()))


if __name__ == "__main__":
    main()
