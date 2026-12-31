"""`PermissionedRetriever(search_timeout=...)`: a store that never answers cannot hold its caller."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gc
import os
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from queue import Empty, SimpleQueue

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


class LazyStore(Store):
    """Searches only as its reply is read."""

    def search(self, query, k, filter=None):
        yield from super().search(query, k, filter)


class AsyncStore(Store):
    async def asearch(self, query, k, filter=None):
        await asyncio.sleep(0 if self.answers.is_set() else 30)
        return self.memory.search(query, k, filter)


class StubbornStore(Store):
    """Its client will not be cancelled: it waits for the server's answer once more, as some do."""

    async def asearch(self, query, k, filter=None):
        self.called += 1
        while not self.answers.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.01)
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


@pytest.mark.parametrize("kind", [Store, LazyStore, ThreadedStore, AsyncStore])
def test_an_async_search_that_is_late_raises_and_leaves_the_loops_own_threads_free(kind):
    store = kind()
    bounded = retriever(store)

    async def scenario() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        store.answers.clear()
        with pytest.raises(SearchError) as caught:
            await bounded.aretrieve("leave", ANA)
        assert isinstance(caught.value.__cause__, TimeoutError)
        # The late call runs on in a thread of its own; an async one is cancelled, and ends.
        await asyncio.sleep(0.05)
        assert len(bounded._calls._late) == (0 if kind is AsyncStore else 1)
        store.answers.set()
        assert len((await bounded.aretrieve("leave", ANA)).hits) == 3

    try:
        asyncio.run(asyncio.wait_for(scenario(), 20))
    finally:
        store.answers.set()


def test_counts_and_fused_searches_are_bounded_too(store):
    memory = InMemoryBackend(DOCS)
    fused = retriever(RankFusion(memory, store))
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


def test_a_reply_that_searches_as_it_is_read_is_bounded():
    lazy = LazyStore()
    lazy.answers.clear()
    try:
        late(lambda: retriever(lazy).retrieve("leave", ANA))
    finally:
        lazy.answers.set()


def test_an_async_reply_is_read_off_the_event_loop_without_a_bound_too():
    readers = []

    class Lazy(LazyStore):
        def search(self, query, k, filter=None):
            readers.append(threading.current_thread())
            yield from super().search(query, k, filter)

    assert len(asyncio.run(retriever(Lazy(), None).aretrieve("leave", ANA)).hits) == 3
    assert readers and threading.current_thread() not in readers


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
        await calls.arun(lambda: to_thread(fails))

    with pytest.raises(TimeoutError, match="the client's own"):
        asyncio.run(scenario())
    assert not calls._late and not calls._running


@pytest.mark.parametrize("kind", [Store, ThreadedStore])
def test_searches_do_not_hold_the_threads_that_permission_checks_need(kind):
    """With one executor thread, a search that held it would make the next check wait for the whole bound."""
    store = kind()
    bounded = retriever(store, 0.5)

    async def scenario() -> float:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        started = time.monotonic()
        found = await asyncio.gather(*(bounded.aretrieve("leave", ANA) for _ in range(20)), return_exceptions=True)
        assert all(isinstance(e, SearchError) for e in found)
        return time.monotonic() - started

    store.answers.clear()
    try:
        assert asyncio.run(scenario()) < 0.95
        assert store.called == 20
    finally:
        store.answers.set()


def test_async_searches_run_at_most_so_many_at_once_and_the_rest_wait(monkeypatch):
    monkeypatch.setattr(calls_module, "MOST_AT_ONCE", 2)
    lock, now_running, most = threading.Lock(), [0], [0]

    def search(i: int) -> int:
        with lock:
            now_running[0] += 1
            most[0] = max(most[0], now_running[0])
        time.sleep(0.01)
        with lock:
            now_running[0] -= 1
        return i

    calls = Calls(10)

    async def one(i: int) -> int:
        return await calls.arun(lambda: to_thread(search, i))

    async def scenario() -> list[int]:
        return await asyncio.gather(*(one(i) for i in range(12)))

    assert asyncio.run(scenario()) == list(range(12))
    assert most[0] == 2
    assert not calls._running and not calls._placed and not calls._waiting


def test_a_search_whose_time_ran_out_while_it_waited_never_starts(monkeypatch):
    monkeypatch.setattr(calls_module, "MOST_AT_ONCE", 2)
    store = Store()
    bounded = retriever(store, 0.3)
    store.answers.clear()

    async def scenario() -> list:
        async def later():
            await asyncio.sleep(0.1)  # still waiting when the first two are late, which keep their places
            return await bounded.aretrieve("leave", ANA)

        first = [bounded.aretrieve("leave", ANA) for _ in range(5)]
        return await asyncio.gather(*first, later(), return_exceptions=True)

    try:
        found = asyncio.run(scenario())
        assert all(isinstance(e, SearchError) for e in found)
        assert len(bounded._calls._running) == 2
    finally:
        store.answers.set()
    until = time.monotonic() + 5
    while bounded._calls._running and time.monotonic() < until:
        time.sleep(0.01)
    assert store.called == 2
    assert not bounded._calls._placed and not bounded._calls._waiting


def test_late_calls_give_their_places_back_once_the_store_answers_again(monkeypatch):
    monkeypatch.setattr(calls_module, "MOST_AT_ONCE", 1)
    monkeypatch.setattr(calls_module, "MOST_LATE", 1)
    now, answers = [0.0], threading.Event()
    calls = Calls(0.05, clock=lambda: now[0])

    async def scenario() -> None:
        with pytest.raises(TimeoutError, match="did not answer"):
            await calls.arun(lambda: to_thread(answers.wait, 30))
        await asyncio.sleep(0.05)
        with pytest.raises(TimeoutError, match="not called"):
            await calls.arun(lambda: to_thread(int))
        now[0], calls.seconds = RETRY_AFTER, 5
        assert await calls.arun(lambda: to_thread(int)) == 0  # the trial needs no place
        assert await calls.arun(lambda: to_thread(int)) == 0
        await asyncio.sleep(0.05)
        assert not calls._late and not calls._placed and len(calls._running) == 1

    try:
        asyncio.run(scenario())
    finally:
        answers.set()


def started(calls: Calls, call) -> Future:
    with calls._lock:
        return calls._started(call, placed=True, wait=True)


def test_calls_that_wait_are_refused_once_too_many_are_late(monkeypatch):
    monkeypatch.setattr(calls_module, "MOST_AT_ONCE", 1)
    monkeypatch.setattr(calls_module, "MOST_LATE", 1)
    calls, answers = Calls(5), threading.Event()
    running, waiting, cancelled = started(calls, lambda: answers.wait(30)), started(calls, int), started(calls, int)
    assert cancelled.cancel()
    calls._leave(running)
    with pytest.raises(TimeoutError, match="not called: 1 earlier calls"):
        waiting.result(5)
    assert not calls._waiting
    answers.set()


def test_a_client_that_will_not_be_cancelled_cannot_hold_its_caller(monkeypatch):
    monkeypatch.setattr(calls_module, "MOST_LATE", 2)
    store, reported = StubbornStore(), []
    bounded = retriever(store)

    async def scenario() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: reported.append(context))
        store.answers.clear()
        for _ in range(2):
            started = time.monotonic()
            with pytest.raises(SearchError) as caught:
                await bounded.aretrieve("leave", ANA)
            assert time.monotonic() - started < 5
            assert str(caught.value.__cause__) == "the store did not answer within 0.05 seconds"
        assert len(bounded._calls._late) == 2  # both still wait
        with pytest.raises(SearchError) as caught:
            await bounded.aretrieve("leave", ANA)
        assert str(caught.value.__cause__) == "not called: 2 earlier calls to the store are still running"
        assert store.called == 2

        store.answers.set()
        await asyncio.sleep(0.1)
        assert not bounded._calls._late and not bounded._calls._running
        bounded._calls.seconds = 5
        assert len((await bounded.aretrieve("leave", ANA)).hits) == 3

    try:
        asyncio.run(scenario())
    finally:
        store.answers.set()
    gc.collect()
    assert reported == []


def test_what_a_search_left_behind_raises_later_is_not_reported_as_forgotten():
    reported = []

    class Fails(StubbornStore):
        async def asearch(self, query, k, filter=None):
            await super().asearch(query, k, filter)
            raise RuntimeError("too late to matter")

    store = Fails()
    bounded = retriever(store)

    async def scenario() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: reported.append(context))
        store.answers.clear()
        with pytest.raises(SearchError):
            await bounded.aretrieve("leave", ANA)
        store.answers.set()
        await asyncio.sleep(0.1)
        gc.collect()

    asyncio.run(scenario())
    assert reported == [] and not bounded._calls._running


@pytest.mark.parametrize("kind", [Store, ThreadedStore, StubbornStore])
def test_a_caller_that_goes_away_is_told_so_and_leaves_its_call_behind(kind):
    store = kind()
    bounded = retriever(store, 20)
    store.answers.clear()

    async def scenario() -> None:
        task = asyncio.create_task(bounded.aretrieve("leave", ANA))
        while not store.called:
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):  # the caller's own cancellation, not a TimeoutError
            await task
        await asyncio.sleep(0.05)
        assert len(bounded._calls._late) == 1
        store.answers.set()

    try:
        asyncio.run(scenario())
    finally:
        store.answers.set()

    class Interrupted:
        def result(self, timeout):
            raise KeyboardInterrupt

    left = []
    calls = Calls(1)
    calls._started = lambda call: Interrupted()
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

    monkeypatch.setattr(calls_module, "MOST_AT_ONCE", 0)
    waiting = started(calls, int)
    monkeypatch.setattr(calls_module, "MOST_AT_ONCE", 1)
    calls._next()  # as when another call ends
    with pytest.raises(RuntimeError, match="can't start new thread"):
        waiting.result(5)
    assert not calls._running and not calls._placed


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


def test_a_thread_serves_one_search_after_another_and_ends_when_there_are_none(monkeypatch):
    monkeypatch.setattr(calls_module, "IDLE_FOR", 0.05)
    calls = Calls(10)
    threads = {calls.run(threading.current_thread) for _ in range(20)}
    assert len(threads) == 1
    (thread,) = threads
    thread.join(5)
    assert not thread.is_alive() and not calls._idle
    assert calls.run(threading.current_thread) is not thread


def test_a_call_given_to_a_thread_that_was_about_to_end_is_made(monkeypatch):
    calls = Calls(10)

    class Inbox(SimpleQueue):
        waited = False

        def get(self, block=True, timeout=None):
            if timeout is not None and not self.waited:
                self.waited = True
                raise Empty  # its time is up, and just then it is given a call: it is not in `_idle`
            return super().get(block, timeout)

    inbox, done = Inbox(), Future()
    inbox.put(lambda given: (calls._idle.append(given), done.set_result(given)))
    threading.Thread(target=calls._work, args=(inbox,), daemon=True).start()
    assert done.result(5) is inbox


def test_a_call_and_its_answer_are_not_kept_by_the_thread_that_waits_for_the_next():
    class Answer:
        pass

    calls = Calls(10)
    answer = weakref.ref(calls.run(Answer))
    until = time.monotonic() + 5
    while answer() is not None and time.monotonic() < until:
        gc.collect()
        time.sleep(0.01)
    assert answer() is None and len(calls._idle) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="there is no fork on Windows")
@pytest.mark.filterwarnings("ignore:.*multi-threaded.*:DeprecationWarning")
def test_a_forked_process_does_not_wait_for_its_parents_threads():
    calls, answers = Calls(10), threading.Event()
    calls._leave(started(calls, lambda: answers.wait(30)))
    assert calls.run(lambda: 1) == 1
    assert len(calls._idle) == len(calls._late) == 1
    pid = os.fork()
    if pid == 0:
        try:
            fresh = not calls._idle and not calls._late and not calls._placed and not calls._running
            os._exit(0 if fresh and calls.run(lambda: 2) == 2 else 1)
        finally:
            os._exit(2)
    answers.set()
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
