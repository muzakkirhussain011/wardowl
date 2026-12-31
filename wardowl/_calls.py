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
  application. So `to_thread`, which the backends use in place of `asyncio.to_thread`, gives a bounded
  call one of the executor's threads only until its time is up: that thread waits for the call's own.
  How many calls run at once is still the executor's to decide.

The threads are daemons: one that never ends does not keep the process from exiting.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future
from contextlib import asynccontextmanager
from typing import Any, ParamSpec, TypeVar

__all__ = ["MOST_LATE", "RETRY_AFTER", "Calls", "to_thread"]

_P = ParamSpec("_P")
_T = TypeVar("_T")

MOST_LATE = 32
RETRY_AFTER = 30.0


class Calls:
    """Runs calls to one store, each for at most `seconds`; raises `TimeoutError` for a late one."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._running: set[Future[Any]] = set()
        self._late: set[Future[Any]] = set()  # those of them left behind, that still count
        self._retry_at = 0.0

    def _start(self, call: Callable[[], _T]) -> Future[_T]:
        future: Future[_T] = Future()
        with self._lock:
            trial = len(self._late) >= MOST_LATE
            if trial and self._clock() < self._retry_at:
                raise TimeoutError(f"not called: {len(self._late)} earlier calls to the store are still running")
            if trial:
                self._retry_at = self._clock() + RETRY_AFTER
            self._running.add(future)
        context = contextvars.copy_context()  # as asyncio.to_thread does, so traces keep their parent

        def run() -> None:
            try:
                value = context.run(call)
            except BaseException as exc:
                self._ended(future, answered=False)
                future.set_exception(exc)
            else:
                self._ended(future, answered=trial)
                future.set_result(value)

        try:
            threading.Thread(target=run, name="wardowl-search", daemon=True).start()
        except BaseException:  # the system has no thread to give
            self._ended(future, answered=False)
            raise
        return future

    def _ended(self, future: Future[Any], *, answered: bool) -> None:
        with self._lock:
            self._running.discard(future)
            if future in self._late:
                self._late.discard(future)
            elif answered:
                self._late.clear()

    def _leave(self, future: Future[Any]) -> None:
        with self._lock:
            if future in self._running:  # else it ended just now
                if len(self._late) < MOST_LATE:
                    self._retry_at = self._clock() + RETRY_AFTER
                self._late.add(future)

    def run(self, call: Callable[[], _T], deadline: float | None = None) -> _T:
        """`call()`, from synchronous code, for `seconds` or until `deadline` (of `time.monotonic`)."""
        seconds = self.seconds if deadline is None else max(0.0, deadline - time.monotonic())
        future = self._start(call)
        try:
            return future.result(seconds)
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
        """Bounds the block, and each `to_thread` call made in it."""
        token = _bounded.set((self, time.monotonic() + self.seconds))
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


_bounded: contextvars.ContextVar[tuple[Calls, float] | None] = contextvars.ContextVar("wardowl_bounded", default=None)


async def to_thread(call: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """`asyncio.to_thread`, but a call made inside `Calls.bound` holds the thread only until its deadline."""
    bounded = _bounded.get()
    if bounded is None:
        return await asyncio.to_thread(call, *args, **kwargs)
    calls, deadline = bounded
    return await asyncio.to_thread(calls.run, functools.partial(call, *args, **kwargs), deadline)
