"""Top banner shown whenever a Git conflict or unfinished operation is detected.

Per project rules, git-py-cli intentionally has NO built-in conflict editor:
this banner surfaces the operation and conflicting file list, advises external
resolution, and offers safe Abort.
"""
from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widgets import Button, Static


class ConflictBanner(Horizontal):
    """Notification bar with conflicting file summary and an Abort button."""

    class AbortRequested(Message):
        """Emitted when the user activates the banner's Abort button."""

    def __init__(self, **kwargs) -> None:
        super().__init__(classes="hidden", **kwargs)
        self._state: dict | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="conflict-banner-text", markup=False)
        yield Button("Abort [A]", id="conflict-abort-btn", variant="error")

    @property
    def active(self) -> bool:
        return self._state is not None

    @property
    def conflict_state(self) -> dict | None:
        return self._state

    def set_conflict_state(self, state: dict | None) -> None:
        self._state = state
        if state is None:
            self.add_class("hidden")
            if self.is_mounted:
                self.query_one("#conflict-banner-text", Static).update("")
            return

        self.remove_class("hidden")
        operation = str(state.get("operation") or "conflict")
        paths: list[str] = list(state.get("conflicting_paths") or [])
        preview = ", ".join(paths[:4])
        if len(paths) > 4:
            preview += f" (+{len(paths) - 4} more)"
        files_part = f" — {len(paths)} file(s): {preview}" if paths else ""
        msg = (
            f"CONFLICT: {operation} in progress{files_part}. "
            "Resolve externally (IDE / git) or press [A] to Abort."
        )
        if self.is_mounted:
            self.query_one("#conflict-banner-text", Static).update(msg)
            abort_btn = self.query_one("#conflict-abort-btn", Button)
            abort_btn.disabled = operation not in {"merge", "rebase", "revert"}

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "conflict-abort-btn":
            self.post_message(self.AbortRequested())
