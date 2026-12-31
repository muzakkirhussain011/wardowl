"""A time bound on each call to the vector store, for `PermissionedRetriever(search_timeout=...)`.

A client's own timeout is the better bound, since it ends the call. Some clients have none, retry for
a minute or more, or wait for ever on a server that accepts a connection and never answers. `Calls`
gives the caller its answer on time whatever the client does. A synchronous call cannot be stopped
from outside, so it runs in a thread of its own and, when its time is up, is left behind there. An
asynchronous one runs in a task of its own, which is cancelled then, and left behind too: some clients
wait for the server once more before they give in.

Two things follow from leaving calls behind, and both are handled here:

* They must not pile up. With `MOST_LATE` of them still running, further calls are refused at once,
  but for one every `RETRY_AFTER` seconds. When that one is answered in time, the store is back, and
  the calls left behind before it no longer count: some never end.
* They must not hold the event loop's default executor, which has few threads and serves the whole
  application, the permission checks included. So `to_thread`, which the backends use in place of
  `asyncio.to_thread`, runs a bounded call in a thread of its own too, at most `MOST_AT_ONCE` at a
  time, late ones included. The rest wait for one of those to end, and the wait counts against their
  bound.

The threads are daemons: one that never ends does not keep the process from exiting. One that has
finished its call waits `IDLE_FOR` seconds for the next, because starting a thread takes longer than
some searches, and because clients may keep a connection for each thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import os
import threading
import time
import weakref
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from queue import Empty, SimpleQueue
from typing import Any, ParamSpec, TypeAlias, TypeVar

__all__ = ["IDLE_FOR", "MOST_AT_ONCE", "MOST_LATE", "RETRY_AFTER", "Calls", "to_thread"]

_P = ParamSpec("_P")
_T = TypeVar("_T")

MOST_LATE = 32
MOST_AT_ONCE = 64
RETRY_AFTER = 30.0
IDLE_FOR = 10.0

_Inbox: TypeAlias = "SimpleQueue[Callable[[Any], None]]"  # where a thread is given its next call
_everyone: weakref.WeakSet[Calls] = weakref.WeakSet()


class Calls:
    """Runs calls to one store, each for at most `seconds`; raises `TimeoutError` for a late one."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self._clock = clock
        self._reset()
        _everyone.add(self)

    def _reset(self) -> None:
        self._lock = threading.Lock()
        self._idle: list[_Inbox] = []  # of the threads without a call, the last to finish at the end
        self._running: set[Future[Any] | asyncio.Task[Any]] = set()
        self._late: set[Future[Any] | asyncio.Task[Any]] = set()  # those that nobody waits for, and that still count
        self._retry_at = 0.0
        # For asynchronous callers, who have no thread of their own to be limited by:
        self._placed: set[Future[Any]] = set()  # those of the threads' calls that hold a place
        self._waiting: deque[tuple[Future[Any], Callable[[_Inbox], None]]] = deque()

    def _admit(self) -> bool:
        """Under the lock, before each call. True for a trial; raises if the call must not be made."""
        trial = len(self._late) >= MOST_LATE
        if trial:
            if self._clock() < self._retry_at:
                raise self._refusal()
            self._retry_at = self._clock() + RETRY_AFTER
        return trial

    def _answered(self) -> None:
        """A trial was answered in time: the store is back."""
        with self._lock:
            self._placed -= self._late
            self._late.clear()
            self._next()

    def _started(self, call: Callable[[], _T], *, placed: bool = False, wait: bool = False) -> Future[_T]:
        """Under the lock: has a thread make the call, at once or, with `wait`, when there is a place."""
        future: Future[_T] = Future()
        context = contextvars.copy_context()  # as asyncio.to_thread does, so traces keep their parent

        def run(inbox: _Inbox) -> None:
            try:
                value = context.run(call)
            except BaseException as exc:
                self._ended(future, inbox)
                future.set_exception(exc)
            else:
                self._ended(future, inbox)
                future.set_result(value)

        if wait and len(self._placed) >= MOST_AT_ONCE:
            self._waiting.append((future, run))
        else:
            future.set_running_or_notify_cancel()
            self._launch(future, run, placed)
        return future

    def _launch(self, future: Future[Any], run: Callable[[_Inbox], None], placed: bool) -> None:
        if self._idle:
            self._idle.pop().put(run)
        else:
            inbox: _Inbox = SimpleQueue()
            inbox.put(run)
            # Raises if there is no thread to give:
            threading.Thread(target=self._work, args=(inbox,), name="wardowl-search", daemon=True).start()
        self._running.add(future)  # under the lock, which `run` takes before it ends
        if placed:
            self._placed.add(future)

    def _work(self, inbox: _Inbox) -> None:
        while True:
            try:
                run = inbox.get(timeout=IDLE_FOR)
            except Empty:
                with self._lock:
                    if inbox in self._idle:
                        self._idle.remove(inbox)
                        return
                continue  # it was given a call just now
            run(inbox)
            del run  # and with it the call, its answer and the caller's context

    def _next(self) -> None:
        """Start calls that wait, if there is room now, or refuse them all if too many are late."""
        refused = len(self._late) >= MOST_LATE
        while self._waiting and (refused or len(self._placed) < MOST_AT_ONCE):
            future, run = self._waiting.popleft()
            if not future.set_running_or_notify_cancel():
                continue  # cancelled while it waited; from here on it cannot be
            try:
                if refused:
                    raise self._refusal()
                self._launch(future, run, placed=True)
            except Exception as exc:
                future.set_exception(exc)

    def _refusal(self) -> TimeoutError:
        return TimeoutError(f"not called: {len(self._late)} earlier calls to the store are still running")

    def _ended(self, future: Future[Any], inbox: _Inbox) -> None:
        with self._lock:
            self._idle.append(inbox)  # from here on it may be given another call, and gets to it next
            for kept in (self._running, self._placed, self._late):
                kept.discard(future)
            self._next()

    def _task_ended(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._running.discard(task)
            self._late.discard(task)
        if not task.cancelled():
            task.exception()  # or asyncio reports that nobody asked for it

    def _leave(self, call: Future[Any] | asyncio.Task[Any]) -> None:
        with self._lock:
            if call in self._running:  # else it ended just now, or never started
                if len(self._late) < MOST_LATE:
                    self._retry_at = self._clock() + RETRY_AFTER
                self._late.add(call)
                self._next()

    def run(self, call: Callable[[], _T]) -> _T:
        """`call()`, from synchronous code."""
        with self._lock:
            trial = self._admit()
            future = self._started(call)
        try:
            value = future.result(self.seconds)
        except TimeoutError:
            if not future.done():
                self._leave(future)
                raise TimeoutError(self._message()) from None
            value = future.result()  # it ended just now, or the error is its own
        except BaseException:  # the caller was interrupted
            self._leave(future)
            raise
        if trial:
            self._answered()
        return value

    async def arun(self, call: Callable[[], Awaitable[_T]]) -> _T:
        """`await call()`, from asynchronous code. `to_thread` calls made in it get threads of their own."""

        async def made() -> _T:
            return await call()

        with self._lock:
            trial = self._admit()
        token = _inside.set((self, trial))
        try:
            task = asyncio.create_task(made())  # with a copy of this context
        finally:
            _inside.reset(token)
        with self._lock:
            self._running.add(task)
        task.add_done_callback(self._task_ended)
        try:
            # Not asyncio.timeout: that waits until the call has let itself be cancelled.
            await asyncio.wait({task}, timeout=self.seconds)
        finally:
            if not task.done():
                task.cancel()
                self._leave(task)
        if not task.done():
            raise TimeoutError(self._message())
        value = task.result()
        if trial:
            self._answered()
        return value

    def _message(self) -> str:
        return f"the store did not answer within {self.seconds:g} seconds"


_inside: contextvars.ContextVar[tuple[Calls, bool] | None] = contextvars.ContextVar("wardowl_inside", default=None)


def _after_fork() -> None:
    """A forked process has none of its parent's threads, and no use for its locks."""
    for calls in list(_everyone):
        calls._reset()


if hasattr(os, "register_at_fork"):  # not on Windows, which has no fork
    os.register_at_fork(after_in_child=_after_fork)


async def to_thread(call: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """`asyncio.to_thread`, but inside `Calls.arun` in a thread of the call's own."""
    inside = _inside.get()
    if inside is None:
        return await asyncio.to_thread(call, *args, **kwargs)
    calls, trial = inside
    with calls._lock:
        future = calls._started(functools.partial(call, *args, **kwargs), placed=True, wait=not trial)
    try:
        return await asyncio.wrap_future(future)
    except asyncio.CancelledError:
        if not future.cancel():  # it has started
            calls._leave(future)
        raise
