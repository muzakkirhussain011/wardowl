"""`PermissionedRetriever(search_timeout=...)`: a store that never answers cannot hold its caller."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from wardowl import (
    Document,
    InMemoryBackend,
    MetadataACLAuthorizer,
    PermissionedRetriever,
    RankFusion,
    SearchError,
    Subject,
)
from wardowl import _calls as calls_module
from wardowl._calls import MOST_LATE, RETRY_AFTER, Calls, to_thread

ANA = Subject("ana", ["eng"])
DOCS = [Document(f"d{i}", "leave policy", {"allowed_groups": ["eng"]}) for i in range(3)]


class Store:
    """An in-memory store that can stop answering, and does not say so."""

    supports_filters = True

    def __init__(self) -> None:
        self.memory, self.answers, self.called = InMemoryBackend(DOCS), threading.Event(), 0
        self.answers.set()

    def search(self, query, k, filter=None):
        self.called += 1
        assert self.answers.wait(30)
        return self.memory.search(query, k, filter)

    def count(self, filter, limit):
        self.called += 1
        assert self.answers.wait(30)
        return len(DOCS)


class ThreadedStore(Store):
    """Like the backends without an async client: its `asearch` runs `search` in a thread."""

    async def asearch(self, query, k, filter=None):
        return await to_thread(self.search, query, k, filter)


class AsyncStore(Store):
    async def asearch(self, query, k, filter=None):
        await asyncio.sleep(0 if self.answers.is_set() else 30)
        return self.memory.search(query, k, filter)


@pytest.fixture
def store():
    made = Store()
    yield made
    made.answers.set()  # let the threads left behind end


def retriever(backend, seconds: float | None = 0.05, **options) -> PermissionedRetriever:
    return PermissionedRetriever(backend, MetadataACLAuthorizer(), search_timeout=seconds, **options)


def late(call) -> SearchError:
    started = time.monotonic()
    with pytest.raises(SearchError) as caught:
        call()
    assert time.monotonic() - started < 5
    assert isinstance(caught.value.__cause__, TimeoutError)
    return caught.value


def test_a_search_that_is_late_raises_and_the_next_one_is_answered(store):
    events = []
    bounded = retriever(store, observers=[events.append])
    assert len(bounded.retrieve("leave", ANA).hits) == 3
    store.answers.clear()
    error = late(lambda: bounded.retrieve("leave", ANA))
    assert str(error) == "search failed"
    assert str(error.__cause__) == "the store did not answer within 0.05 seconds"
    assert (events[-1].error, events[-1].cause, events[-1].returned_ids) == ("SearchError", "TimeoutError", ())
    store.answers.set()
    assert len(bounded.retrieve("leave", ANA).hits) == 3


@pytest.mark.parametrize("kind", [Store, ThreadedStore, AsyncStore])
def test_an_async_search_that_is_late_raises_and_leaves_the_loops_own_threads_free(kind):
    store = kind()
    bounded = retriever(store)

    async def scenario() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        store.answers.clear()
        with pytest.raises(SearchError) as caught:
            await bounded.aretrieve("leave", ANA)
        assert isinstance(caught.value.__cause__, TimeoutError)
        # The late call runs on in a thread of its own; an async one has been cancelled. Either way
        # the loop's executor, here with a single thread, is free again.
        await asyncio.wait_for(asyncio.to_thread(int), 5)
        assert len(bounded._calls._late) == (0 if kind is AsyncStore else 1)
        store.answers.set()
        assert len((await bounded.aretrieve("leave", ANA)).hits) == 3

    try:
        asyncio.run(asyncio.wait_for(scenario(), 20))
    finally:
        store.answers.set()


def test_counts_and_fused_searches_are_bounded_too(store):
    memory = InMemoryBackend(DOCS)
    fused = retriever(RankFusion([memory, store]))
    assert len(fused.retrieve("leave", ANA).hits) == 3
    store.answers.clear()
    late(lambda: fused.retrieve("leave", ANA))
    late(lambda: asyncio.run(fused.aretrieve("leave", ANA)))

    class Counting(Store):
        exact_search = False

        def search(self, query, k, filter=None):
            return self.memory.search(query, k, filter)

    counting = Counting()
    counting.answers.clear()
    try:
        error = late(lambda: retriever(counting, short_results="count").retrieve("leave", ANA, k=5))
        assert str(error) == "count failed"
    finally:
        counting.answers.set()


def test_a_reply_that_searches_as_it_is_read_is_bounded(store):
    class Lazy(Store):
        def search(self, query, k, filter=None):
            yield from super().search(query, k, filter)

    lazy = Lazy()
    lazy.answers.clear()
    try:
        late(lambda: retriever(lazy).retrieve("leave", ANA))
    finally:
        lazy.answers.set()


def test_late_calls_do_not_pile_up(store, monkeypatch):
    clock = [0.0]
    bounded = retriever(store, 0.01)
    bounded._calls = calls = Calls(0.01, clock=lambda: clock[0])
    store.answers.clear()
    for _ in range(MOST_LATE):
        late(lambda: bounded.retrieve("leave", ANA))
    assert store.called == MOST_LATE
    for _ in range(3):
        error = late(lambda: bounded.retrieve("leave", ANA))
        assert str(error.__cause__) == f"not called: {MOST_LATE} earlier calls to the store are still running"
    late(lambda: asyncio.run(bounded.aretrieve("leave", ANA)))
    assert store.called == MOST_LATE

    clock[0] = RETRY_AFTER  # one call may try the store, and the others still may not
    late(lambda: bounded.retrieve("leave", ANA))
    late(lambda: bounded.retrieve("leave", ANA))
    assert store.called == MOST_LATE + 1

    # The store is back, and the calls it never answered stay where they are.
    monkeypatch.setattr(store, "answers", threading.Event())
    store.answers.set()
    calls.seconds = 5
    late(lambda: bounded.retrieve("leave", ANA))
    clock[0] = 2 * RETRY_AFTER
    assert len(bounded.retrieve("leave", ANA).hits) == 3
    assert len(bounded.retrieve("leave", ANA).hits) == 3


def test_late_calls_that_end_make_room_again(store):
    bounded = retriever(store, 0.01)
    store.answers.clear()
    for _ in range(MOST_LATE):
        late(lambda: bounded.retrieve("leave", ANA))
    store.answers.set()
    ends = time.monotonic() + 10
    while bounded._calls._late and time.monotonic() < ends:
        time.sleep(0.01)
    assert not bounded._calls._late and not bounded._calls._running
    bounded._calls.seconds = 5
    assert len(bounded.retrieve("leave", ANA).hits) == 3


def test_the_stores_own_errors_are_passed_on():
    def fails():
        raise TimeoutError("the client's own")

    calls = Calls(5)
    with pytest.raises(TimeoutError, match="the client's own"):
        calls.run(fails)

    async def scenario() -> None:
        async with calls.bound():
            await to_thread(fails)

    with pytest.raises(TimeoutError, match="the client's own"):
        asyncio.run(scenario())
    assert not calls._late and not calls._running


def test_a_caller_that_goes_away_is_told_so_and_its_call_is_still_bounded(store):
    bounded = retriever(store, 0.5)
    store.answers.clear()

    async def scenario() -> None:
        task = asyncio.create_task(bounded.aretrieve("leave", ANA))
        while not store.called:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # the caller's own cancellation, not a TimeoutError
            await task

    asyncio.run(scenario())  # returns once the executor's thread is free
    assert len(bounded._calls._late) == 1

    class Interrupted:
        def result(self, timeout):
            raise KeyboardInterrupt

    left = []
    calls = Calls(1)
    calls._start = lambda call: Interrupted()
    calls._leave = left.append
    with pytest.raises(KeyboardInterrupt):
        calls.run(lambda: None)
    assert len(left) == 1


def test_no_thread_to_give_is_an_error_and_not_a_late_call(monkeypatch):
    class NoThread:
        def __init__(self, **options) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(calls_module.threading, "Thread", NoThread)
    calls = Calls(1)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        calls.run(lambda: None)
    assert not calls._running and not calls._late


def test_a_bounded_call_sees_the_callers_context():
    span = contextvars.ContextVar("span", default="none")
    span.set("request 7")
    assert Calls(5).run(span.get) == "request 7"


def test_without_a_bound_the_search_runs_where_it_did(store):
    seen = []
    search = store.search
    store.search = lambda *a: (seen.append(threading.current_thread()), search(*a))[1]
    retriever(store, None).retrieve("leave", ANA)
    assert seen == [threading.current_thread()]


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan"), True, "5"])
def test_the_bound_is_checked(seconds):
    with pytest.raises(ValueError, match="search_timeout must be None or a positive number of seconds"):
        retriever(Store(), seconds)
