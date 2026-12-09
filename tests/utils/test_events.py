"""Unit tests for :mod:`git_py_cli.utils.events`."""
from __future__ import annotations

import pytest

from git_py_cli.utils.events import Event


def test_connect_and_emit_args_kwargs_and_order() -> None:
    event = Event()
    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def first(*args: object, **kwargs: object) -> None:
        calls.append(("first", args, kwargs))

    def second(*args: object, **kwargs: object) -> None:
        calls.append(("second", args, kwargs))

    event.connect(first)
    event.connect(second)
    assert len(event) == 2

    event.emit(1, "two", flag=True)
    event.emit()

    assert calls == [
        ("first", (1, "two"), {"flag": True}),
        ("second", (1, "two"), {"flag": True}),
        ("first", (), {}),
        ("second", (), {}),
    ]


def test_connect_ignores_duplicate_callback() -> None:
    event = Event()
    seen: list[str] = []

    def handler(msg: str) -> None:
        seen.append(msg)

    event.connect(handler)
    event.connect(handler)
    assert len(event) == 1

    event.emit("hello")
    assert seen == ["hello"]


def test_disconnect_and_safe_noop() -> None:
    event = Event()
    seen: list[int] = []

    def handler(value: int) -> None:
        seen.append(value)

    def never_connected(_value: int) -> None:
        raise AssertionError("should never run")

    event.disconnect(never_connected)  # safe no-op
    event.connect(handler)
    event.emit(1)
    event.disconnect(handler)
    event.disconnect(handler)  # second disconnect is a safe no-op
    event.emit(2)

    assert len(event) == 0
    assert seen == [1]


def test_clear_removes_all_subscribers() -> None:
    event = Event()
    seen: list[int] = []
    event.connect(lambda x: seen.append(x))
    event.connect(lambda x: seen.append(x * 10))
    assert len(event) == 2

    event.clear()
    assert len(event) == 0
    event.emit(5)
    assert seen == []


def test_emit_uses_snapshot_when_callbacks_mutate_subscribers() -> None:
    event = Event()
    seen: list[str] = []

    def late_handler(tag: str) -> None:
        seen.append(f"late:{tag}")

    def second(tag: str) -> None:
        seen.append(f"second:{tag}")

    def first(tag: str) -> None:
        seen.append(f"first:{tag}")
        event.disconnect(first)
        event.disconnect(second)
        event.connect(late_handler)

    event.connect(first)
    event.connect(second)

    # First emit runs the initial snapshot: (first, second), not late_handler.
    event.emit("a")
    assert seen == ["first:a", "second:a"]
    assert len(event) == 1

    # Second emit runs the updated subscribers: only (late_handler,).
    event.emit("b")
    assert seen == ["first:a", "second:a", "late:b"]


def test_connect_forwards_to_another_event() -> None:
    child = Event()
    parent = Event()
    received: list[tuple[str, int]] = []

    parent.connect(lambda text, count: received.append((text, count)))
    child.connect(parent)
    child.connect(parent)  # duplicate Event ignored
    child.connect(parent.emit)  # equivalent bound emit ignored
    assert len(child) == 1

    child.emit("err", 3)
    assert received == [("err", 3)]

    child.disconnect(parent)
    assert len(child) == 0
    child.emit("err", 4)
    assert received == [("err", 3)]


def test_subscript_syntax_returns_event_instances() -> None:
    e1 = Event[str]()
    e2 = Event[str, int]()
    e3 = Event[()]()
    assert isinstance(e1, Event)
    assert isinstance(e2, Event)
    assert isinstance(e3, Event)
    assert "subscribers=0" in repr(e1)


def test_connect_rejects_non_callable() -> None:
    event = Event()
    with pytest.raises(TypeError):
        event.connect(123)  # type: ignore[arg-type]
