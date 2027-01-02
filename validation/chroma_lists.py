"""Does the Chroma backend search long lists right, fast, and beside records of earlier versions?

    git show v3.10.0:wardowl/backends/chroma.py > /tmp/chroma_3_10.py
    python chroma_lists.py cases --old /tmp/chroma_3_10.py --cases 700 --seed 1 --out cases.json
    python chroma_lists.py writers --old /tmp/chroma_3_10.py --rounds 20 --out writers.json
    python chroma_lists.py time --old /tmp/chroma_3_10.py --embeddings msmarco.npz --folder /tmp/c --out time.json

`cases` makes small collections at random, lets the released backend and the new one write to each in turn, and
compares every search with a plain loop over the chunks. `writers` changes permissions in one thread while others
search and upgrade. `time` loads 200,000 passages with both versions and measures each size of filter.
The released backend is the file of that version, loaded beside the installed package.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import random
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import chromadb
import numpy as np

from wardowl import And, Document, Filter, In, Or, Query
from wardowl.backends import chroma as new

DIM = 8


def load_old(path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location("chroma_released", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["chroma_released"] = module
    spec.loader.exec_module(module)
    assert not hasattr(module.ChromaBackend, "upgrade"), "that is not the released version"
    return module


def allows(f: Filter, metadata: dict[str, Any]) -> bool:
    """The reference: written from the documentation of the filters, without wardowl's own code."""
    if isinstance(f, And):
        return all(allows(c, metadata) for c in f.clauses)
    if isinstance(f, Or):
        return any(allows(c, metadata) for c in f.clauses)
    value = metadata.get(f.field)
    held = value if isinstance(value, list) else [value]
    return any(type(h) is type(v) and h == v for h in held for v in f.values if type(h) in (str, int))


# ---- Cases -----------------------------------------------------------------------------------

# Names and values that could be taken for the fields the backend derives.
FIELDS = ["groups", "users", "wardowl", "n", "team"]
VALUES: list[str | int] = [
    *range(40),
    *(f"v{i}" for i in range(40)),
    "",
    "0",
    "n",
    "s:v1",
    "i:1",
    "::",
    "layout",
    "é",
    "*",
]


def some_metadata(r: random.Random) -> dict[str, Any]:
    def value() -> Any:
        kind = r.random()
        if kind < 0.2:
            return r.choice(VALUES)
        if kind < 0.3:
            return r.choice([True, None, 1.5, {"a": 1}, []])
        size = r.choice([1, 2, 3, 3, 5, 9]) if kind < 0.95 else r.choice([64, 65, 80])
        return [*r.sample(VALUES, size), *r.choice([[], [], [True], [None, 2.5]])]

    return {name: value() for name in r.sample(FIELDS, r.randint(0, 4))}


def some_filter(r: random.Random, depth: int = 0) -> Filter:
    if depth < 3 and r.random() < 0.35:
        return r.choice([And, Or])(*(some_filter(r, depth + 1) for _ in range(r.randint(1, 3))))
    return In(r.choice(FIELDS), r.sample(VALUES, r.choice([0, 1, 1, 2, 5, 20, 60])))


def cases(a: argparse.Namespace) -> dict[str, Any]:
    old, client = load_old(a.old), chromadb.EphemeralClient()
    counts = dict.fromkeys(("searches", "matches", "writes", "writes by the released version", "upgrades"), 0)
    differences: list[dict[str, Any]] = []
    for case in range(a.first, a.first + a.cases):
        r = random.Random(f"{a.seed}-{case}")
        collection = client.create_collection(
            f"c{uuid.uuid4().hex}", configuration={"hnsw": {"space": "cosine"}}, embedding_function=None
        )
        newer, older = new.ChromaBackend(collection), old.ChromaBackend(collection)
        stored: dict[str, tuple[np.ndarray, dict[str, Any]]] = {}
        for _ in range(r.randint(3, 10)):
            writer = r.choice([newer, newer, older])
            by_old = writer is older
            action = r.random()
            if action < 0.6 or not stored:
                names = r.sample([f"d{i}" for i in range(40)], r.randint(1, 20))
                vectors = [np.array([r.gauss(0, 1) for _ in range(DIM)], dtype=np.float32) for _ in names]
                written = [some_metadata(r) for _ in names]
                writer.add([Document(i, "text", m) for i, m in zip(names, written, strict=True)], embeddings=vectors)
                stored.update({i: (v, m) for i, v, m in zip(names, vectors, written, strict=True)})
            elif action < 0.85:
                changes = {i: some_metadata(r) for i in r.sample(sorted(stored), r.randint(1, len(stored)))}
                writer.set_metadata(changes)
                stored.update({i: (stored[i][0], m) for i, m in changes.items()})
            else:
                gone = r.sample(sorted(stored), r.randint(1, max(1, len(stored) // 3)))
                writer.delete(gone)
                for i in gone:
                    del stored[i]
            counts["writes"] += 1
            counts["writes by the released version"] += by_old
            if r.random() < 0.4:
                newer.upgrade()
                counts["upgrades"] += 1
            if by_old:
                newer._ask_again = -math.inf  # five minutes later
            for _ in range(r.randint(1, 3)):
                f, k = some_filter(r), r.randint(1, 12)
                q = np.array([r.gauss(0, 1) for _ in range(DIM)], dtype=np.float32)
                may = [i for i, (_, m) in stored.items() if allows(f, m)]
                near = {i: float(stored[i][0] @ q / np.linalg.norm(stored[i][0]) / np.linalg.norm(q)) for i in may}
                expected = sorted(may, key=lambda i: -near[i])[:k]
                for name, reader in (("new", newer), ("released", older)):
                    got = [h.id for h in reader.search(Query(vector=q.tolist()), k, f)]
                    counts["searches"] += name == "new"
                    counts["matches"] += len(expected) if name == "new" else 0
                    if got != expected:
                        missing = [i for i in expected if i not in got]
                        by_filter = collection.get(where=new.filter_to_where(f), include=[])["ids"]
                        whole = collection.query(query_embeddings=[q], n_results=len(stored), include=[])["ids"][0]
                        differences.append(
                            {
                                "case": case,
                                "version": name,
                                "k": k,
                                "got": got,
                                "expected": expected,
                                # Which part of Chroma lost them: its filter, or its index, asked for every chunk?
                                "missing": missing,
                                "found by the filter alone": [i for i in missing if i in by_filter],
                                "found by the index without a filter": [i for i in missing if i in whole],
                                "stored": len(stored),
                                "the index returned": len(whole),
                            }
                        )
        client.delete_collection(collection.name)
    return {"cases": a.cases, "seed": a.seed, **counts, "differences": len(differences), "first": differences[:5]}


# ---- Writers ---------------------------------------------------------------------------------


def one_round(number: int, seed: int, old: ModuleType, client: Any, out: dict[str, int]) -> None:
    groups = [f"g{i}" for i in range(12)]
    r = random.Random(f"{seed}-{number}")
    collection = client.create_collection(f"w{uuid.uuid4().hex}", embedding_function=None)
    vectors = np.random.default_rng(number).normal(size=(600, DIM)).astype(np.float32)
    # For each chunk, its groups and from when to when a search may have found it with them.
    history = {f"d{i}": [(0.0, math.inf, tuple(r.sample(groups, r.randint(1, 4))))] for i in range(600)}
    old.ChromaBackend(collection).add(
        [Document(i, "text", {"groups": list(h[0][2])}) for i, h in history.items()], embeddings=vectors
    )
    stop = threading.Event()
    seen: list[tuple[float, float, str, frozenset[str]]] = []
    problems: list[BaseException] = []

    def change() -> None:
        writer = new.ChromaBackend(collection)
        changes = {i: tuple(r.sample(groups, r.randint(1, 4))) for i in r.sample(sorted(history), 20)}
        before = time.perf_counter()
        if r.random() < 0.5:
            writer.set_metadata({i: {"groups": list(g)} for i, g in changes.items()})
        else:
            chunks = [Document(i, "text", {"groups": list(g)}) for i, g in changes.items()]
            writer.add(chunks, embeddings=[vectors[int(i[1:])] for i in changes])
        after = time.perf_counter()
        for i, g in changes.items():  # both states may be seen while the write runs
            start, _, was = history[i][-1]
            history[i][-1:] = [(start, after, was), (before, math.inf, g)]
        out["changes"] += len(changes)

    readers = threading.local()

    def search() -> None:
        if not hasattr(readers, "backend"):
            readers.backend, readers.random = new.ChromaBackend(collection), random.Random(threading.get_ident())
        if readers.random.random() < 0.2:
            readers.backend._ask_again = -math.inf
        mine = frozenset(readers.random.sample(groups, 3))
        before = time.perf_counter()
        vector = [readers.random.gauss(0, 1) for _ in range(DIM)]
        hits = readers.backend.search(Query(vector=vector), 10, In("groups", mine))
        after = time.perf_counter()
        seen.extend((before, after, h.id, mine) for h in hits)
        out["searches"] += 1

    def repeat(action: Any) -> None:
        try:
            while not stop.is_set():
                action()
        except BaseException as error:
            problems.append(error)

    threads = [threading.Thread(target=repeat, args=(action,)) for action in (change, search, search)]
    for thread in threads:
        thread.start()
    time.sleep(0.5)
    out["upgraded meanwhile"] += new.ChromaBackend(collection).upgrade()
    time.sleep(0.5)
    stop.set()
    for thread in threads:
        thread.join()
    if problems:
        raise problems[0]
    out["hits"] += len(seen)
    for before, after, i, mine in seen:
        held = [g for start, end, g in history[i] if start <= after and end >= before]
        out["never allowed"] += not any(mine & set(g) for g in held)
    reader = new.ChromaBackend(collection)
    assert reader._lists_have_positions(), "the upgrade left a record without the mark"
    for g in groups:
        expected = {i for i, h in history.items() if g in h[-1][2]}
        got = {h.id for h in reader.search(Query(vector=[1.0] * DIM), 600, In("groups", [g, "none"]))}
        out["wrong afterwards"] += got != expected
    client.delete_collection(collection.name)


def writers(a: argparse.Namespace) -> dict[str, Any]:
    """Searches while one thread changes permissions and another upgrades; then the state they left."""
    old, client = load_old(a.old), chromadb.EphemeralClient()
    out = {"searches": 0, "hits": 0, "changes": 0, "upgraded meanwhile": 0, "never allowed": 0, "wrong afterwards": 0}
    for number in range(a.rounds):
        one_round(number, a.seed, old, client, out)
    return {"rounds": a.rounds, "seed": a.seed, **out}


# ---- Time ------------------------------------------------------------------------------------


def size_of(folder: Path) -> int:
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())


def timed(a: argparse.Namespace) -> dict[str, Any]:
    old = load_old(a.old)
    with np.load(a.embeddings) as saved:
        vectors = saved["docs"][: a.chunks].astype(np.float32)
        queries = saved["queries"][: a.queries].astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    queries /= np.linalg.norm(queries, axis=1, keepdims=True)
    n, rng = len(vectors), np.random.default_rng(1)
    held = [sorted(set(rng.integers(0, a.groups, size).tolist())) for size in rng.integers(1, 9, n)]
    docs = [
        Document(str(i), "text", {"doc_id": f"doc-{i}", "groups": [f"g{g}" for g in gs]}) for i, gs in enumerate(held)
    ]
    out: dict[str, Any] = {"chunks": n, "groups": a.groups, "chromadb": chromadb.__version__, "load": {}, "rows": []}
    backends: dict[str, Any] = {}
    for name, module in (("released", old), ("new", new)):
        folder = Path(a.folder) / name
        shutil.rmtree(folder, ignore_errors=True)
        client = chromadb.PersistentClient(path=str(folder))
        collection = client.create_collection(
            "docs", configuration={"hnsw": {"space": "cosine"}}, embedding_function=None
        )
        backends[name] = module.ChromaBackend(collection)
        began = time.perf_counter()
        for i in range(0, n, 5000):
            backends[name].add(docs[i : i + 5000], embeddings=vectors[i : i + 5000])
        out["load"][name] = {"s": round(time.perf_counter() - began, 1), "bytes": size_of(folder)}
        print(name, out["load"][name], flush=True)

    def readable(f: In) -> np.ndarray:
        if f.field == "doc_id":
            return np.array(sorted(int(str(v)[4:]) for v in f.values))
        mine = {int(str(v)[1:]) for v in f.values}
        return np.array([i for i, gs in enumerate(held) if not mine.isdisjoint(gs)])

    def measure(name: str, version: str, f: In, may: np.ndarray, seconds: float) -> None:
        times, right, asked, began, strangers = [], [], 0, time.perf_counter(), 0
        for q in queries:
            if times and time.perf_counter() - began > seconds:
                break
            start = time.perf_counter()
            hits = backends[version].search(Query(vector=q.tolist()), 10, f)
            times.append((time.perf_counter() - start) * 1000)
            best = set(may[np.argsort(-(vectors[may] @ q), kind="stable")[:10]].tolist())
            right.append(len({int(h.id) for h in hits} & best))
            asked += len(best)
            strangers += sum(int(h.id) not in set(may.tolist()) for h in hits) if len(may) < n else 0
        row = {
            "filter": f.field,
            "values": len(f.values),
            "readable": len(may),
            "version": name,
            "searches": len(times),
            "first ms": round(times[0], 1),
            "p50 ms": round(float(np.percentile(times, 50)), 1),
            "p95 ms": round(float(np.percentile(times, 95)), 1),
            "recall@10": round(sum(right) / asked, 4),
            "right in each search": right,
            "forbidden": strangers,
        }
        out["rows"].append(row)
        print(json.dumps(row), flush=True)

    filters = [
        *(In("groups", [f"g{g}" for g in rng.choice(a.groups, size, replace=False)]) for size in a.group_filters),
        *(In("doc_id", [f"doc-{i}" for i in rng.choice(n, size, replace=False)]) for size in a.document_filters),
    ]
    for f in filters:
        may = readable(f)
        measure("new", "new", f, may, 30)
        measure("released", "released", f, may, a.patience if len(f.values) <= a.patient_to else 1)
    if a.only_compare:
        return out
    # The released version's collection, read by the new one: before the upgrade, and after it.
    backends["old collection"] = new.ChromaBackend(backends["released"].collection)
    few = [f for f in filters if len(f.values) in (8, 30)]
    for f in few:
        measure("new, on the released version's collection", "old collection", f, readable(f), 20)
    began = time.perf_counter()
    changed = backends["old collection"].upgrade()
    out["upgrade"] = {"chunks": changed, "s": round(time.perf_counter() - began, 1)}
    began = time.perf_counter()
    again = backends["old collection"].upgrade()
    out["upgrade"] |= {"chunks the second time": again, "s the second time": round(time.perf_counter() - began, 1)}
    print(out["upgrade"], flush=True)
    for f in filters:
        measure("new, after the upgrade", "old collection", f, readable(f), 20)
    for f in few:
        measure("released, after the upgrade", "released", f, readable(f), 20)
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("cases", "writers", "time"))
    p.add_argument("--old", required=True, help="wardowl/backends/chroma.py of the released version")
    p.add_argument("--out", required=True)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--cases", type=int, default=700)
    p.add_argument("--first", type=int, default=0, help="the number of the first case")
    p.add_argument("--rounds", type=int, default=20)
    p.add_argument("--embeddings")
    p.add_argument("--folder", default="chroma-lists")
    p.add_argument("--chunks", type=int, default=200_000)
    p.add_argument("--groups", type=int, default=5000)
    p.add_argument("--queries", type=int, default=100)
    p.add_argument("--patience", type=float, default=90, help="seconds for the released version in each row")
    p.add_argument("--patient-to", type=int, default=300, help="beyond as many values, it gets one search")
    p.add_argument("--group-filters", type=int, nargs="*", default=[1, 8, 30, 300, 1000, 3000])
    p.add_argument("--document-filters", type=int, nargs="*", default=[1, 30, 300, 3000, 9000, 25_000])
    p.add_argument("--only-compare", action="store_true", help="leave out the upgrade")
    a = p.parse_args()
    result = {"cases": cases, "writers": writers, "time": timed}[a.what](a)
    result["machine"] = {"cpus": os.cpu_count(), "chromadb": chromadb.__version__}
    Path(a.out).write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "rows"}), flush=True)


if __name__ == "__main__":
    main()
