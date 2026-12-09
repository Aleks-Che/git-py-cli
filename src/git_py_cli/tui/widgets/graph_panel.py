"""Center commit-graph panel with search bar, pagination, and Unicode/ASCII rendering."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from git_py_cli.tui.graph_renderer import render_graph_row


class GraphPanel(Vertical):
    """Displays the coloured commit graph, search bar, and history pagination."""

    BINDINGS = [
        ("j", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("m", "context_menu", "Menu"),
        ("/", "open_search", "Search"),
        ("n", "next_match", "Next Match"),
        ("N", "prev_match", "Prev Match"),
        ("L", "load_more", "Load More"),
        ("escape", "close_search", "Close Search"),
    ]

    class CommitHighlighted(Message):
        """Emitted when cursor moves onto a commit / WIP / stash row."""

        def __init__(self, sha: str, row: dict) -> None:
            super().__init__()
            self.sha = sha
            self.row = row

    class CommitActivated(Message):
        """Emitted on Enter on a graph row."""

        def __init__(self, sha: str, row: dict) -> None:
            super().__init__()
            self.sha = sha
            self.row = row

    class CommitMenuRequested(Message):
        """Emitted when user triggers context menu on the highlighted graph row."""

        def __init__(self, sha: str, row: dict) -> None:
            super().__init__()
            self.sha = sha
            self.row = row

    class SearchRequested(Message):
        """Emitted when user submits or clears a commit search query."""

        def __init__(self, query: str) -> None:
            super().__init__()
            self.query = query

    class RevealCommitRequested(Message):
        """Emitted when search jumps to a commit outside the loaded history window."""

        def __init__(self, sha: str) -> None:
            super().__init__()
            self.sha = sha

    class LoadMoreRequested(Message):
        """Emitted when user asks to load the next page of commit history."""

    def __init__(
        self,
        *,
        ascii_mode: bool = False,
        light_theme: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._ascii_mode = ascii_mode
        self._light_theme = light_theme
        self._rows: list[dict] = []
        self._sha_to_index: dict[str, int] = {}
        self._head_sha: str | None = None
        self._head_branch: str | None = None
        self._truncated_count: int = 0
        self._search_matches: list[str] = []
        self._search_cursor: int = -1

    def compose(self) -> ComposeResult:
        yield Label("[2] Commit Graph", classes="panel-header")
        with Horizontal(id="graph-search-bar", classes="hidden"):
            yield Input(placeholder="Search SHA, message, author… (Enter)", id="graph-search-input")
            yield Static("", id="graph-search-status")
        yield OptionList(id="graph-list")
        yield Static("", id="graph-footer-status")

    def focus_panel(self) -> None:
        self.query_one("#graph-list", OptionList).focus()

    def set_render_options(self, *, ascii_mode: bool, light_theme: bool) -> None:
        changed = (self._ascii_mode != ascii_mode) or (self._light_theme != light_theme)
        self._ascii_mode = ascii_mode
        self._light_theme = light_theme
        if changed and self.is_mounted:
            self._rebuild_list()

    def current_row(self) -> dict | None:
        if not self.is_mounted:
            return None
        opt_list = self.query_one("#graph-list", OptionList)
        idx = opt_list.highlighted
        if idx is None or not 0 <= idx < len(self._rows):
            return None
        return self._rows[idx]

    def current_sha(self) -> str | None:
        row = self.current_row()
        if row is None:
            return None
        return self._row_sha(row)

    @staticmethod
    def _row_sha(row: dict) -> str:
        commit = row.get("commit")
        if isinstance(commit, dict) and commit.get("sha"):
            return str(commit["sha"])
        if commit is not None and hasattr(commit, "sha"):
            return str(commit.sha)
        return str(row.get("sha", ""))

    def update_graph(
        self,
        rows: list[dict],
        *,
        head_sha: str | None = None,
        head_branch: str | None = None,
        truncated_count: int = 0,
    ) -> None:
        self._rows = list(rows)
        self._head_sha = head_sha
        self._head_branch = head_branch
        self._truncated_count = max(0, int(truncated_count))
        self._sha_to_index = {self._row_sha(row): idx for idx, row in enumerate(self._rows)}
        if not self.is_mounted:
            return
        self._rebuild_list()

    def _rebuild_list(self) -> None:
        opt_list = self.query_one("#graph-list", OptionList)
        prev_sha = self.current_sha()
        max_cells = max((len(row.get("cells") or []) for row in self._rows), default=0)
        graph_width_lanes = max(1, (max_cells + 1) // 2) if max_cells else 0

        options = [
            Option(
                render_graph_row(
                    row,
                    head_sha=self._head_sha,
                    head_branch=self._head_branch,
                    ascii_mode=self._ascii_mode,
                    light_theme=self._light_theme,
                    graph_width_lanes=graph_width_lanes,
                ),
            )
            for row in self._rows
        ]

        with opt_list.prevent(OptionList.OptionHighlighted):
            opt_list.clear_options()
            if options:
                opt_list.add_options(options)
                target_idx = 0
                if prev_sha and prev_sha in self._sha_to_index:
                    target_idx = self._sha_to_index[prev_sha]
                opt_list.highlighted = target_idx

        self._update_footer()

    def _update_footer(self) -> None:
        footer = self.query_one("#graph-footer-status", Static)
        shown = len(self._rows)
        if shown == 0:
            footer.update("No commits to display.")
        elif self._truncated_count > 0:
            total = shown + self._truncated_count
            footer.update(f"Showing {shown} of ~{total} rows — press L to load more")
        else:
            footer.update(f"{shown} row(s)")

    def scroll_to_sha(self, sha: str) -> bool:
        idx = self._sha_to_index.get(sha)
        if idx is None or not self.is_mounted:
            return False
        opt_list = self.query_one("#graph-list", OptionList)
        opt_list.highlighted = idx
        opt_list.scroll_to_highlight()
        return True

    def set_search_results(self, matches: list[str]) -> None:
        self._search_matches = list(matches)
        self._search_cursor = 0 if self._search_matches else -1
        self._update_search_status()
        if self._search_matches:
            self._jump_to_search_match()

    def _update_search_status(self) -> None:
        if not self.is_mounted:
            return
        status = self.query_one("#graph-search-status", Static)
        if not self._search_matches:
            query = self.query_one("#graph-search-input", Input).value.strip()
            status.update("0 matches" if query else "")
        else:
            status.update(f"{self._search_cursor + 1}/{len(self._search_matches)}")

    def _jump_to_search_match(self) -> None:
        if not (0 <= self._search_cursor < len(self._search_matches)):
            return
        target = self._search_matches[self._search_cursor]
        if not self.scroll_to_sha(target):
            self.post_message(self.RevealCommitRequested(target))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id != "graph-list":
            return
        idx = event.option_index
        if 0 <= idx < len(self._rows):
            row = self._rows[idx]
            self.post_message(self.CommitHighlighted(self._row_sha(row), row))
            if self._truncated_count > 0 and idx >= len(self._rows) - 2:
                self.post_message(self.LoadMoreRequested())

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "graph-list":
            return
        idx = event.option_index
        if 0 <= idx < len(self._rows):
            row = self._rows[idx]
            self.post_message(self.CommitActivated(self._row_sha(row), row))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "graph-search-input":
            self.post_message(self.SearchRequested(event.value.strip()))
            self.focus_panel()

    def action_open_search(self) -> None:
        bar = self.query_one("#graph-search-bar", Horizontal)
        bar.remove_class("hidden")
        inp = self.query_one("#graph-search-input", Input)
        inp.focus()

    def action_close_search(self) -> None:
        bar = self.query_one("#graph-search-bar", Horizontal)
        if not bar.has_class("hidden"):
            bar.add_class("hidden")
            self.query_one("#graph-search-input", Input).value = ""
            self._search_matches = []
            self._search_cursor = -1
            self._update_search_status()
            self.post_message(self.SearchRequested(""))
            self.focus_panel()

    def action_next_match(self) -> None:
        if not self._search_matches:
            return
        self._search_cursor = (self._search_cursor + 1) % len(self._search_matches)
        self._update_search_status()
        self._jump_to_search_match()

    def action_prev_match(self) -> None:
        if not self._search_matches:
            return
        self._search_cursor = (self._search_cursor - 1) % len(self._search_matches)
        self._update_search_status()
        self._jump_to_search_match()

    def action_load_more(self) -> None:
        if self._truncated_count > 0:
            self.post_message(self.LoadMoreRequested())

    def action_cursor_down(self) -> None:
        if not isinstance(self.app.focused, Input):
            self.query_one("#graph-list", OptionList).action_cursor_down()

    def action_cursor_up(self) -> None:
        if not isinstance(self.app.focused, Input):
            self.query_one("#graph-list", OptionList).action_cursor_up()

    def action_context_menu(self) -> None:
        if isinstance(self.app.focused, Input):
            return
        row = self.current_row()
        if row is not None:
            self.post_message(self.CommitMenuRequested(self._row_sha(row), row))
