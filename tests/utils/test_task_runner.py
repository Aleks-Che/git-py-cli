"""Unit tests for :mod:`git_py_cli.utils.task_runner`."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable

import pytest

from git_py_cli.utils.task_runner import SyncTaskRunner, TaskRunner, ThreadedTaskRunner


def test_sync_runner_success_order() -> None:
    runner: TaskRunner = SyncTaskRunner()
    trace: list[object] = []

    runner.submit_mutation(
        lambda: 42,
        on_success=lambda val: trace.append(("success", val)),
        on_error=lambda exc: trace.append(("error", exc)),
        on_finally=lambda: trace.append("finally"),
    )
    runner.submit_read(
        lambda: "ok",
        on_success=lambda val: trace.append(("read", val)),
        on_finally=lambda: trace.append("read_finally"),
    )
    runner.shutdown()

    assert trace == [
        ("success", 42),
        "finally",
        ("read", "ok"),
        "read_finally",
    ]


def test_sync_runner_error_and_finally() -> None:
    runner = SyncTaskRunner()
    trace: list[object] = []

    def boom() -> int:
        raise ValueError("broken")

    runner.submit_mutation(
        boom,
        on_success=lambda val: trace.append(("success", val)),
        on_error=lambda exc: trace.append(("error", type(exc).__name__, str(exc))),
        on_finally=lambda: trace.append("finally"),
    )
    assert trace == [("error", "ValueError", "broken"), "finally"]


def test_sync_runner_on_success_exception_not_routed_to_on_error_but_runs_finally() -> None:
    runner = SyncTaskRunner()
    trace: list[str] = []

    def bad_success(_val: int) -> None:
        trace.append("success")
        raise RuntimeError("callback bug")

    with pytest.raises(RuntimeError, match="callback bug"):
        runner.submit_read(
            lambda: 1,
            on_success=bad_success,
            on_error=lambda _exc: trace.append("error"),
            on_finally=lambda: trace.append("finally"),
        )
    assert trace == ["success", "finally"]


def test_sync_runner_with_no_callbacks() -> None:
    runner = SyncTaskRunner()
    ran: list[bool] = []
    runner.submit_mutation(lambda: ran.append(True))
    runner.submit_read(lambda: (_ for _ in ()).throw(RuntimeError("ignored")))
    assert ran == [True]


def test_threaded_runner_rejects_invalid_read_workers() -> None:
    with pytest.raises(ValueError, match="read_workers"):
        ThreadedTaskRunner(read_workers=0)


def test_threaded_runner_serializes_mutations_fifo() -> None:
    lock = threading.Lock()
    active = 0
    max_active = 0
    order: list[int] = []
    thread_names: list[str] = []

    def make_mutation(idx: int) -> Callable[[], int]:
        def _work() -> int:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                thread_names.append(threading.current_thread().name)
            time.sleep(0.015)
            with lock:
                order.append(idx)
                active -= 1
            return idx

        return _work

    results: list[int] = []
    with ThreadedTaskRunner() as runner:
        for i in range(5):
            runner.submit_mutation(make_mutation(i), on_success=results.append)

    assert max_active == 1
    assert order == [0, 1, 2, 3, 4]
    assert results == [0, 1, 2, 3, 4]
    assert all(name.startswith("git-mutation") for name in thread_names)


def test_threaded_runner_executes_reads_concurrently_and_separately_from_mutations() -> None:
    read_barrier = threading.Barrier(2, timeout=5)
    mutation_started = threading.Event()
    release_mutation = threading.Event()
    read_done = threading.Event()
    read_threads: list[str] = []
    results: list[str] = []

    def slow_mutation() -> str:
        mutation_started.set()
        assert release_mutation.wait(timeout=5)
        return "mutated"

    def parallel_read(label: str) -> Callable[[], str]:
        def _work() -> str:
            read_threads.append(threading.current_thread().name)
            read_barrier.wait()
            return label

        return _work

    completed_reads = 0
    count_lock = threading.Lock()

    def on_read_finally() -> None:
        nonlocal completed_reads
        with count_lock:
            completed_reads += 1
            if completed_reads == 2:
                read_done.set()

    runner = ThreadedTaskRunner(read_workers=2)
    try:
        runner.submit_mutation(slow_mutation, on_success=results.append)
        assert mutation_started.wait(timeout=5)

        # Both reads run concurrently while the mutation thread is still blocked.
        runner.submit_read(
            parallel_read("r1"),
            on_success=results.append,
            on_finally=on_read_finally,
        )
        runner.submit_read(
            parallel_read("r2"),
            on_success=results.append,
            on_finally=on_read_finally,
        )
        assert read_done.wait(timeout=5)
        release_mutation.set()
    finally:
        runner.shutdown()

    assert "mutated" in results
    assert set(results) == {"r1", "r2", "mutated"}
    assert all(name.startswith("git-read") for name in read_threads)


def test_threaded_runner_dispatches_success_error_and_finally_to_main() -> None:
    dispatched: list[Callable[[], None]] = []
    events: list[object] = []

    def fake_dispatch(cb: Callable[[], None]) -> None:
        dispatched.append(cb)

    with ThreadedTaskRunner(dispatch_to_main=fake_dispatch) as runner:
        runner.submit_mutation(
            lambda: "value",
            on_success=lambda val: events.append(("ok", val)),
            on_finally=lambda: events.append("ok_finally"),
        )
        runner.submit_read(
            lambda: (_ for _ in ()).throw(KeyError("missing")),
            on_error=lambda exc: events.append(("err", type(exc).__name__)),
            on_finally=lambda: events.append("err_finally"),
        )

    # Callbacks were queued via dispatch_to_main, not executed directly on workers.
    assert events == []
    assert len(dispatched) == 2

    for cb in dispatched:
        cb()

    assert ("ok", "value") in events
    assert "ok_finally" in events
    assert ("err", "KeyError") in events
    assert "err_finally" in events
    assert events.index(("ok", "value")) < events.index("ok_finally")
    assert events.index(("err", "KeyError")) < events.index("err_finally")


def test_threaded_runner_handles_dispatch_runtime_error_gracefully() -> None:
    def closed_app_dispatch(_cb: Callable[[], None]) -> None:
        raise RuntimeError("App is not running")

    with ThreadedTaskRunner(dispatch_to_main=closed_app_dispatch) as runner:
        runner.submit_read(lambda: 123, on_success=lambda _v: None)


def test_threaded_runner_ignores_submissions_after_shutdown_and_is_idempotent() -> None:
    ran: list[str] = []
    runner = ThreadedTaskRunner()
    runner.shutdown()
    runner.shutdown()  # second shutdown must be a no-op

    runner.submit_mutation(
        lambda: ran.append("mut"),
        on_success=lambda _v: ran.append("mut_ok"),
        on_finally=lambda: ran.append("mut_fin"),
    )
    runner.submit_read(
        lambda: ran.append("read"),
        on_success=lambda _v: ran.append("read_ok"),
        on_finally=lambda: ran.append("read_fin"),
    )

    assert ran == []
