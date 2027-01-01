"""Does a search by tenant and group find the right chunks on Qdrant?

    python tenant_recall.py --embeddings msmarco.npz --out tenant_recall.json

Several tenants share a collection, and each chunk belongs to one of ten groups whose names the tenants
share. A user reads their tenant's chunks in one, three or eight groups, through
`AllOf(TenantAuthorizer(), MetadataACLAuthorizer())`. Recall is against an exact search over the chunks
the user may read. `docs` and `queries` in the file are unit vectors of real text.

`--filter one` names tenant and group together in one field, for the same readers through a filter that
requires one condition. `--tenants two` has one tenant with 90% of the chunks and one with the rest.
`--load` also counts the searches a second that eight threads finish with each setting, over that many
seconds. `--full-scan-threshold 60000` makes the collection as `create_collection` does by default;
without it, the collection has Qdrant's own threshold.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import threading
import time
import urllib.request
from typing import Any

import numpy as np
from qdrant_client import QdrantClient
from qdrant_client import models as m

from wardowl import AllOf, Document, MetadataACLAuthorizer, PermissionedRetriever, Query, Subject, TenantAuthorizer
from wardowl.backends.qdrant import QdrantBackend, create_collection

SHARES = {"half": 0.5, "fifth": 0.2, "tenth": 0.1, "twentieth": 0.05, **{f"small-{n}": 0.01 for n in range(15)}}
TWO = {"most": 0.9, "rest": 0.1}
GROUPS, K, NAME = 10, 10, "tenant_recall"


def acorn(**more) -> m.SearchParams:
    return m.SearchParams(acorn=m.AcornSearchParams(enable=True, **more.pop("only", {})), **more)


SETTINGS = {
    "Qdrant's defaults": m.SearchParams(),
    "wardowl's defaults": None,
    "hnsw_ef=256": m.SearchParams(hnsw_ef=256),
    "hnsw_ef=512": m.SearchParams(hnsw_ef=512),
    "ACORN": acorn(),
    "ACORN, always": acorn(only={"max_selectivity": 1.0}),
    "ACORN, always, hnsw_ef=256": acorn(only={"max_selectivity": 1.0}, hnsw_ef=256),
    "exact": m.SearchParams(exact=True),
}


def searched() -> collections.Counter:
    """How Qdrant has searched its segments so far, from its telemetry."""
    counts: collections.Counter = collections.Counter()

    def walk(node) -> None:
        for key, value in node.items() if isinstance(node, dict) else enumerate(node):
            if isinstance(value, dict) and isinstance(value.get("count"), int) and "filter" in str(key):
                counts[key] += value["count"]
            if isinstance(value, (dict, list)):
                walk(value)

    with urllib.request.urlopen("http://127.0.0.1:6333/telemetry?details_level=10", timeout=60) as answer:
        walk(json.load(answer))
    return counts


def settle(client: QdrantClient, name: str) -> None:
    """Wait until Qdrant has built its indexes: green for five seconds in a row."""
    calm = 0
    while calm < 5:
        time.sleep(1)
        calm = calm + 1 if client.get_collection(name).status.value == "green" else 0


def create(client: QdrantClient, dim: int, index: str, threshold: int | None) -> None:
    if index == "a graph per tenant":
        client.create_collection(
            NAME,
            vectors_config=m.VectorParams(size=dim, distance=m.Distance.COSINE),
            hnsw_config=m.HnswConfigDiff(m=0, payload_m=16, full_scan_threshold=threshold),
        )
    if index != "keyword":
        tenant = m.KeywordIndexParams(type=m.KeywordIndexType.KEYWORD, is_tenant=True)
        if index == "is_tenant":
            create_collection(client, NAME, dim, keyword_fields=(), full_scan_threshold=threshold)
        client.create_payload_index(NAME, "metadata.tenant", field_schema=tenant)
        create_collection(client, NAME, dim)
    else:
        fields = ("tenant", "allowed_users", "allowed_groups")
        create_collection(client, NAME, dim, keyword_fields=fields, full_scan_threshold=threshold)


def rate(retriever: PermissionedRetriever, subject: Subject, queries: np.ndarray, seconds: float) -> float:
    asked = [Query("", vector=vector.tolist()) for vector in queries]
    done, stop = [0] * 8, time.perf_counter() + seconds

    def search(thread: int) -> None:
        while time.perf_counter() < stop:
            retriever.retrieve(asked[(thread * 25 + done[thread]) % len(asked)], subject, k=K)
            done[thread] += 1

    threads = [threading.Thread(target=search, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return round(sum(done) / seconds, 1)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--embeddings", required=True)
    p.add_argument("--chunks", type=int, default=200_000)
    p.add_argument("--queries", type=int, default=200)
    p.add_argument("--filter", choices=["both", "one"], default="both")
    p.add_argument("--tenants", choices=["many", "two"], default="many")
    p.add_argument("--indexes", nargs="+", default=["keyword", "is_tenant", "a graph per tenant"])
    p.add_argument("--by", nargs="+", default=["chance", "topic"], help="how groups are given to chunks")
    p.add_argument("--full-scan-threshold", type=int, help="of the collection, in kilobytes, instead of Qdrant's")
    p.add_argument("--raise-later", action="store_true", help="raise it on the finished collection, not before")
    p.add_argument("--settings", nargs="+", choices=SETTINGS, default=list(SETTINGS), metavar="NAME")
    p.add_argument("--load", type=float, default=0)
    p.add_argument("--out", required=True)
    a = p.parse_args()
    with np.load(a.embeddings) as saved:
        stored = saved["docs"][: a.chunks].astype(np.float32)
        queries = saved["queries"][: a.queries].astype(np.float32)
    count, dim = stored.shape
    rng = np.random.default_rng(1)
    shares = SHARES if a.tenants == "many" else TWO
    names = list(shares)
    client = QdrantClient(url="http://127.0.0.1:6333", check_compatibility=False, timeout=600)
    authorizer: Any = MetadataACLAuthorizer()
    if a.filter == "both":
        authorizer = AllOf(TenantAuthorizer(), authorizer)
    result: dict = {
        "filter": a.filter,
        "full_scan_threshold": a.full_scan_threshold,
        "chunks": count,
        "dimensions": dim,
        "server": client.info().version,
        "runs": [],
    }
    tenants = rng.choice(len(names), size=count, p=np.array(list(shares.values())))
    layouts = {"chance": rng.integers(GROUPS, size=count)}
    seeds = stored[rng.choice(count, GROUPS, replace=False)]
    layouts["topic"] = np.argmax(stored @ seeds.T, axis=1)
    for by in a.by:
        groups = layouts[by]
        for index in a.indexes:
            client.delete_collection(NAME)
            create(client, dim, index, None if a.raise_later else a.full_scan_threshold)
            backend = QdrantBackend(client, NAME)
            began = time.perf_counter()
            for start in range(0, count, 1000):
                rows = range(start, min(start + 1000, count))
                documents = []
                for i in rows:
                    group = f"group-{groups[i]}"
                    if a.filter == "one":
                        group = f"{names[tenants[i]]}/{group}"
                    metadata = {"tenant": names[tenants[i]], "allowed_groups": [group]}
                    documents.append(Document(f"c{i}", "text", metadata))
                backend.add(documents, stored[start : start + 1000].tolist())
            settle(client, NAME)
            info = client.get_collection(NAME)
            loaded = {"seconds": round(time.perf_counter() - began), "segments": info.segments_count}
            if a.raise_later:
                began = time.perf_counter()
                client.update_collection(NAME, hnsw_config=m.HnswConfigDiff(full_scan_threshold=a.full_scan_threshold))
                settle(client, NAME)
                loaded["seconds to raise the threshold"] = round(time.perf_counter() - began)
            for tenant in [name for name in names if name not in {f"small-{n}" for n in range(1, 15)}]:
                for many in (1, 3, 8) if a.tenants == "many" else (3, 8, 10):
                    mine = np.sort(rng.choice(GROUPS, many, replace=False))
                    allowed = (tenants == names.index(tenant)) & np.isin(groups, mine)
                    ids = np.flatnonzero(allowed)
                    best = np.argsort(-(queries @ stored[ids].T), axis=1)[:, :K]
                    prefix = f"{tenant}/" if a.filter == "one" else ""
                    subject = Subject("someone", {f"{prefix}group-{g}" for g in mine}, {"tenant": tenant})
                    row = {"groups by": by, "index": index, **loaded, "tenant": tenant, "groups": many}
                    row |= {"readable": round(float(allowed.mean()), 4), "settings": {}}
                    for label in a.settings:
                        params = SETTINGS[label]
                        retriever = PermissionedRetriever(
                            QdrantBackend(client, NAME, search_params=params), authorizer, strategy="prefilter"
                        )
                        for vector in queries[:20]:
                            retriever.retrieve(Query("", vector=vector.tolist()), subject, k=K)
                        before, times, found, total, wrong = searched(), [], 0, 0, 0
                        for vector, right in zip(queries, best, strict=True):
                            query = Query("", vector=vector.tolist())
                            start_ = time.perf_counter()
                            hits = retriever.retrieve(query, subject, k=K).hits
                            times.append(time.perf_counter() - start_)
                            got = {int(hit.id[1:]) for hit in hits}
                            found += len(got & {int(ids[j]) for j in right})
                            total += len(right)
                            wrong += sum(not allowed[i] for i in got)
                        row["settings"][label] = {
                            "recall@10": round(found / total, 4),
                            "median ms": round(float(np.median(times)) * 1e3, 2),
                            "p99 ms": round(float(np.percentile(times, 99)) * 1e3, 2),
                            "chunks the reader may not see": wrong,
                            "segment searches": dict(searched() - before),
                        }
                        if a.load:
                            row["settings"][label]["a second"] = rate(retriever, subject, queries, a.load)
                    result["runs"].append(row)
                    print(json.dumps(row), flush=True)
                    with open(a.out, "w") as f:
                        json.dump(result, f, indent=1)
    os._exit(0)


if __name__ == "__main__":
    main()
