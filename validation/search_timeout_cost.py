"""What `search_timeout` costs a search that is in time: `python search_timeout_cost.py --out cost.json`.

The store is a stub that waits, or not, and returns ten hits, so what is timed is wardowl and Python's
threads. "At once" is the number of threads that search, or of tasks on one event loop. Each figure is
the median of three rounds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from wardowl import Document, InMemoryBackend, MetadataACLAuthorizer, PermissionedRetriever, Subject

ANA = Subject("ana", ["eng"])
DOCUMENTS = [Document(f"d{i}", "leave policy", {"allowed_groups": ["eng"]}) for i in range(10)]
HITS = InMemoryBackend(DOCUMENTS).search("leave", 10)


class Store:
    supports_filters = True

    def __init__(self, wait: float) -> None:
        self.wait = wait

    def search(self, query, k, filter=None):
        if self.wait:
            time.sleep(self.wait)
        return HITS[:k]


class AsyncStore(Store):
    async def asearch(self, query, k, filter=None):
        await asyncio.sleep(self.wait)
        return HITS[:k]


def figures(times: list[float], began: float) -> list[float]:
    rate = round(len(times) / (time.perf_counter() - began))
    times.sort()
    return [round(times[len(times) // 2] * 1e3, 3), round(times[int(len(times) * 0.99)] * 1e3, 3), rate]


def threads(retriever: PermissionedRetriever, at_once: int, searches: int) -> list[float]:
    def worker(_: int) -> list[float]:
        times = []
        for _ in range(searches // at_once):
            began = time.perf_counter()
            retriever.retrieve("leave", ANA, k=5)
            times.append(time.perf_counter() - began)
        return times

    began = time.perf_counter()
    with ThreadPoolExecutor(at_once) as pool:
        return figures([t for times in pool.map(worker, range(at_once)) for t in times], began)


def tasks(retriever: PermissionedRetriever, at_once: int, searches: int) -> list[float]:
    async def main() -> list[float]:
        times: list[float] = []

        async def worker() -> None:
            for _ in range(searches // at_once):
                began = time.perf_counter()
                await retriever.aretrieve("leave", ANA, k=5)
                times.append(time.perf_counter() - began)

        began = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(at_once)))
        return figures(times, began)

    return asyncio.run(main())


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    a = p.parse_args()
    modes = {"sync": (Store, threads), "async, sync store": (Store, tasks), "async, async store": (AsyncStore, tasks)}
    result = []
    for mode, (store, run) in modes.items():
        for wait in (0, 0.004):
            for at_once in (1, 16, 32, 64):
                row: dict = {"mode": mode, "store takes ms": wait * 1e3, "at once": at_once}
                rounds: dict[str, list] = {"without": [], "search_timeout=5": []}
                for _ in range(3):
                    for name, seconds in (("without", None), ("search_timeout=5", 5)):
                        retriever = PermissionedRetriever(store(wait), MetadataACLAuthorizer(), search_timeout=seconds)
                        rounds[name].append(run(retriever, at_once, 4000 if at_once > 1 else 2000))
                for name, values in rounds.items():
                    middle = (statistics.median(column) for column in zip(*values, strict=True))
                    row[name] = dict(zip(("median ms", "p99 ms", "searches/s"), middle, strict=True))
                print(json.dumps(row), flush=True)
                result.append(row)
    with open(a.out, "w") as f:
        json.dump(result, f, indent=1)


if __name__ == "__main__":
    main()
