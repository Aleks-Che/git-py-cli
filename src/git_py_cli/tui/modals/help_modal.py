"""Keyboard shortcuts help modal."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

_HELP_TEXT = """\
[bold]Navigation & Layout[/bold]
  1 / 2 / 3        Focus References / Commit Graph / Status-Commit panel
  Tab / Shift+Tab  Cycle focus across widgets
  [ / ]            Toggle Left (References) / Right (Status-Commit) panel
  j / k / Up / Dn  Move cursor down / up
  Enter            Primary action (checkout branch / select commit)
  m                Context action menu for highlighted item
  r                Refresh repository state
  ?                Toggle this help screen
  q                Quit git-py-cli

[bold]Working Tree & Commits (Status Panel)[/bold]
  Space            Stage / Unstage selected file
  a / u            Stage All / Unstage All
  c                Focus commit Summary input
  Ctrl+S / Ctrl+Enter  Create commit from staged files

[bold]Graph, Branches & Tags[/bold]
  /                Search commits (SHA, message, author)
  n / N            Next / Previous search match
  L                Load more commits (next history page)
  b                Create branch (from HEAD or selected commit)
  t                Create tag on selected commit / branch

[bold]Remotes, Stash & Conflicts[/bold]
  f / p / P        Fetch / Pull / Push
  R                Manage remotes (list / add / remove)
  s / S            Stash Push / Stash Pop
  A                Abort active conflict operation (merge / rebase / revert)

[bold]Undo / Redo, Repository & Settings[/bold]
  Ctrl+Z / Ctrl+Y  Undo / Redo last Git command (outside text inputs)
  H                Action history (Undo/Redo stack)
  o                Open / Recent / Init / Clone repository
  ,                Settings (Author, SSH keys, TUI options)
"""


class HelpModal(ModalScreen[None]):
    """Read-only modal displaying keybindings reference."""

    BINDINGS = [
        ("escape", "close", "Close"),
        ("q", "close", "Close"),
        ("?", "close", "Close"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box help-modal"):
            yield Label("git-py-cli — Keyboard Shortcuts", classes="modal-title")
            with VerticalScroll(classes="help-scroll"):
                yield Static(_HELP_TEXT)
            yield Button("Close", id="close-help-btn", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#close-help-btn", Button).focus()

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)
