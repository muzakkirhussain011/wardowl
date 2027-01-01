"""`tenant_recall.py` on the other stores, each with wardowl's defaults.

    python tenant_recall_stores.py --store weaviate --url http://127.0.0.1:8080 \\
        --embeddings msmarco.npz --out tenant_recall_weaviate.json

Every search runs twice for the same readers: by tenant and by group, through
`AllOf(TenantAuthorizer(), MetadataACLAuthorizer())`, and through one field that names the two together.
The second tells what the combination costs from what the store's index costs anyway. `--fetch 50` asks for
50 chunks and keeps the first 10, for stores that stop searching once they have as many as were asked for.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from stores import STORES, make_store

from wardowl import AllOf, MetadataACLAuthorizer, PermissionedRetriever, Query, Subject, TenantAuthorizer

SHARES = {"half": 0.5, "fifth": 0.2, "tenth": 0.1, "twentieth": 0.05, **{f"small-{n}": 0.01 for n in range(15)}}
GROUPS, K = 10, 10


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--store", choices=STORES, required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--embeddings", required=True)
    p.add_argument("--chunks", type=int, default=200_000)
    p.add_argument("--queries", type=int, default=200)
    p.add_argument("--breadth", type=int, help="the store's search breadth, instead of its default")
    p.add_argument("--fetch", type=int, default=K, help="chunks to ask for; the first 10 count")
    p.add_argument("--candidates", type=int, help="pgvector's candidates, instead of the default")
    p.add_argument("--max-scan-tuples", type=int, help="pgvector's max_scan_tuples, with 4 times the scan memory")
    p.add_argument("--refine-factor", type=int, help="LanceDB's refine_factor")
    p.add_argument("--index-type", help="Elasticsearch's index type, such as int8_hnsw, or its index_options as JSON")
    p.add_argument("--skip", type=int, default=0, help="leave out this many of the 30 rows, which an earlier run did")
    p.add_argument("--out", required=True)
    a = p.parse_args()
    with np.load(a.embeddings) as saved:
        stored = saved["docs"][: a.chunks].astype(np.float32)
        queries = saved["queries"][: a.queries].astype(np.float32)
    count, dim = stored.shape
    rng = np.random.default_rng(1)
    names = list(SHARES)
    tenants = rng.choice(len(names), size=count, p=np.array(list(SHARES.values())))
    layouts = {"chance": rng.integers(GROUPS, size=count)}
    seeds = stored[rng.choice(count, GROUPS, replace=False)]
    layouts["topic"] = np.argmax(stored @ seeds.T, axis=1)
    both, one = AllOf(TenantAuthorizer(), MetadataACLAuthorizer()), MetadataACLAuthorizer()
    ids = [f"c{i}" for i in range(count)]
    store = make_store(a.store, a.url, a.breadth, index_type=a.index_type, refine_factor=a.refine_factor)
    result: dict = {
        "store": a.store,
        "breadth": a.breadth,
        "fetch": a.fetch,
        "chunks": count,
        "dimensions": dim,
        "runs": [],
    }
    result |= {
        name: value
        for name in ("refine_factor", "index_type", "candidates", "max_scan_tuples", "skip")
        if (value := getattr(a, name))
    }
    done = 0
    for by, groups in layouts.items():
        metadata = [
            {"tenant": names[t], "allowed_groups": [f"group-{g}", f"{names[t]}/group-{g}"]}
            for t, g in zip(tenants, groups, strict=True)
        ]
        backend = None
        for tenant in ("half", "fifth", "tenth", "twentieth", "small-0"):
            for many in (1, 3, 8):
                mine = np.sort(rng.choice(GROUPS, many, replace=False))
                done += 1
                if done <= a.skip:
                    continue
                if backend is None:
                    loaded = store.load(ids, ["text"] * count, stored, metadata)
                    print(by, json.dumps(loaded), flush=True)
                    backend = store.backend(None, 1)
                    if a.candidates:
                        backend.candidates = a.candidates
                    if a.max_scan_tuples:
                        backend.max_scan_tuples, backend.scan_mem_multiplier = a.max_scan_tuples, 4
                allowed = (tenants == names.index(tenant)) & np.isin(groups, mine)
                may = np.flatnonzero(allowed)
                best = [{int(may[j]) for j in row} for row in np.argsort(-(queries @ stored[may].T), axis=1)[:, :K]]
                row: dict = {"groups by": by, "tenant": tenant, "groups": many}
                row["readable"] = round(float(allowed.mean()), 4)
                for label, authorizer, subject in (
                    ("tenant and group", both, Subject("x", {f"group-{g}" for g in mine}, {"tenant": tenant})),
                    ("one field", one, Subject("x", {f"{tenant}/group-{g}" for g in mine})),
                ):
                    retriever = PermissionedRetriever(backend, authorizer, strategy="prefilter")
                    for vector in queries[:20]:
                        retriever.retrieve(Query("", vector=vector.tolist()), subject, k=a.fetch)
                    times, found, total, wrong = [], 0, 0, 0
                    for vector, right in zip(queries, best, strict=True):
                        query = Query("", vector=vector.tolist())
                        began = time.perf_counter()
                        hits = retriever.retrieve(query, subject, k=a.fetch).hits[:K]
                        times.append(time.perf_counter() - began)
                        got = {int(hit.id[1:]) for hit in hits}
                        found += len(got & right)
                        total += len(right)
                        wrong += sum(not allowed[i] for i in got)
                    row[label] = {
                        "recall@10": round(found / total, 4),
                        "median ms": round(float(np.median(times)) * 1e3, 2),
                        "p99 ms": round(float(np.percentile(times, 99)) * 1e3, 2),
                        "chunks the reader may not see": wrong,
                    }
                result["runs"].append(row)
                print(json.dumps(row), flush=True)
                with open(a.out, "w") as f:
                    json.dump(result, f, indent=1)
    os._exit(0)


if __name__ == "__main__":
    main()
