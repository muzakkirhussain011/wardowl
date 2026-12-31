"""A time bound on each call to the vector store, for `PermissionedRetriever(search_timeout=...)`.

A client's own timeout is the better bound, since it ends the call. Some clients have none, retry for
a minute or more, or wait for ever on a server that accepts a connection and never answers. `Calls`
gives the caller its answer on time whatever the client does. A synchronous call cannot be stopped
from outside, so it runs in a thread of its own and, when its time is up, is left behind there.

Two things follow from leaving calls behind, and both are handled here:

* They must not pile up. With `MOST_LATE` of them still running, further calls are refused at once,
  but for one every `RETRY_AFTER` seconds. When that one is answered in time, the store is back, and
  the calls left behind before it no longer count: some never end.
* They must not hold the event loop's default executor, which has few threads and serves the whole
  application, the permission checks included. So `to_thread`, which the backends use in place of
  `asyncio.to_thread`, runs a bounded call in a thread of its own too, at most `MOST_AT_ONCE` at a
  time, late ones included. The rest wait for one of those to end, and the wait counts against their
  bound.

The threads are daemons: one that never ends does not keep the process from exiting.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future
from contextlib import asynccontextmanager
from typing import Any, ParamSpec, TypeVar

__all__ = ["MOST_AT_ONCE", "MOST_LATE", "RETRY_AFTER", "Calls", "to_thread"]

_P = ParamSpec("_P")
_T = TypeVar("_T")

MOST_LATE = 32
MOST_AT_ONCE = 64
RETRY_AFTER = 30.0


class Calls:
    """Runs calls to one store, each for at most `seconds`; raises `TimeoutError` for a late one."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._running: set[Future[Any]] = set()
        self._late: set[Future[Any]] = set()  # those of them that nobody waits for, and that still count
        self._retry_at = 0.0
        # For asynchronous callers, who have no thread of their own to be limited by:
        self._pooled: set[Future[Any]] = set()  # those of the running ones that hold a place
        self._waiting: deque[tuple[Future[Any], Callable[[], None]]] = deque()

    def _start(self, call: Callable[[], _T], *, pooled: bool = False) -> Future[_T]:
        future: Future[_T] = Future()
        context = contextvars.copy_context()  # as asyncio.to_thread does, so traces keep their parent
        trial = False

        def run() -> None:
            try:
                value = context.run(call)
            except BaseException as exc:
                self._ended(future, answered=False)
                future.set_exception(exc)
            else:
                self._ended(future, answered=trial)
                future.set_result(value)

        with self._lock:
            trial = len(self._late) >= MOST_LATE
            if trial and self._clock() < self._retry_at:
                raise self._refusal()
            if trial:
                self._retry_at = self._clock() + RETRY_AFTER
            elif pooled and len(self._pooled) >= MOST_AT_ONCE:
                self._waiting.append((future, run))
                return future
            future.set_running_or_notify_cancel()
            self._launch(future, run, pooled)
        return future

    def _launch(self, future: Future[Any], run: Callable[[], None], pooled: bool) -> None:
        threading.Thread(target=run, name="wardowl-search", daemon=True).start()  # raises if there is none to give
        self._running.add(future)  # under the lock, which `run` takes before it ends
        if pooled:
            self._pooled.add(future)

    def _next(self) -> None:
        """Start calls that wait, if there is room now, or refuse them all if too many are late."""
        refused = len(self._late) >= MOST_LATE
        while self._waiting and (refused or len(self._pooled) < MOST_AT_ONCE):
            future, run = self._waiting.popleft()
            if not future.set_running_or_notify_cancel():
                continue  # cancelled while it waited; from here on it cannot be
            try:
                if refused:
                    raise self._refusal()
                self._launch(future, run, True)
            except Exception as exc:
                future.set_exception(exc)

    def _refusal(self) -> TimeoutError:
        return TimeoutError(f"not called: {len(self._late)} earlier calls to the store are still running")

    def _ended(self, future: Future[Any], *, answered: bool) -> None:
        with self._lock:
            self._running.discard(future)
            self._pooled.discard(future)
            if future in self._late:
                self._late.discard(future)
            elif answered:
                self._pooled -= self._late
                self._late.clear()
            self._next()

    def _leave(self, future: Future[Any]) -> None:
        with self._lock:
            if future in self._running:  # else it ended just now, or never started
                if len(self._late) < MOST_LATE:
                    self._retry_at = self._clock() + RETRY_AFTER
                self._late.add(future)
                self._next()

    def run(self, call: Callable[[], _T]) -> _T:
        """`call()`, from synchronous code."""
        future = self._start(call)
        try:
            return future.result(self.seconds)
        except TimeoutError:
            if future.done():  # it ended just now, or the error is its own
                return future.result()
            self._leave(future)
            raise TimeoutError(self._message()) from None
        except BaseException:  # the caller was interrupted
            self._leave(future)
            raise

    @asynccontextmanager
    async def bound(self) -> AsyncIterator[None]:
        """Bounds the block, and sends the `to_thread` calls made in it to threads of their own."""
        token = _bounded.set(self)
        try:
            async with asyncio.timeout(self.seconds) as limit:
                yield
        except TimeoutError:
            if limit.expired():
                raise TimeoutError(self._message()) from None
            raise
        finally:
            _bounded.reset(token)

    def _message(self) -> str:
        return f"the store did not answer within {self.seconds:g} seconds"


_bounded: contextvars.ContextVar[Calls | None] = contextvars.ContextVar("wardowl_bounded", default=None)


async def to_thread(call: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """`asyncio.to_thread`, but inside `Calls.bound` in a thread of the call's own."""
    calls = _bounded.get()
    if calls is None:
        return await asyncio.to_thread(call, *args, **kwargs)
    future = calls._start(functools.partial(call, *args, **kwargs), pooled=True)
    try:
        return await asyncio.wrap_future(future)
    except asyncio.CancelledError:
        if not future.cancel():  # it has started
            calls._leave(future)
        raise
