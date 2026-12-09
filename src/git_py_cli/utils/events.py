"""Lightweight pure-Python event mechanism replacing Qt ``Signal``."""
from __future__ import annotations

from collections.abc import Callable
from threading import Lock
from typing import Any


class Event:
    """Thread-safe observer list with Qt ``Signal``-like ``connect``/``disconnect``/``emit``.

    Supports optional type subscript syntax (e.g. ``Event[str]``) at runtime
    for readability while remaining variadic. Connecting another :class:`Event`
    forwards emissions directly to that event's :meth:`emit`.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._subscribers: list[Callable[..., Any]] = []

    def __class_getitem__(cls, _item: Any) -> type[Event]:
        return cls

    def connect(self, callback: Callable[..., Any] | Event) -> None:
        """Register *callback* (or another :class:`Event`) if not already connected."""
        target = self._resolve_callback(callback)
        with self._lock:
            if target not in self._subscribers:
                self._subscribers.append(target)

    def disconnect(self, callback: Callable[..., Any] | Event) -> None:
        """Unregister *callback* if connected; silently ignored otherwise."""
        target: Any = callback.emit if isinstance(callback, Event) else callback
        with self._lock:
            try:
                self._subscribers.remove(target)
            except ValueError:
                pass

    def emit(self, *args: Any, **kwargs: Any) -> None:
        """Invoke all subscribers registered at the moment of emission.

        Iterates over a snapshot tuple so callbacks may safely call
        :meth:`connect`, :meth:`disconnect`, or :meth:`clear` during emission.
        """
        with self._lock:
            snapshot = tuple(self._subscribers)
        for callback in snapshot:
            callback(*args, **kwargs)

    def clear(self) -> None:
        """Remove all registered subscribers."""
        with self._lock:
            self._subscribers.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def __repr__(self) -> str:
        return f"Event(subscribers={len(self)})"

    @staticmethod
    def _resolve_callback(callback: Callable[..., Any] | Event) -> Callable[..., Any]:
        if isinstance(callback, Event):
            return callback.emit
        if not callable(callback):
            raise TypeError(
                f"Event subscriber must be callable or Event, got {type(callback).__name__}",
            )
        return callback


__all__ = ["Event"]
