"""Remote management modal (list, add, remove Git remotes)."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from git_py_cli.core.models import RemoteInfo


class RemoteModal(ModalScreen[tuple[str, str, str] | None]):
    """Modal for listing, adding, and removing Git remotes.

    Returns ``("add", name, url)``, ``("remove", name, "")``, or ``None``.
    """

    BINDINGS = [
        ("escape", "close", "Close"),
    ]

    def __init__(self, remotes: list[RemoteInfo]) -> None:
        super().__init__()
        self._remotes = list(remotes)

    def compose(self) -> ComposeResult:
        options = [Option(f"{r.name}  →  {r.url}", id=r.name) for r in self._remotes]
        with Vertical(classes="modal-box remote-modal"):
            yield Label("Manage Remotes", classes="modal-title")
            if not options:
                yield Static("No remotes configured.", classes="modal-subtitle")
            yield OptionList(*options, id="remotes-list")
            yield Label("Add Remote", classes="field-label")
            with Horizontal(classes="inline-row"):
                yield Input(placeholder="Name (e.g. origin)", id="remote-name-input")
                yield Input(placeholder="URL (https://... or git@...)", id="remote-url-input")
                yield Button("Add", id="remote-add-btn", variant="primary")
            yield Static("", id="remote-error", classes="modal-error")
            with Horizontal(classes="modal-buttons"):
                yield Button(
                    "Remove Selected",
                    id="remote-remove-btn",
                    variant="error",
                    disabled=not self._remotes,
                )
                yield Button("Close", id="remote-close-btn", variant="default")

    def on_mount(self) -> None:
        if self._remotes:
            opt = self.query_one("#remotes-list", OptionList)
            opt.highlighted = 0
            opt.focus()
        else:
            self.query_one("#remote-name-input", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        err = self.query_one("#remote-error", Static)
        if event.button.id == "remote-add-btn":
            name = self.query_one("#remote-name-input", Input).value.strip()
            url = self.query_one("#remote-url-input", Input).value.strip()
            if not name or not url:
                err.update("Both remote name and URL are required.")
                return
            self.dismiss(("add", name, url))
        elif event.button.id == "remote-remove-btn":
            opt = self.query_one("#remotes-list", OptionList)
            if opt.highlighted is None or opt.option_count == 0:
                err.update("Select a remote to remove.")
                return
            selected = opt.get_option_at_index(opt.highlighted)
            if selected.id:
                self.dismiss(("remove", selected.id, ""))
        else:
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)
