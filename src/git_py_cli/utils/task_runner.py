"""Background task execution abstractions for ViewModels without UI coupling."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import Any, TypeVar

T = TypeVar("T")


class TaskRunner(ABC):
    """Abstract task scheduler separating serialized mutations from parallel reads."""

    @abstractmethod
    def submit_mutation(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_finally: Callable[[], Any] | None = None,
    ) -> None:
        """Schedule a mutating operation (serialized on the mutation queue)."""

    @abstractmethod
    def submit_read(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_finally: Callable[[], Any] | None = None,
    ) -> None:
        """Schedule a read-only operation (may run concurrently with other reads)."""

    @abstractmethod
    def shutdown(self) -> None:
        """Release worker threads and prevent new submissions."""


class SyncTaskRunner(TaskRunner):
    """Inline synchronous runner used by default in deterministic unit tests."""

    def submit_mutation(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_finally: Callable[[], Any] | None = None,
    ) -> None:
        self._run(fn, on_success=on_success, on_error=on_error, on_finally=on_finally)

    def submit_read(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_finally: Callable[[], Any] | None = None,
    ) -> None:
        self._run(fn, on_success=on_success, on_error=on_error, on_finally=on_finally)

    def shutdown(self) -> None:
        """No-op for synchronous runner."""

    @staticmethod
    def _run(
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None,
        on_error: Callable[[Exception], Any] | None,
        on_finally: Callable[[], Any] | None,
    ) -> None:
        try:
            result = fn()
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
        else:
            if on_success is not None:
                on_success(result)
        finally:
            if on_finally is not None:
                on_finally()


class ThreadedTaskRunner(TaskRunner):
    """Thread-pool task runner with serialized mutations and concurrent reads.

    Mutations run on a dedicated single-worker pool (``max_workers=1``) so
    libgit2/Git index operations never race with each other. Reads run on a
    separate pool so status/history queries stay responsive.

    Results and errors are delivered through ``dispatch_to_main`` when provided
    (for example Textual's ``app.call_from_thread``), or invoked directly on the
    worker thread when ``dispatch_to_main`` is ``None``.
    """

    def __init__(
        self,
        dispatch_to_main: Callable[[Callable[[], None]], None] | None = None,
        read_workers: int = 2,
    ) -> None:
        if read_workers < 1:
            raise ValueError("read_workers must be >= 1")
        self._dispatch_to_main = dispatch_to_main
        self._lock = Lock()
        self._shutdown = False
        self._mutation_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="git-mutation",
        )
        self._read_executor = ThreadPoolExecutor(
            max_workers=read_workers,
            thread_name_prefix="git-read",
        )

    def submit_mutation(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_finally: Callable[[], Any] | None = None,
    ) -> None:
        self._submit(
            self._mutation_executor,
            fn,
            on_success=on_success,
            on_error=on_error,
            on_finally=on_finally,
        )

    def submit_read(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        on_finally: Callable[[], Any] | None = None,
    ) -> None:
        self._submit(
            self._read_executor,
            fn,
            on_success=on_success,
            on_error=on_error,
            on_finally=on_finally,
        )

    def shutdown(self, *, wait: bool = True) -> None:
        """Stop accepting new tasks and shut down both thread pools."""
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        self._mutation_executor.shutdown(wait=wait)
        self._read_executor.shutdown(wait=wait)

    def __enter__(self) -> ThreadedTaskRunner:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.shutdown()

    def _submit(
        self,
        executor: ThreadPoolExecutor,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], Any] | None,
        on_error: Callable[[Exception], Any] | None,
        on_finally: Callable[[], Any] | None,
    ) -> None:
        def _worker() -> None:
            failed = False
            captured_result: Any = None
            captured_exc: Exception | None = None
            try:
                captured_result = fn()
            except Exception as exc:
                failed = True
                captured_exc = exc

            if on_success is None and on_error is None and on_finally is None:
                return

            def _deliver_callbacks() -> None:
                try:
                    if failed:
                        if on_error is not None and captured_exc is not None:
                            on_error(captured_exc)
                    else:
                        if on_success is not None:
                            on_success(captured_result)
                finally:
                    if on_finally is not None:
                        on_finally()

            self._deliver(_deliver_callbacks)

        with self._lock:
            if self._shutdown:
                return
            try:
                executor.submit(_worker)
            except RuntimeError:
                return

    def _deliver(self, callback: Callable[[], None]) -> None:
        if self._dispatch_to_main is None:
            callback()
            return
        try:
            self._dispatch_to_main(callback)
        except RuntimeError:
            # Target event loop / app has already stopped; ignore late delivery.
            return


__all__ = ["SyncTaskRunner", "TaskRunner", "ThreadedTaskRunner"]
