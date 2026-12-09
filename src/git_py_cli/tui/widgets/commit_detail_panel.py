"""Right commit-detail panel: commit metadata and touched file list (strictly NO diff)."""
from __future__ import annotations

import time

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option

from git_py_cli.core.models import CommitInfo, FileChange
from git_py_cli.tui.theme import file_status_display


def _format_commit_time(epoch: int) -> str:
    if not epoch:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


class CommitDetailPanel(Vertical):
    """Displays metadata and changed file paths/statuses for the selected commit (no diff)."""

    class BackToWipRequested(Message):
        """Emitted when user wants to return the right pane to WIP / Status mode."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._commit: CommitInfo | None = None
        self._files: list[FileChange] = []

    def compose(self) -> ComposeResult:
        yield Label("[3] Commit Details", classes="panel-header")
        yield Static("Select a commit in the graph.", id="commit-detail-meta")
        yield Label("Changed Files (0)", id="commit-files-header", classes="section-header")
        yield OptionList(id="commit-detail-files")
        yield Button("Back to Working Tree", id="back-to-wip-btn", variant="default")

    def focus_panel(self) -> None:
        self.query_one("#commit-detail-files", OptionList).focus()

    def show_commit(
        self,
        commit: CommitInfo | None,
        files: list[FileChange] | None = None,
        *,
        refs: list[str] | None = None,
    ) -> None:
        self._commit = commit
        self._files = list(files or [])
        if not self.is_mounted:
            return

        meta = self.query_one("#commit-detail-meta", Static)
        files_header = self.query_one("#commit-files-header", Label)
        files_list = self.query_one("#commit-detail-files", OptionList)
        files_list.clear_options()

        if commit is None:
            meta.update("Select a commit in the graph.")
            files_header.update("Changed Files (0)")
            return

        info = Text()
        info.append("SHA: ", style="bold dim")
        info.append(f"{commit.short_sha} ", style="bold yellow")
        info.append(f"({commit.sha[:12]})\n", style="dim")
        info.append("Author: ", style="bold dim")
        info.append(f"{commit.author_name} <{commit.author_email}>\n")
        if commit.author_time:
            info.append("Date: ", style="bold dim")
            info.append(f"{_format_commit_time(commit.author_time)}\n")
        if commit.parents:
            parents = ", ".join(p[:7] for p in commit.parents)
            info.append("Parents: ", style="bold dim")
            info.append(f"{parents}\n", style="dim")
        if refs:
            info.append("Refs: ", style="bold dim")
            info.append(", ".join(refs) + "\n", style="bold cyan")
        info.append("\n")
        info.append(commit.message.strip() or "(no message)")
        meta.update(info)

        files_header.update(f"Changed Files ({len(self._files)})")
        if self._files:
            opts = []
            for change in self._files:
                code, style = file_status_display(change.status)
                row = Text()
                row.append(f" {code} ", style=style)
                row.append(f" {change.path}")
                opts.append(Option(row))
            files_list.add_options(opts)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "back-to-wip-btn":
            self.post_message(self.BackToWipRequested())
