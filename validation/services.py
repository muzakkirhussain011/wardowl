"""Real OpenFGA and SpiceDB servers while group memberships change, hang and die (README.md, V8). Linux only.

Judged by the oracle of soak.py: a hit is a leak when no membership valid during the retrieval allows it, or, for a
server that may answer from the past, valid at most `max_staleness` seconds before it.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request

import numpy as np
from psycopg_pool import ConnectionPool
from soak import DIM, GROUPS, URL, Service, World, now, readers

from wardowl import CachingAuthorizer, PermissionedRetriever
from wardowl.authorizers.openfga import OpenFGAAuthorizer
from wardowl.authorizers.spicedb import SpiceDBAuthorizer
from wardowl.backends.pgvector import PgVectorBackend, create_schema

FGA, SPICE, TOKEN = "http://127.0.0.1:18080", "http://127.0.0.1:18443", "validation"
VERSIONS = {"openfga": "1.22.0", "spicedb": "1.56.2"}  # the ones CI tests
MEMBER = {"this": {}}
MODEL = {
    "schema_version": "1.1",
    "type_definitions": [
        {"type": "user"},
        {
            "type": "group",
            "relations": {"member": MEMBER},
            "metadata": {"relations": {"member": {"directly_related_user_types": [{"type": "user"}]}}},
        },
        {
            "type": "document",
            "relations": {"viewer": MEMBER},
            "metadata": {
                "relations": {"viewer": {"directly_related_user_types": [{"type": "group", "relation": "member"}]}}
            },
        },
    ],
}
SCHEMA = """
definition user {}

definition group {
	relation member: user
}

definition document {
	relation viewer: group#member
	permission view = viewer
}
"""


class DocIds(World):
    def chunks(self, d, acl):
        docs, vectors = super().chunks(d, acl)
        for x in docs:
            x.metadata["doc_id"] = f"d{d}"
        return docs, vectors


def post(url: str, payload: dict, token: str | None = None) -> dict:
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(payload).encode(), headers), timeout=60) as r:
        return json.loads(r.read())


def start(name: str) -> subprocess.Popen:
    v = VERSIONS[name]
    repo = {"openfga": "openfga/openfga", "spicedb": "authzed/spicedb"}[name]
    url = f"https://github.com/{repo}/releases/download/v{v}/{name}_{v}_linux_amd64.tar.gz"
    os.makedirs(f"/tmp/{name}", exist_ok=True)
    subprocess.run(f"curl -sSfL --retry 3 {url} | tar xz -C /tmp/{name}", shell=True, check=True)
    env = {
        **os.environ,
        "OPENFGA_HTTP_ADDR": "127.0.0.1:18080",
        "OPENFGA_GRPC_ADDR": "127.0.0.1:18081",
        "OPENFGA_PLAYGROUND_ENABLED": "false",
        "OPENFGA_METRICS_ENABLED": "false",
        "OPENFGA_LOG_LEVEL": "warn",
    }
    args = (
        ["run"]
        if name == "openfga"
        else [
            "serve",
            "--grpc-preshared-key",
            TOKEN,
            "--http-enabled",
            "--http-addr",
            "127.0.0.1:18443",
            "--grpc-addr",
            "127.0.0.1:18444",
            "--datastore-engine",
            "memory",
            "--log-level",
            "warn",
        ]
    )
    log = open(f"/tmp/{name}.log", "w")
    return subprocess.Popen([f"/tmp/{name}/{name}", *args], env=env, stdout=log, stderr=log)


class OpenFGA:
    def __init__(self) -> None:
        self.store = post(f"{FGA}/stores", {"name": "validation"})["id"]
        self.model = post(f"{FGA}/stores/{self.store}/authorization-models", MODEL)["authorization_model_id"]

    def write(self, add: list[tuple], remove: list[tuple] = ()) -> None:
        def keys(ts):
            return [
                {"user": f"user:{s}" if o.startswith("group") else f"group:{s}#member", "relation": r, "object": o}
                for s, r, o in ts
            ]

        body: dict = {"authorization_model_id": self.model}
        if add:
            body["writes"] = {"tuple_keys": keys(add), "on_duplicate": "ignore"}
        if remove:
            body["deletes"] = {"tuple_keys": keys(remove), "on_missing": "ignore"}
        post(f"{FGA}/stores/{self.store}/write", body)

    def authorizer(self, **options) -> OpenFGAAuthorizer:
        return OpenFGAAuthorizer(FGA, self.store, authorization_model_id=self.model, contextual_groups=False, **options)


class SpiceDB:
    def __init__(self) -> None:
        post(f"{SPICE}/v1/schema/write", {"schema": SCHEMA}, TOKEN)

    def write(self, add: list[tuple], remove: list[tuple] = ()) -> None:
        def update(op, s, r, o):
            kind, _, ident = o.partition(":")
            subject = {"object": {"objectType": "user" if kind == "group" else "group", "objectId": s}}
            if kind == "document":
                subject["optionalRelation"] = "member"
            return {
                "operation": op,
                "relationship": {
                    "resource": {"objectType": kind, "objectId": ident},
                    "relation": r,
                    "subject": subject,
                },
            }

        updates = [update("OPERATION_TOUCH", *t) for t in add] + [update("OPERATION_DELETE", *t) for t in remove]
        post(f"{SPICE}/v1/relationships/write", {"updates": updates}, TOKEN)

    def authorizer(self, **options) -> SpiceDBAuthorizer:
        return SpiceDBAuthorizer(SPICE, TOKEN, **options)


def change(stop, service: Service, engine, cache, seen) -> None:
    rng = random.Random(5)
    while not stop.wait(0.02):
        u = rng.choice(service.world.users)
        old = service.groups(u)
        new = frozenset(f"g{int(rng.random() ** 3 * GROUPS)}" for _ in range(4))
        version = [new, now(), None]
        service.members[u.id].append(version)
        while True:  # both servers take a repeated write as done
            try:
                engine.write(
                    [(u.id, "member", f"group:{g}") for g in new - old],
                    [(u.id, "member", f"group:{g}") for g in old - new],
                ) if new != old else None
                break
            except Exception as e:
                seen[f"write repeated: {type(e).__name__}"] = seen.get(f"write repeated: {type(e).__name__}", 0) + 1
                if stop.is_set():
                    return  # never finished: both versions stay possible
                time.sleep(0.1)
        if cache is not None:
            cache.invalidate(u)
        version[2] = now()
        seen["changes"] = seen.get("changes", 0) + 1


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--docs", type=int, default=2000)
    p.add_argument("--seconds", type=float, default=600)
    p.add_argument("--only", choices=["openfga", "spicedb"])
    p.add_argument("--out", default="services.json")
    a = p.parse_args()
    world, result = DocIds(a.docs, 11), {}
    pool = ConnectionPool(URL, min_size=12, max_size=12, open=True)
    with pool.connection() as c:
        c.execute("DROP TABLE IF EXISTS wardowl_chunks")
    create_schema(pool, DIM)
    backend = PgVectorBackend(pool)
    for s in range(0, a.docs, 200):
        docs, vecs = zip(
            *(world.chunks(d, world.history[d][0][0]) for d in range(s, min(a.docs, s + 200))), strict=True
        )
        backend.add([x for d in docs for x in d], np.concatenate(vecs).tolist())

    settings = {
        "openfga": [
            ("higher consistency", {"consistency": "HIGHER_CONSISTENCY"}, False),
            ("higher consistency, cached and told", {"consistency": "HIGHER_CONSISTENCY"}, True),
        ],
        "spicedb": [
            ("fully consistent", {"consistency": {"fullyConsistent": True}}, False),
            ("default consistency", {}, False),
            ("default consistency, cached and told", {}, True),
        ],
    }
    for name, cases in settings.items():
        if a.only not in (None, name):
            continue
        process = start(name)
        engine, reason = None, ""
        for _ in range(60):
            try:
                engine = OpenFGA() if name == "openfga" else SpiceDB()
                break
            except urllib.error.HTTPError as e:  # it answers, and refuses: waiting will not help
                raise SystemExit(f"{name}: {e.code} {e.read().decode()[:1000]}") from e
            except OSError as e:
                reason = repr(e)
                time.sleep(1)
        if engine is None:
            raise SystemExit(f"{name} did not start: {reason}")
        service = Service(world)
        tuples = [(g, "viewer", f"document:d{d}") for d, acl in enumerate(service.docs) for g in acl]
        tuples += [(u.id, "member", f"group:{g}") for u in world.users for g in u.groups]
        for i in range(0, len(tuples), 100):
            engine.write(tuples[i : i + 100])
        time.sleep(12)  # past SpiceDB's window, so that what was just loaded is not itself "old"
        for label, options, cached in cases:
            inner = engine.authorizer(**options)
            grace = getattr(inner, "max_staleness", 0.0)
            cache = CachingAuthorizer(inner, ttl=3600) if cached else None
            retriever, seen = PermissionedRetriever(backend, cache or inner), {}
            stale = [0]

            def legal(u, d, s, e, service=service, grace=grace, stale=stale):
                if service.legal(u, d, s, e):
                    return True
                stale[0] += 1
                return service.legal(u, d, s - grace, e)

            def segment(
                seconds, *more, retriever=retriever, legal=legal, engine=engine, cache=cache, seen=seen, service=service
            ):
                return readers(world, retriever, 8, seconds, [(change, service, engine, cache, seen), *more], legal)

            def hang(stop, process=process):
                stop.wait(5)
                process.send_signal(signal.SIGSTOP)
                stop.wait(12)
                process.send_signal(signal.SIGCONT)

            r = {"steady": segment(a.seconds), "hangs for 12 s": segment(35, (hang,)), "afterwards": segment(20)}
            r["allowed staleness"], r["older than the retrieval"], r["writes"] = grace, stale[0], seen
            r["pass"] = (
                all(r[s]["leaks"] == 0 for s in ("steady", "hangs for 12 s", "afterwards"))
                and not r["steady"]["errors"]
                and not r["afterwards"]["errors"]
                and set(r["hangs for 12 s"]["errors"]) <= {"AuthorizationError"}
            )
            result[f"{name}: {label}"] = r
            print(json.dumps({f"{name}: {label}": r}, indent=1, default=str), flush=True)
        process.kill()
        process.wait()
        dead = readers(world, PermissionedRetriever(backend, engine.authorizer()), 8, 10)
        dead["pass"] = dead["retrievals"] == 0 and set(dead["errors"]) == {"AuthorizationError"}
        result[f"{name}: killed"] = dead
        with open(a.out, "w") as f:
            json.dump(result, f, indent=1, default=str)
    print({k: v["pass"] for k, v in result.items()}, threading.active_count())
    raise SystemExit(not all(v["pass"] for v in result.values()))


if __name__ == "__main__":
    main()
