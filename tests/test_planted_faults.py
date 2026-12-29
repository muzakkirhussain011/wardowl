"""Exact behaviour that small faults, planted in the code on purpose, once changed without any other test noticing."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import decimal
import logging
import threading
import time

import pytest

from wardowl import (
    And,
    CachingAuthorizer,
    Document,
    FunctionAuthorizer,
    Hit,
    In,
    InMemoryBackend,
    MetadataACLAuthorizer,
    Or,
    PermissionedRetriever,
    RankFusion,
    Subject,
    TenantAuthorizer,
    filter_from_dict,
    filter_to_dict,
    matches,
)
from wardowl.caching import RedisCache, _digest

NS = "test-policy"
BOB = Subject("bob", ["eng"])
READABLE = In("access", ["read"])


def _hits(*ids):
    """One hit per id; Bob may not read those that start with x."""
    return [Hit(i, i, 1.0, {"access": "private" if i.startswith("x") else "read"}) for i in ids]


def _allowed(subject, hits, action="read"):
    return [h.metadata["access"] == "read" for h in hits]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class Source:
    """An authorizer that counts what it is asked, one hit or filter at a time."""

    def __init__(self):
        self.asked = 0

    def check(self, subject, hits, action="read"):
        self.asked += len(hits)
        return [True] * len(hits)

    def filter_for(self, subject, action="read"):
        self.asked += 1
        return READABLE

    def scope_for(self, subject, action="read"):
        self.asked += 1
        return READABLE


class Shared:
    """Stands in for Redis, and records how long each value was to be kept."""

    def __init__(self):
        self.data, self.kept_for, self.refuses_writes = {}, {}, False

    def get_many(self, keys):
        return [self.data.get(k) for k in keys]

    def set_many(self, entries, ttl):
        if self.refuses_writes:
            raise ConnectionError("read only")
        self.data.update(entries)
        self.kept_for.update(dict.fromkeys(entries, ttl))

    def delete_prefix(self, prefix):
        for key in [k for k in self.data if k.startswith(prefix)]:
            del self.data[key]


class Store:
    """Returns its hits in order and records how many it was asked for."""

    supports_filters = True

    def __init__(self, *hits):
        self.hits, self.asked = list(hits), []

    def search(self, query, k, filter=None):
        self.asked.append(k)
        return self.hits[:k]


def _retrieve(retriever, use_async, k=2):
    if use_async:
        return asyncio.run(retriever.aretrieve("q", BOB, k))
    return retriever.retrieve("q", BOB, k)


both_drivers = pytest.mark.parametrize("use_async", [False, True])


# ---- the cache -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (1, 2),
        (1.5, 2.5),
        (True, False),
        (b"a", b"b"),
        (1, {1}),
        ((1,), [1]),
        ([None, 1], [1, None]),
        ([{}, {"a": 1}], [{"a": 1}, {}]),
        ([set(), {1}], [{1}, set()]),
        (decimal.Decimal("1"), decimal.Decimal("2")),
        (datetime.date(2026, 1, 1), datetime.date(2026, 1, 2)),
    ],
)
def test_chunks_that_differ_only_in_one_value_never_share_a_decision(one, other):
    source = Source()
    cache = CachingAuthorizer(source, ttl=60, shared=Shared(), namespace=NS)
    for value in (one, other):
        cache.check(BOB, [Hit("a", "t", 1.0, {"v": value})])
    assert source.asked == 2
    cache.check(BOB, [Hit("a", "t", 1.0, {"v": one})])
    assert source.asked == 2  # and each is cached


def test_a_digest_tells_apart_parts_that_join_to_the_same_text():
    assert _digest("ab", "c") != _digest("a", "bc")


def test_an_epoch_outlives_every_entry_it_refuses_however_long_the_hold():
    shared = Shared()
    cache = CachingAuthorizer(Source(), ttl=30, shared=shared, namespace=NS, source_staleness=4000)
    cache.invalidate("bob")
    cache.invalidate()
    assert len(shared.kept_for) == 2 and min(shared.kept_for.values()) >= 30 + 4000


@pytest.mark.parametrize("use_shared", [False, True])
def test_a_hold_shorter_than_a_second_is_still_kept(use_shared):
    clock, source, shared = Clock(), Source(), Shared()
    options = {"ttl": 60, "source_staleness": 0.5, "clock": clock}
    if use_shared:
        options |= {"shared": shared, "namespace": NS}
    cache, replica = CachingAuthorizer(source, **options), CachingAuthorizer(source, **options)
    clock.now += 10
    cache.invalidate("bob")
    asks = [cache, replica] if use_shared else [cache]
    for each in asks * 2:
        each.check(BOB, _hits("a"))
    assert source.asked == 2 * len(asks)  # nothing was kept, here or in the replica
    clock.now += 1
    for each in asks * 2:
        each.check(BOB, _hits("a"))
    assert source.asked == 2 * len(asks) + 1


def test_a_full_cache_drops_the_answer_unused_for_longest():
    source = Source()
    cache = CachingAuthorizer(source, ttl=60, maxsize=2)
    a, b, c = _hits("a", "b", "c")
    for hit in (a, b, a, c):  # a is used again, so b is the oldest when c arrives
        cache.check(BOB, [hit])
    assert (source.asked, cache.stats().entries) == (3, 2)
    cache.check(BOB, [a, c])
    assert source.asked == 3
    cache.check(BOB, [b])
    assert source.asked == 4


@both_drivers
def test_every_question_put_to_the_authorizer_counts_as_a_miss(use_async):
    cache = CachingAuthorizer(Source(), ttl=60)

    async def ask():
        await cache.afilter_for(BOB)
        await cache.ascope_for(BOB)
        await cache.acheck(BOB, _hits("a", "b"))

    for _ in range(2):
        if use_async:
            asyncio.run(ask())
        else:
            cache.filter_for(BOB), cache.scope_for(BOB), cache.check(BOB, _hits("a", "b"))
    stats = cache.stats()
    assert (stats.misses, stats.hits) == (4, 4)


def test_a_failed_write_to_the_shared_cache_is_counted_and_logged(caplog):
    shared = Shared()
    cache = CachingAuthorizer(Source(), ttl=60, shared=shared, namespace=NS)
    shared.refuses_writes = True
    with caplog.at_level(logging.WARNING, logger="wardowl"):
        assert cache.check(BOB, _hits("a")) == [True]
    assert cache.stats().shared_failures == 1
    (record,) = caplog.records
    assert "write failed" in record.message and record.exc_info


def test_a_failed_read_of_the_shared_cache_is_logged(caplog, monkeypatch):
    shared = Shared()
    monkeypatch.setattr(shared, "get_many", lambda keys: [None])  # one value too few, or a wrong type
    cache = CachingAuthorizer(Source(), ttl=60, shared=shared, namespace=NS)
    with caplog.at_level(logging.WARNING, logger="wardowl"):
        assert cache.check(BOB, _hits("a")) == [True]
    (record,) = caplog.records
    assert "read failed" in record.message and record.exc_info


def test_async_calls_use_the_shared_cache_off_the_event_loop_and_only_when_needed():
    class Slow(Shared):
        def __init__(self):
            super().__init__()
            self.threads = []

        def get_many(self, keys):
            self.threads.append(threading.get_ident())
            return super().get_many(keys)

        def set_many(self, entries, ttl):
            self.threads.append(threading.get_ident())
            super().set_many(entries, ttl)

    shared = Slow()
    cache = CachingAuthorizer(Source(), ttl=60, local_ttl=60, shared=shared, namespace=NS)
    asyncio.run(cache.afilter_for(BOB))
    assert len(shared.threads) == 3  # the global epoch, the answer, and the write of a new one
    assert threading.get_ident() not in shared.threads  # a slow Redis must not hold up other requests
    asyncio.run(cache.afilter_for(BOB))
    assert len(shared.threads) == 3  # this process's own copy answers without asking Redis


def test_an_entry_with_a_wrong_signature_is_ignored_and_logged(caplog):
    class Client:
        def mget(self, keys):
            return [b"0" * 64 + b"planted"]

    with caplog.at_level(logging.WARNING, logger="wardowl"):
        assert RedisCache(Client(), signing_key=b"k" * 32).get_many(["ns:a"]) == [None]
    assert "ns:a has no valid signature" in caplog.text


def test_the_smallest_settings_are_accepted():
    assert CachingAuthorizer(Source(), ttl=0.5, local_ttl=0.5, maxsize=1).maxsize == 1
    RedisCache(None, signing_key=b"k" * 16)
    with pytest.raises(ValueError, match="16 random bytes"):
        RedisCache(None, signing_key=b"k" * 15)
    PermissionedRetriever(Store(), Source(), max_exact_rows=1, max_candidates=1, rerank_depth=1)
    for option in ("max_exact_rows", "max_candidates", "rerank_depth"):
        with pytest.raises(ValueError, match=option):
            PermissionedRetriever(Store(), Source(), **{option: 0})
    assert RankFusion(Store(), depth=1).depth == 1
    with pytest.raises(ValueError, match="depth"):
        RankFusion(Store(), depth=0)


# ---- rank fusion ---------------------------------------------------------------------------------


@both_drivers
def test_fusion_asks_the_authorizer_again_even_when_the_filter_allows(use_async):
    # The filter still allows b, but the permission service no longer does.
    policy = FunctionAuthorizer(lambda subject, hits, action: [h.id != "b" for h in hits], lambda *args: READABLE)
    result = _retrieve(PermissionedRetriever(RankFusion(Store(*_hits("b", "a"))), policy), use_async)
    assert [h.id for h in result.hits] == ["a"]
    assert (result.examined, result.violations, result.denied, result.complete) == (2, 1, 0, False)


def test_a_chunk_a_backend_repeats_counts_once():
    fused = RankFusion(Store(*_hits("a", "a", "b"))).search("q", 3)
    assert [(h.id, h.score) for h in fused] == [("a", 1 / 61), ("b", 1 / 62)]


def test_a_backend_that_does_not_say_it_filters_is_not_given_a_filter_to_enforce():
    class Plain:
        def search(self, query, k, filter=None):
            return []

    assert RankFusion(Store(), Plain()).supports_filters is False


@pytest.mark.parametrize(
    ("ids", "filtered", "complete", "shortfall"),
    [
        (("a", "b"), True, True, None),
        (("a",), True, False, "unknown"),
        (("x", "a", "b"), True, False, None),
        (("a", "b"), False, True, None),
        (("a",), False, False, None),
    ],
)
def test_fusion_says_whether_its_result_is_complete(ids, filtered, complete, shortfall):
    policy = FunctionAuthorizer(_allowed, lambda *args: READABLE if filtered else None)
    result = _retrieve(PermissionedRetriever(RankFusion(Store(*_hits(*ids)), depth=3), policy), False)
    assert (result.complete, result.shortfall) == (complete, shortfall)
    assert (result.denied, result.violations) == (0, int("x" in ids))


def test_fusion_searches_again_only_while_that_can_help():
    def asked(*stores, k=2, **options):
        backend = RankFusion(*stores)
        PermissionedRetriever(backend, FunctionAuthorizer(_allowed), overfetch=2, **options).retrieve("q", BOB, k)
        return [s.asked for s in stores]

    assert asked(Store(*_hits(*"abcdefgh"))) == [[4]]  # enough at once
    assert asked(Store(*_hits("a"))) == [[4]]  # the backend has no more
    assert asked(Store(*_hits(*(f"x{i}" for i in range(6)), "a", "b"))) == [[4, 8]]
    # Two backends spend the budget of four candidates in one round.
    one, two = Store(*_hits("x1", "x2", "x3")), Store(*_hits("x4", "x5", "x6"))
    assert asked(one, two, k=1, max_candidates=4) == [[2], [2]]


def test_fusion_warns_only_about_copies_that_disagree(caplog):
    policy = FunctionAuthorizer(_allowed)
    with caplog.at_level(logging.WARNING, logger="wardowl"):
        _retrieve(PermissionedRetriever(RankFusion(Store(*_hits("a")), Store(*_hits("a"))), policy), False)
        assert not caplog.records
        changed = Hit("a", "a", 1.0, {"access": "private"})
        _retrieve(PermissionedRetriever(RankFusion(Store(*_hits("a")), Store(changed)), policy), False)
    assert "left out 1 chunks whose copies disagree" in caplog.text


# ---- the retriever -------------------------------------------------------------------------------


def test_post_filtering_stops_at_exactly_k_permitted_hits():
    store = Store(*_hits("a", "x1", "b", "x2", "c", "d"))
    result = _retrieve(PermissionedRetriever(store, FunctionAuthorizer(_allowed), overfetch=2), False)
    assert [h.id for h in result.hits] == ["a", "b"] and store.asked == [4]


def test_a_better_hit_found_by_a_wider_search_comes_first():
    class Approximate(Store):
        def search(self, query, k, filter=None):
            super().search(query, k)
            hits = [Hit(h.id, h.text, 0.5, h.metadata) for h in _hits("a", "x1", "x2", "x3")]
            return hits if k == 4 else [Hit("late", "late", 0.9, {"access": "read"}), *hits]

    result = _retrieve(PermissionedRetriever(Approximate(), FunctionAuthorizer(_allowed), overfetch=2), False)
    assert [h.id for h in result.hits] == ["late", "a"]


@pytest.mark.parametrize("recheck", [False, True])
def test_a_pre_filtered_result_reports_what_the_authorizer_was_asked(recheck):
    policy = FunctionAuthorizer(_allowed, lambda *args: READABLE)
    result = _retrieve(PermissionedRetriever(Store(*_hits("a", "b")), policy, recheck=recheck), False)
    assert (result.examined, result.denied, result.violations) == (2 if recheck else 0, 0, 0)


class Approximate:
    """An index that finds one chunk under a filter unless asked to be exact, and takes its time."""

    supports_filters = supports_exact = True

    def __init__(self):
        self.docs = [Document(i, "leave", {"allowed_groups": ["eng"]}) for i in "abc"]
        self.store = InMemoryBackend(self.docs)

    def search(self, query, k, filter=None, *, exact=False):
        time.sleep(0.02)
        hits = self.store.search("leave", k, filter)
        return hits if exact else hits[:1]

    def count(self, filter, limit):
        return min(sum(matches(filter, d.metadata) for d in self.docs), limit)


@pytest.mark.parametrize(("limit", "fallback", "found"), [(3, "exact", 3), (2, "over_limit", 1)])
def test_max_exact_rows_is_the_largest_set_searched_exactly(limit, fallback, found):
    options = {"short_results": "exact", "max_exact_rows": limit}
    result = _retrieve(PermissionedRetriever(Approximate(), MetadataACLAuthorizer(), **options), False, k=5)
    assert (result.fallback, len(result.hits)) == (fallback, found)
    sampled = {"recall_sample_rate": 1.0, "max_exact_rows": limit}
    result = _retrieve(PermissionedRetriever(Approximate(), MetadataACLAuthorizer(), **sampled), False, k=5)
    assert result.recall_sample == ("measured" if limit == 3 else "over_limit")


def test_an_event_reports_durations_in_milliseconds():
    events = []
    retriever = PermissionedRetriever(
        Approximate(), MetadataACLAuthorizer(), short_results="exact", observers=[events.append]
    )
    start = time.perf_counter()
    _retrieve(retriever, False, k=5)
    elapsed = (time.perf_counter() - start) * 1000
    (event,) = events
    # Two searches of at least 20 ms, of which the second repaired the first.
    assert 20 <= event.shortfall_ms <= event.search_ms - 19 <= event.duration_ms <= elapsed + 1


@both_drivers
def test_a_failed_retrieval_reports_its_own_error_even_when_the_audit_fails_too(use_async):
    class Broken(Store):
        def search(self, query, k, filter=None):
            raise ConnectionError("down")

    def unwritable(event):
        raise OSError("disk full")

    events = []
    retriever = PermissionedRetriever(
        Broken(), FunctionAuthorizer(_allowed), observers=[events.append], required_observers=[unwritable]
    )
    with pytest.raises(Exception) as caught:
        _retrieve(retriever, use_async)
    (event,) = events
    assert event.error == type(caught.value).__name__ == "SearchError"
    assert (event.examined, event.denied, event.violations, event.complete) == (0, 0, 0, False)


def test_an_interrupted_retrieval_is_not_reported_as_an_audit_failure():
    class Interrupted(Store):
        async def asearch(self, query, k, filter=None):
            raise KeyboardInterrupt

    def unwritable(event):
        raise OSError("disk full")

    events = []
    retriever = PermissionedRetriever(
        Interrupted(), FunctionAuthorizer(_allowed), observers=[events.append], required_observers=[unwritable]
    )
    with pytest.raises(KeyboardInterrupt):
        _retrieve(retriever, True)
    assert [event.error for event in events] == ["KeyboardInterrupt"]


def test_both_drivers_return_five_hits_by_default():
    store = Store(*_hits(*"abcdefgh"))
    retriever = PermissionedRetriever(store, FunctionAuthorizer(_allowed))
    assert len(retriever.retrieve("q", BOB).hits) == len(asyncio.run(retriever.aretrieve("q", BOB)).hits) == 5


# ---- filters -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"in": {"field": 5, "values": ["a"]}}, "string field and a list"),
        ({"in": {"field": "team", "values": "eng"}}, "string field and a list"),
        ({"and": []}, "non-empty list"),
        ({"or": "ab"}, "non-empty list"),
    ],
)
def test_a_malformed_filter_document_says_what_is_wrong(document, message):
    with pytest.raises(ValueError, match=message):
        filter_from_dict(document)


def test_a_filter_or_authorizer_without_a_field_is_refused():
    with pytest.raises(ValueError, match="field name"):
        In("", ["a"])
    with pytest.raises(ValueError, match="non-empty"):
        TenantAuthorizer("")
    with pytest.raises(TypeError, match="not a filter"):
        filter_to_dict("team")
    with pytest.raises(TypeError, match="not a filter"):
        matches("team", {"team": "a"})


@pytest.mark.parametrize(
    ("built", "name"), [(READABLE, "values"), (And(READABLE), "clauses"), (Or(READABLE), "clauses")]
)
def test_a_filter_cannot_be_changed_after_it_is_built(built, name):
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(built, name, ())


def test_results_and_statistics_cannot_be_changed():
    result = _retrieve(PermissionedRetriever(Store(), FunctionAuthorizer(_allowed)), False)
    for fixed, name in ((result, "hits"), (CachingAuthorizer(Source()).stats(), "hits")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(fixed, name, None)
