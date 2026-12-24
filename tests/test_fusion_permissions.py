"""Permission checks precede rank fusion, including on the automatic fallback path."""

import asyncio

import pytest

from wardowl import (
    AuthorizationError,
    FunctionAuthorizer,
    Hit,
    In,
    PermissionedRetriever,
    RankFusion,
    Subject,
)


class Store:
    supports_filters = True

    def __init__(self, *ids):
        self.hits = [Hit(i, i, 1.0, {"access": "private" if i.startswith("x") else "read"}) for i in ids]
        self.calls = []

    def search(self, query, k, filter=None):
        self.calls.append((k, filter))
        return self.hits[:k]


def allowed(subject, hits, action):
    return [h.metadata["access"] == "read" for h in hits]


def run(retriever, asynchronous, k=2):
    if asynchronous:
        return asyncio.run(retriever.aretrieve("query", Subject("reader"), k))
    return retriever.retrieve("query", Subject("reader"), k)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("strategy", ["auto", "postfilter", "prefilter"])
def test_only_permitted_hits_have_ranks(asynchronous, strategy):
    f = In("access", ["read"]) if strategy == "prefilter" else None
    policy = FunctionAuthorizer(allowed, lambda subject, action: f)
    backend = RankFusion(Store("x", "a", "b"), Store("b", "a"), depth=3)
    result = run(PermissionedRetriever(backend, policy, strategy=strategy), asynchronous)
    expected = 1 / 61 + 1 / 62
    assert [(h.id, h.score) for h in result.hits] == [("a", expected), ("b", expected)]
    assert result.examined == 3
    assert result.violations == int(f is not None)
    assert result.denied == int(f is None)
    assert result.complete == (f is None)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_regrow_each_ranking_to_permitted_depth(asynchronous):
    first = Store("x1", "x2", "x3", "x4", "a", "b")
    second = Store("b", "a")
    backend = RankFusion(first, second, depth=2, weights=[2, 1], rank_constant=0)
    result = run(PermissionedRetriever(backend, FunctionAuthorizer(allowed), overfetch=2), asynchronous)
    assert [(h.id, h.score) for h in result.hits] == [("a", 2.5), ("b", 2.0)]
    assert (result.examined, result.denied) == (6, 4)


def test_conflicting_copies_are_removed_before_ranking():
    one, two = Store("a", "b"), Store("a", "b")
    two.hits[0] = Hit("a", "a", 1.0, {"access": "private"})
    result = run(PermissionedRetriever(RankFusion(one, two), FunctionAuthorizer(allowed)), False)
    assert [(h.id, h.score) for h in result.hits] == [("b", 2 / 61)]
    assert not result.complete


def test_local_recheck_applies_before_ranking():
    def unavailable(*args):
        pytest.fail("unexpected remote authorization")

    policy = FunctionAuthorizer(unavailable, lambda subject, action: In("access", ["read"]))
    result = run(PermissionedRetriever(RankFusion(Store("x", "a")), policy, recheck=False), False)
    assert [(h.id, h.score) for h in result.hits] == [("a", 1 / 61)]
    assert (result.violations, result.examined) == (1, 0)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_partial_policy_response_fails_closed(asynchronous):
    policy = FunctionAuthorizer(lambda subject, hits, action: [])
    with pytest.raises(AuthorizationError):
        run(PermissionedRetriever(RankFusion(Store("a")), policy), asynchronous)


def test_budget_is_shared_and_scope_is_forwarded():
    scope = In("access", ["read", "private"])

    class Policy(FunctionAuthorizer):
        def scope_for(self, subject, action):
            return scope

    one, two = Store("x1", "x2", "x3"), Store("x4", "x5", "x6")
    backend = RankFusion(one, two)
    result = run(PermissionedRetriever(backend, Policy(allowed), max_candidates=3), False)
    assert result.examined == result.denied == 3
    assert result.hits == [] and not result.complete
    assert one.calls == two.calls == [(3, scope)]


@pytest.mark.parametrize("asynchronous", [False, True])
def test_list_limit_fallback_checks_before_fusion(monkeypatch, asynchronous):
    from wardowl.authorizers.openfga import OpenFGAAuthorizer

    policy = OpenFGAAuthorizer("http://127.0.0.1", "store")
    seen = []

    def reply(endpoint, payload, *args):
        seen.append(endpoint)
        if endpoint == "list-objects":
            return {"objects": [f"document:{i}" for i in range(policy.list_objects_limit)]}
        assert endpoint == "batch-check"
        return {
            "result": {
                c["correlation_id"]: {"allowed": c["tuple_key"]["object"] in {"document:0", "document:1"}}
                for c in payload["checks"]
            }
        }

    monkeypatch.setattr(policy, "_post", reply)
    first, second = Store("2", "0", "1"), Store("1", "0")
    for store in first, second:
        store.hits = [Hit(h.id, h.text, h.score, {"doc_id": h.id}) for h in store.hits]
    result = run(PermissionedRetriever(RankFusion(first, second), policy), asynchronous)
    assert seen == ["list-objects", "batch-check"]
    assert result.strategy == "postfilter" and result.denied == 1
    assert [(h.id, h.score) for h in result.hits] == [("0", 1 / 61 + 1 / 62), ("1", 1 / 61 + 1 / 62)]


def test_nested_fusion_fails_before_search():
    source = Store("a")
    with pytest.raises(ValueError, match="single RankFusion"):
        run(PermissionedRetriever(RankFusion(RankFusion(source)), FunctionAuthorizer(allowed)), False)
    assert source.calls == []


def test_native_async_and_reranking_receive_the_checked_order():
    class AsyncStore(Store):
        async def asearch(self, query, k, filter=None):
            return self.hits[:k]

        def search(self, *args):
            pytest.fail("expected async search")

    class AsyncPolicy(FunctionAuthorizer):
        async def acheck(self, subject, hits, action):
            return allowed(subject, hits, action)

    def rerank(query, hits):
        assert [(h.id, h.score) for h in hits] == [("a", 1 / 61 + 1 / 62), ("b", 1 / 61 + 1 / 62)]
        return hits

    backend = RankFusion(AsyncStore("x", "a", "b"), Store("b", "a"))
    retriever = PermissionedRetriever(
        backend, AsyncPolicy(lambda *args: pytest.fail("expected async check")), reranker=rerank
    )
    assert [h.id for h in run(retriever, True).hits] == ["a", "b"]
