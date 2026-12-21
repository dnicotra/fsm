"""The worker thread of a hosted machine.

Every blocking call of one machine (its synchronous callbacks, readers and writers) runs in
one thread, in submission order, so calls to one instrument never overlap (decision D6).

Unlike a ``ThreadPoolExecutor`` the thread keeps its queue where a running call can reach
it: a callback waiting in :meth:`WorkerThread.wait` (``fsm_sleep()``) runs the calls
queued meanwhile — the machine's parameter reads above all — inside its wait, in the same
thread. A long blocking ramp therefore does not freeze the machine's readings, and the
rules that watch them keep working (decision D17).
"""

from __future__ import annotations

import collections
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any, TypeVar

__all__ = ["WorkerThread"]

R = TypeVar("R")


class WorkerThread:
    """One thread that runs submitted calls one at a time, in order."""

    def __init__(self, name: str) -> None:
        """
        Args:
            name: Thread name (shown in logs and debuggers).
        """
        self.name = name
        self.ident: int | None = None
        """Thread id once started (``None`` before the first call)."""
        self.depth = 0
        """Calls running right now (more than one when calls run inside a wait)."""
        self._jobs: collections.deque[tuple[Callable[[], Any], Future[Any]]] = collections.deque()
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._closed = False

    @property
    def busy(self) -> bool:
        """Whether a call is running."""
        return self.depth > 0

    def on_thread(self) -> bool:
        """Whether the caller runs in this worker thread."""
        return threading.get_ident() == self.ident

    def submit(self, fn: Callable[[], R]) -> Future[R]:
        """Queue ``fn()``; its result or exception goes to the returned future.

        Args:
            fn: The call to run, without arguments (use ``functools.partial`` for them).
        """
        future: Future[R] = Future()
        with self._cond:
            if self._closed:
                raise RuntimeError(f"{self.name}: worker thread shut down")
            self._jobs.append((fn, future))
            if self._thread is None:
                # daemon: a driver call that never returns must not keep the process alive
                self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
                self._thread.start()
            self._cond.notify_all()
        return future

    def wait(self, seconds: float, stop: threading.Event | None = None) -> bool:
        """In the worker thread: wait ``seconds``, running the calls queued meanwhile.

        Returns ``True`` as soon as ``stop`` is set (checked before each queued call), else
        ``False`` once the time is up. Called outside the worker thread it just waits.

        Args:
            seconds: How long to wait.
            stop: Event that ends the wait early when set.
        """
        if not self.on_thread():
            if stop is None:
                time.sleep(seconds)
                return False
            return stop.wait(seconds)
        deadline = time.monotonic() + seconds
        while True:
            if stop is not None and stop.is_set():
                return True
            with self._cond:
                job = self._jobs.popleft() if self._jobs else None
                if job is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
                    continue
            self._run(*job)

    def wake(self) -> None:
        """Wake a call waiting in :meth:`wait` so that it checks its ``stop`` flag."""
        with self._cond:
            self._cond.notify_all()

    def shutdown(self) -> None:
        """Stop taking calls; queued calls are cancelled, a running one is abandoned."""
        with self._cond:
            self._closed = True
            jobs, self._jobs = list(self._jobs), collections.deque()
            self._cond.notify_all()
        for _, future in jobs:
            future.cancel()

    def _loop(self) -> None:
        self.ident = threading.get_ident()
        while True:
            with self._cond:
                while not self._jobs and not self._closed:
                    self._cond.wait()
                if not self._jobs:
                    return
                fn, future = self._jobs.popleft()
            self._run(fn, future)

    def _run(self, fn: Callable[[], Any], future: Future[Any]) -> None:
        if not future.set_running_or_notify_cancel():
            return
        self.depth += 1
        try:
            result = fn()
        except BaseException as err:  # handed to whoever awaits the future
            future.set_exception(err)
        else:
            future.set_result(result)
        finally:
            self.depth -= 1
