"""Bounded thread-pool async task runner with latest-wins keys and lifecycle guards."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib

logger = logging.getLogger(__name__)

_SHARED_EXECUTOR: ThreadPoolExecutor | None = None
_EXECUTOR_LOCK = threading.Lock()


def get_shared_executor() -> ThreadPoolExecutor:
    """Return the process-wide bounded background worker pool."""
    global _SHARED_EXECUTOR
    if _SHARED_EXECUTOR is None:
        with _EXECUTOR_LOCK:
            if _SHARED_EXECUTOR is None:
                _SHARED_EXECUTOR = ThreadPoolExecutor(
                    max_workers=8,
                    thread_name_prefix="hiroba-worker",
                )
    return _SHARED_EXECUTOR


class TaskHandle:
    """Cancellation handle for an in-flight async task."""

    def __init__(self, key: str | None = None, generation: int = 0) -> None:
        self.key = key
        self.generation = generation
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()


class AsyncTaskRunner:
    """Run blocking work on a bounded pool and dispatch callbacks safely on the GTK main thread.

    Supports:
    - Keyed latest-wins semantics (`key="lookup"`): superseded tasks automatically skip callbacks.
    - Lifecycle guards (`is_alive=lambda: not self._destroyed`): callbacks never touch destroyed widgets.
    - Compatibility with custom synchronous test runners passed via `UIServices.run_async`.
    """

    def __init__(
        self,
        *,
        is_alive: Callable[[], bool] | None = None,
        run_async_getter: Callable[[], Callable[..., Any] | None] | None = None,
    ) -> None:
        self._is_alive = is_alive
        self._run_async_getter = run_async_getter
        self._lock = threading.Lock()
        self._generations: dict[str, int] = {}
        self._active_handles: dict[str, TaskHandle] = {}

    def invalidate(self, key: str) -> None:
        """Invalidate any in-flight task under ``key`` so stale results are discarded."""
        with self._lock:
            self._generations[key] = self._generations.get(key, 0) + 1
            prev = self._active_handles.pop(key, None)
        if prev is not None:
            prev.cancel()

    def invalidate_all(self) -> None:
        """Invalidate and cancel all tracked keyed tasks."""
        with self._lock:
            for k in list(self._generations.keys()):
                self._generations[k] += 1
            handles = list(self._active_handles.values())
            self._active_handles.clear()
        for h in handles:
            h.cancel()

    def _is_current(self, handle: TaskHandle) -> bool:
        if handle.is_cancelled:
            return False
        if self._is_alive is not None:
            try:
                if not self._is_alive():
                    return False
            except Exception:
                return False
        if handle.key is not None:
            with self._lock:
                if self._generations.get(handle.key, 0) != handle.generation:
                    return False
        return True

    def submit(
        self,
        work: Callable[..., Any],
        on_success: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        *,
        key: str | None = None,
        on_discard: Callable[[], None] | None = None,
        pass_handle: bool = False,
    ) -> TaskHandle:
        """Schedule ``work`` and deliver ``on_success`` / ``on_error`` only if still current & alive."""
        prev_handle: TaskHandle | None = None
        if key is not None:
            with self._lock:
                gen = self._generations.get(key, 0) + 1
                self._generations[key] = gen
                prev_handle = self._active_handles.get(key)
                handle = TaskHandle(key=key, generation=gen)
                self._active_handles[key] = handle
        else:
            handle = TaskHandle(key=None, generation=0)
        if prev_handle is not None:
            prev_handle.cancel()

        def _invoke_work() -> Any:
            return work(handle) if pass_handle else work()

        def _alive() -> bool:
            if self._is_alive is None:
                return True
            try:
                return bool(self._is_alive())
            except Exception:
                return False

        def _guarded_success(result: Any) -> None:
            if not _alive():
                return
            if not self._is_current(handle):
                if on_discard is not None:
                    on_discard()
                return
            if on_success is not None:
                on_success(result)

        def _guarded_error(exc: Exception) -> None:
            if not _alive():
                return
            if not self._is_current(handle):
                if on_discard is not None:
                    on_discard()
                return
            if on_error is not None:
                on_error(exc)
            else:
                logger.warning("Unhandled async task error (key=%s): %s", key, exc)

        custom_runner = self._run_async_getter() if self._run_async_getter is not None else None
        if custom_runner is not None:
            custom_runner(_invoke_work if pass_handle else work, _guarded_success, _guarded_error)
            return handle

        def _worker() -> None:
            try:
                result = _invoke_work()
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(lambda e=exc: (_guarded_error(e), False)[1])
                return
            GLib.idle_add(lambda r=result: (_guarded_success(r), False)[1])

        get_shared_executor().submit(_worker)
        return handle
