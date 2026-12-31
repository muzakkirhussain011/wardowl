"""Hybrid search: the results of several backends, fused by reciprocal rank fusion.

    vector = ElasticsearchBackend(client, "docs", embed)
    keyword = ElasticsearchBackend(client, "docs", None, mode="keyword")
    retriever = PermissionedRetriever(RankFusion(vector, keyword), authorizer)
    retriever.retrieve("travel policy", subject)  # or Query(text=..., vector=...) to embed it yourself

With PermissionedRetriever, each input ranking is checked before fusion. Direct calls to
search and asearch have no subject or authorizer. A chunk's score is the sum, over the backends that returned it, of
`weight / (rank_constant + rank)`; scores from different backends never need to be comparable.

A chunk that two backends return with different metadata (for example a keyword index not yet
updated after a permission change) is left out and logged: its permissions are uncertain, so it is
never returned with whichever version came first.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Sequence
from itertools import islice, zip_longest

from wardowl._calls import to_thread
from wardowl.filters import Filter, matches
from wardowl.retriever import RetrievalResult, SearchBackend, _Check, _Plan, _Rankings
from wardowl.types import Hit, Query

__all__ = ["RankFusion"]

_log = logging.getLogger("wardowl")


async def _asearch(backend: SearchBackend, query: str | Query, k: int, filter: Filter | None) -> list[Hit]:
    native = getattr(backend, "asearch", None)
    if native is not None:
        return list(islice(await native(query, k, filter), k))
    return await to_thread(lambda: list(islice(backend.search(query, k, filter), k)))


class RankFusion:
    """A backend that searches several backends and fuses their rankings (reciprocal rank fusion).

    `weights` (one per backend, default 1 each) scale each backend's contribution.
    `rank_constant` (default 60, as in the original RRF paper) damps the advantage of the very top
    ranks. `depth` is how many results each backend is asked for (default: the `k` requested).
    Filters are supported when every backend supports them. Every backend gets the same query: a
    `Query` with both `text` and `vector` gives keyword backends the text and vector backends the
    vector, so the query is embedded once, by you, however many vector backends there are.

    `exact_search` is False even when every backend is exact, so the retriever reports a fused
    result shorter than k as possibly incomplete. A short fused list does not prove that the
    backends ran out: a chunk whose metadata differs between backends is left out after each
    backend has filled its list, and a `depth` below k cuts each list short.
    """

    exact_search = False

    def __init__(
        self,
        *backends: SearchBackend,
        weights: Sequence[float] | None = None,
        rank_constant: float = 60.0,
        depth: int | None = None,
    ) -> None:
        if not backends:
            raise ValueError("RankFusion needs at least one backend")
        chosen = [1.0] * len(backends) if weights is None else [float(w) for w in weights]
        if len(chosen) != len(backends) or not all(math.isfinite(w) and w > 0 for w in chosen):
            raise ValueError("weights must be one positive number per backend")
        if not (math.isfinite(rank_constant) and rank_constant >= 0):
            raise ValueError("rank_constant must be a non-negative number")
        if depth is not None and depth < 1:
            raise ValueError("depth must be positive")
        self.backends = backends
        self.weights = chosen
        self.rank_constant = rank_constant
        self.depth = depth
        self.supports_filters = all(getattr(b, "supports_filters", False) for b in backends)

    def _fuse(self, rankings: Sequence[Sequence[Hit]], k: int) -> list[Hit]:
        scores: dict[str, float] = {}
        first: dict[str, Hit] = {}
        conflicting: set[str] = set()
        for weight, hits in zip(self.weights, rankings, strict=True):
            rank = 0
            seen: set[str] = set()
            for hit in hits:
                earlier = first.setdefault(hit.id, hit)
                if earlier.metadata != hit.metadata:
                    conflicting.add(hit.id)
                if hit.id in seen:  # a backend that repeats a chunk counts it once, at its best rank
                    continue
                seen.add(hit.id)
                rank += 1
                scores[hit.id] = scores.get(hit.id, 0.0) + weight / (self.rank_constant + rank)
        if conflicting:
            _log.warning(
                "wardowl RankFusion left out %d chunks whose metadata differs between backends", len(conflicting)
            )
        fused = [
            Hit(doc_id, first[doc_id].text, score, first[doc_id].metadata)
            for doc_id, score in scores.items()
            if doc_id not in conflicting
        ]
        fused.sort(key=lambda h: (-h.score, h.id))
        return fused[:k]

    def _permitted(
        self,
        query: str | Query,
        k: int,
        permission: Filter | None,
        scope: Filter | None,
        *,
        recheck: bool,
        overfetch: int,
        limit: int,
    ) -> _Plan:
        """Authorize the inputs of RRF. Keep all decisions local to one retrieval."""
        if any(isinstance(b, RankFusion) for b in self.backends):
            raise ValueError("use a single RankFusion over the individual backends")
        depth = min(self.depth or k, limit)
        fetch = depth if permission is not None else min(depth * overfetch, limit)
        first: dict[str, Hit] = {}
        conflicts: set[str] = set()
        allowed: set[str] = set()
        checked: set[str] = set()
        denied = 0
        remote = permission is None or recheck
        while True:
            rankings: list[list[Hit]] = yield _Rankings(query, fetch, permission if permission is not None else scope)
            # Share the candidate budget across sources. Inspect all copies for drift,
            # including a later copy of an id already checked on a smaller fetch.
            for row in zip_longest(*rankings):
                for hit in row:
                    if hit is None:
                        continue
                    if len(first) >= limit and hit.id not in first:
                        continue
                    previous = first.setdefault(hit.id, hit)
                    if previous.metadata != hit.metadata or previous.text != hit.text:
                        conflicts.add(hit.id)
            fresh = [hit for key, hit in first.items() if key not in checked and key not in conflicts]
            if fresh:
                if permission is None or recheck:
                    decisions: list[bool] = yield _Check(fresh)
                else:
                    decisions = [matches(permission, hit.metadata) for hit in fresh]
                checked.update(h.id for h in fresh)
                allowed.update(h.id for h, ok in zip(fresh, decisions, strict=True) if ok)
                denied += decisions.count(False)
            permitted = allowed - conflicts
            # Assign consecutive ranks only to distinct permitted chunks. A larger fetch
            # replaces the previous rankings, so a rank is never reused across rounds.
            clean: list[list[Hit]] = []
            for ranking in rankings:
                ids = dict.fromkeys(h.id for h in ranking if h.id in permitted)
                clean.append([first[key] for key in islice(ids, depth)])
            if permission is not None or fetch >= limit or len(first) >= limit:
                break
            if all(len(raw) < fetch or len(ok) == depth for raw, ok in zip(rankings, clean, strict=True)):
                break
            fetch = min(fetch * overfetch, limit)
        if conflicts:
            _log.warning("wardowl RankFusion left out %d chunks whose copies disagree", len(conflicts))
        hits = self._fuse(clean, k)
        violations = denied if permission is not None else 0
        return RetrievalResult(
            hits,
            "prefilter" if permission is not None else "postfilter",
            examined=len(checked) if remote else 0,
            denied=denied if permission is None else 0,
            violations=violations,
            complete=len(hits) == k and not violations,
            shortfall="unknown" if permission is not None and len(hits) < k else None,
        )

    def _rankings(self, query: str | Query, depth: int, filter: Filter | None) -> list[list[Hit]]:
        return [list(islice(b.search(query, depth, filter), depth)) for b in self.backends]

    async def _arankings(self, query: str | Query, depth: int, filter: Filter | None) -> list[list[Hit]]:
        return list(await asyncio.gather(*(_asearch(b, query, depth, filter) for b in self.backends)))

    def search(self, query: str | Query, k: int, filter: Filter | None = None) -> list[Hit]:
        if k < 1:
            return []
        depth = self.depth or k
        return self._fuse(self._rankings(query, depth, filter), k)

    async def asearch(self, query: str | Query, k: int, filter: Filter | None = None) -> list[Hit]:
        if k < 1:
            return []
        depth = self.depth or k
        return self._fuse(await self._arankings(query, depth, filter), k)
