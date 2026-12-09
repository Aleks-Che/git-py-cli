"""Keyboard-driven context action menu modal (replaces GUI right-click & drag/drop)."""
from __future__ import annotations

from dataclasses import dataclass

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList
from textual.widgets.option_list import Option


@dataclass(frozen=True)
class ActionMenuItem:
    """Single selectable entry in :class:`ActionMenuModal`."""

    action_id: str
    label: str
    hint: str = ""
    destructive: bool = False
    disabled: bool = False


class ActionMenuModal(ModalScreen[str | None]):
    """Modal action menu returning the selected ``action_id`` or ``None``."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("q", "cancel", "Cancel"),
        ("j", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
    ]

    def __init__(self, title: str, items: list[ActionMenuItem]) -> None:
        super().__init__()
        self._title = title
        self._items = items

    def compose(self) -> ComposeResult:
        options = []
        for item in self._items:
            text = f"{item.label}  [{item.hint}]" if item.hint else item.label
            if item.destructive:
                text = f"[red]{text}[/red]"
            options.append(Option(text, id=item.action_id, disabled=item.disabled))
        with Vertical(classes="modal-box action-menu-modal"):
            yield Label(self._title, classes="modal-title")
            yield OptionList(*options, id="action-menu-list")

    def on_mount(self) -> None:
        option_list = self.query_one("#action-menu-list", OptionList)
        option_list.focus()
        if option_list.option_count > 0:
            option_list.highlighted = 0

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cursor_down(self) -> None:
        self.query_one("#action-menu-list", OptionList).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#action-menu-list", OptionList).action_cursor_up()

    def action_cancel(self) -> None:
        self.dismiss(None)
