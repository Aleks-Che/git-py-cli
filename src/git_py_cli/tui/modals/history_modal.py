"""Action history modal showing the CommandProcessor Undo/Redo stacks."""
from __future__ import annotations

import time

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return "--:--:--"
    return time.strftime("%H:%M:%S", time.localtime(ts))


class HistoryModal(ModalScreen[str | None]):
    """Displays executed and undone commands, returning ``'undo'``, ``'redo'``, or ``None``."""

    BINDINGS = [
        ("escape", "close", "Close"),
        ("q", "close", "Close"),
    ]

    def __init__(
        self,
        undo_entries: list[tuple[str, float | None]],
        redo_entries: list[tuple[str, float | None]],
    ) -> None:
        super().__init__()
        self._undo_entries = list(undo_entries)
        self._redo_entries = list(redo_entries)

    def compose(self) -> ComposeResult:
        options: list[Option] = []
        for name, ts in reversed(self._redo_entries):
            options.append(Option(f"[dim][REDO] {_format_ts(ts)}  {name}[/dim]"))
        for idx, (name, ts) in enumerate(reversed(self._undo_entries)):
            marker = "▶" if idx == 0 else " "
            options.append(Option(f"{marker} [UNDO] {_format_ts(ts)}  {name}"))

        with Vertical(classes="modal-box history-modal"):
            yield Label("Action History (Session Undo/Redo)", classes="modal-title")
            if not options:
                yield Static("No commands recorded in this session.", classes="modal-subtitle")
            yield OptionList(*options, id="history-list")
            with Horizontal(classes="modal-buttons"):
                yield Button(
                    "Undo [Ctrl+Z]",
                    id="history-undo-btn",
                    variant="primary",
                    disabled=not self._undo_entries,
                )
                yield Button(
                    "Redo [Ctrl+Y]",
                    id="history-redo-btn",
                    variant="default",
                    disabled=not self._redo_entries,
                )
                yield Button("Close", id="history-close-btn", variant="default")

    def on_mount(self) -> None:
        self.query_one("#history-close-btn", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "history-undo-btn":
            self.dismiss("undo")
        elif event.button.id == "history-redo-btn":
            self.dismiss("redo")
        else:
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)
