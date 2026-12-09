"""Right working-tree status & commit panel (Unstaged / Staged / Summary / Description)."""
from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Input, Label, OptionList, TextArea
from textual.widgets.option_list import Option

from git_py_cli.core.models import FileChange
from git_py_cli.tui.theme import file_status_display


def _format_file_entry(change: FileChange) -> Text:
    code, style = file_status_display(change.status)
    text = Text()
    text.append(f" {code} ", style=style)
    text.append(f" {change.path}")
    return text


class StatusPanel(Vertical):
    """WIP panel with separate Unstaged/Staged lists and commit message inputs (no diff)."""

    BINDINGS = [
        ("j", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("space", "toggle_stage", "Stage/Unstage"),
        ("a", "stage_all", "Stage All"),
        ("u", "unstage_all", "Unstage All"),
        ("c", "focus_commit", "Commit Input"),
        ("m", "context_menu", "Menu"),
        ("ctrl+s", "submit_commit", "Commit"),
    ]

    class ToggleStageRequested(Message):
        """Emitted to stage an unstaged file or unstage a staged file."""

        def __init__(self, path: str, *, currently_staged: bool) -> None:
            super().__init__()
            self.path = path
            self.currently_staged = currently_staged

    class FileMenuRequested(Message):
        """Emitted when user opens context menu on a file in Unstaged or Staged list."""

        def __init__(self, path: str, *, staged: bool) -> None:
            super().__init__()
            self.path = path
            self.staged = staged

    class StageAllRequested(Message):
        """Emitted to stage all unstaged files."""

    class UnstageAllRequested(Message):
        """Emitted to unstage all staged files."""

    class CommitRequested(Message):
        """Emitted when user submits a commit message."""

        def __init__(self, summary: str, description: str) -> None:
            super().__init__()
            self.summary = summary
            self.description = description

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._unstaged: list[FileChange] = []
        self._staged: list[FileChange] = []

    def compose(self) -> ComposeResult:
        yield Label("[3] Working Tree (WIP)", classes="panel-header")
        yield Label("Unstaged Files (0)", id="unstaged-header", classes="section-header")
        yield OptionList(id="unstaged-list")
        yield Label("Staged Files (0)", id="staged-header", classes="section-header")
        yield OptionList(id="staged-list")
        with Vertical(id="commit-form"):
            yield Input(placeholder="Commit summary (required)", id="commit-summary")
            yield TextArea("", id="commit-description")
            with Horizontal(id="commit-actions"):
                yield Button("Stage All", id="stage-all-btn", variant="default")
                yield Button("Unstage All", id="unstage-all-btn", variant="default")
                yield Button("Commit", id="commit-submit-btn", variant="primary")

    def focus_panel(self) -> None:
        if self._unstaged:
            self.query_one("#unstaged-list", OptionList).focus()
        elif self._staged:
            self.query_one("#staged-list", OptionList).focus()
        else:
            self.query_one("#commit-summary", Input).focus()

    def is_editing_text(self) -> bool:
        return isinstance(self.app.focused, (Input, TextArea))

    def _active_file_list(self) -> tuple[OptionList, list[FileChange], bool] | None:
        focused = self.app.focused
        if isinstance(focused, OptionList):
            if focused.id == "unstaged-list":
                return focused, self._unstaged, False
            if focused.id == "staged-list":
                return focused, self._staged, True
        return None

    def selected_file(self) -> tuple[str, bool] | None:
        active = self._active_file_list()
        if active is None:
            return None
        opt_list, items, is_staged = active
        idx = opt_list.highlighted
        if idx is None or not 0 <= idx < len(items):
            return None
        return items[idx].path, is_staged

    def update_status(
        self,
        unstaged: list[FileChange],
        staged: list[FileChange],
    ) -> None:
        self._unstaged = list(unstaged)
        self._staged = list(staged)
        if not self.is_mounted:
            return

        self.query_one("#unstaged-header", Label).update(f"Unstaged Files ({len(self._unstaged)})")
        self.query_one("#staged-header", Label).update(f"Staged Files ({len(self._staged)})")
        self._refresh_list(self.query_one("#unstaged-list", OptionList), self._unstaged)
        self._refresh_list(self.query_one("#staged-list", OptionList), self._staged)

        self.query_one("#stage-all-btn", Button).disabled = not self._unstaged
        self.query_one("#unstage-all-btn", Button).disabled = not self._staged
        self.query_one("#commit-submit-btn", Button).disabled = not self._staged

    @staticmethod
    def _refresh_list(opt_list: OptionList, items: list[FileChange]) -> None:
        prev_idx = opt_list.highlighted
        opt_list.clear_options()
        if items:
            opt_list.add_options([Option(_format_file_entry(c)) for c in items])
            if prev_idx is not None and 0 <= prev_idx < len(items):
                opt_list.highlighted = prev_idx
            else:
                opt_list.highlighted = 0

    def clear_commit_inputs(self) -> None:
        if not self.is_mounted:
            return
        self.query_one("#commit-summary", Input).value = ""
        self.query_one("#commit-description", TextArea).load_text("")

    def commit_draft(self) -> tuple[str, str]:
        if not self.is_mounted:
            return ("", "")
        summary = self.query_one("#commit-summary", Input).value
        description = self.query_one("#commit-description", TextArea).text
        return (summary, description)

    def _emit_commit(self) -> None:
        if not self._staged:
            self.app.notify("Stage at least one file before committing.", severity="warning")
            return
        summary, description = self.commit_draft()
        self.post_message(self.CommitRequested(summary.strip(), description.strip()))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "unstaged-list":
            if 0 <= event.option_index < len(self._unstaged):
                self.post_message(
                    self.ToggleStageRequested(
                        self._unstaged[event.option_index].path,
                        currently_staged=False,
                    ),
                )
        elif event.option_list.id == "staged-list":
            if 0 <= event.option_index < len(self._staged):
                self.post_message(
                    self.ToggleStageRequested(
                        self._staged[event.option_index].path,
                        currently_staged=True,
                    ),
                )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "commit-summary":
            self._emit_commit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "stage-all-btn":
            self.post_message(self.StageAllRequested())
        elif event.button.id == "unstage-all-btn":
            self.post_message(self.UnstageAllRequested())
        elif event.button.id == "commit-submit-btn":
            self._emit_commit()

    def action_toggle_stage(self) -> None:
        if self.is_editing_text():
            return
        sel = self.selected_file()
        if sel is not None:
            path, is_staged = sel
            self.post_message(self.ToggleStageRequested(path, currently_staged=is_staged))

    def action_stage_all(self) -> None:
        if not self.is_editing_text():
            self.post_message(self.StageAllRequested())

    def action_unstage_all(self) -> None:
        if not self.is_editing_text():
            self.post_message(self.UnstageAllRequested())

    def action_focus_commit(self) -> None:
        if not self.is_editing_text():
            self.query_one("#commit-summary", Input).focus()

    def action_submit_commit(self) -> None:
        self._emit_commit()

    def action_context_menu(self) -> None:
        if self.is_editing_text():
            return
        sel = self.selected_file()
        if sel is not None:
            path, is_staged = sel
            self.post_message(self.FileMenuRequested(path, staged=is_staged))

    def action_cursor_down(self) -> None:
        active = self._active_file_list()
        if active is not None:
            active[0].action_cursor_down()

    def action_cursor_up(self) -> None:
        active = self._active_file_list()
        if active is not None:
            active[0].action_cursor_up()
