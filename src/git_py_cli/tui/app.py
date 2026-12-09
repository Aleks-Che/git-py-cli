"""Root Textual TUI application wiring MainViewModel to passive panels and modals."""
from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.css.query import NoMatches
from textual.events import Resize
from textual.timer import Timer
from textual.widgets import ContentSwitcher, Footer, Input, TextArea

from git_py_cli.core.models import BranchInfo, CommitInfo, FileChange, RemoteInfo, StashInfo
from git_py_cli.tui.modals.action_menu import ActionMenuItem, ActionMenuModal
from git_py_cli.tui.modals.confirm_modal import ConfirmModal
from git_py_cli.tui.modals.help_modal import HelpModal
from git_py_cli.tui.modals.history_modal import HistoryModal
from git_py_cli.tui.modals.input_modal import InputFieldSpec, InputModal
from git_py_cli.tui.modals.remote_modal import RemoteModal
from git_py_cli.tui.modals.repo_modal import RepoModal, RepoModalResult
from git_py_cli.tui.modals.settings_modal import SettingsModal
from git_py_cli.tui.widgets.commit_detail_panel import CommitDetailPanel
from git_py_cli.tui.widgets.conflict_banner import ConflictBanner
from git_py_cli.tui.widgets.graph_panel import GraphPanel
from git_py_cli.tui.widgets.header_bar import HeaderBar
from git_py_cli.tui.widgets.references_panel import ReferencesPanel, RefSelection
from git_py_cli.tui.widgets.status_panel import StatusPanel
from git_py_cli.utils.config import (
    default_config_path,
    load_config,
    load_graph_charset,
    load_theme,
)
from git_py_cli.utils.task_runner import SyncTaskRunner, TaskRunner, ThreadedTaskRunner
from git_py_cli.viewmodels.graph_viewmodel import WIP_SHA
from git_py_cli.viewmodels.main_viewmodel import MainViewModel

_NARROW_BREAKPOINT = 110


class GitPyCliApp(App[None]):
    """Interactive terminal (TUI) Git client."""

    TITLE = "git-py-cli"
    CSS_PATH = "styles.tcss"

    BINDINGS = [
        Binding("1", "focus_references", "Refs", show=True),
        Binding("2", "focus_graph", "Graph", show=True),
        Binding("3", "focus_right", "Status", show=True),
        Binding("[", "toggle_left_panel", "Toggle Left", show=False),
        Binding("]", "toggle_right_panel", "Toggle Right", show=False),
        Binding("o", "open_repo_modal", "Repo", show=True),
        Binding("f", "fetch_changes", "Fetch", show=True),
        Binding("p", "pull_changes", "Pull", show=True),
        Binding("P", "push_changes", "Push", show=True),
        Binding("R", "open_remote_modal", "Remotes", show=False),
        Binding("b", "create_branch_prompt", "Branch", show=True),
        Binding("t", "create_tag_prompt", "Tag", show=False),
        Binding("s", "stash_push_menu", "Stash", show=True),
        Binding("S", "stash_pop_top", "Stash Pop", show=False),
        Binding("A", "abort_conflict", "Abort", show=False),
        Binding("r", "refresh_repo", "Refresh", show=False),
        Binding("ctrl+z", "undo_command", "Undo", show=True),
        Binding("ctrl+y", "redo_command", "Redo", show=False),
        Binding("H", "open_history_modal", "History", show=False),
        Binding("comma", "open_settings_modal", "Settings", show=True),
        Binding("?", "open_help_modal", "Help", show=True),
        Binding("q", "request_quit", "Quit", show=True),
    ]

    def __init__(
        self,
        repo_path: str | Path | None = None,
        *,
        config_path: str | Path | None = None,
        ascii_graph: bool = False,
        sync_tasks: bool = False,
        auto_discover: bool = True,
    ) -> None:
        super().__init__()
        self._initial_repo_path = str(repo_path) if repo_path is not None else None
        self._config_path = Path(config_path) if config_path is not None else default_config_path()
        self._cli_ascii_graph = bool(ascii_graph)
        self._auto_discover = bool(auto_discover)
        self._main_thread_id: int | None = None
        self._worktree_timer: Timer | None = None
        self._auto_fetch_timer: Timer | None = None

        cfg = load_config(self._config_path)
        self._theme_name = load_theme(cfg)
        self._ascii_mode = self._cli_ascii_graph or (load_graph_charset(cfg) == "ascii")

        runner: TaskRunner = (
            SyncTaskRunner()
            if sync_tasks
            else ThreadedTaskRunner(dispatch_to_main=self._dispatch_to_main)
        )
        self.vm = MainViewModel(config_path=self._config_path, task_runner=runner)
        self._connect_viewmodel_events()

    # ----- composition & lifecycle -------------------------------------

    def compose(self) -> ComposeResult:
        yield HeaderBar(id="header-bar")
        yield ConflictBanner(id="conflict-banner")
        with Horizontal(id="workspace"):
            yield ReferencesPanel(id="references-panel")
            yield GraphPanel(
                ascii_mode=self._ascii_mode,
                light_theme=(self._theme_name == "textual-light"),
                id="graph-panel",
            )
            with ContentSwitcher(initial="status-panel", id="right-pane"):
                yield StatusPanel(id="status-panel")
                yield CommitDetailPanel(id="commit-detail-panel")
        yield Footer()

    def on_mount(self) -> None:
        self._main_thread_id = threading.get_ident()
        self._apply_theme_and_charset()
        self._update_responsive_layout(self.size.width)
        self._configure_timers()
        self._open_initial_repository()
        self.query_one("#graph-panel", GraphPanel).focus_panel()

    def on_unmount(self) -> None:
        if self._worktree_timer is not None:
            self._worktree_timer.stop()
        if self._auto_fetch_timer is not None:
            self._auto_fetch_timer.stop()
        self.vm.shutdown()

    def on_resize(self, event: Resize) -> None:
        self._update_responsive_layout(event.size.width)

    def _update_responsive_layout(self, width: int) -> None:
        if width < _NARROW_BREAKPOINT:
            self.screen.add_class("narrow")
        else:
            self.screen.remove_class("narrow")

    def _dispatch_to_main(self, callback: Callable[[], None]) -> None:
        if threading.get_ident() == self._main_thread_id:
            callback()
            return
        try:
            self.call_from_thread(callback)
        except RuntimeError:
            # App already exiting — drop late worker callback safely.
            pass

    def _apply_theme_and_charset(self) -> None:
        try:
            self.theme = self._theme_name
        except Exception:
            pass
        if self.is_mounted:
            self.query_one("#graph-panel", GraphPanel).set_render_options(
                ascii_mode=self._ascii_mode,
                light_theme=(self._theme_name == "textual-light"),
            )

    def _configure_timers(self) -> None:
        if self._worktree_timer is not None:
            self._worktree_timer.stop()
            self._worktree_timer = None
        if self._auto_fetch_timer is not None:
            self._auto_fetch_timer.stop()
            self._auto_fetch_timer = None

        cfg = load_config(self._config_path)
        refresh_sec = max(0.1, cfg["worktree_refresh_interval_ms"] / 1000.0)
        self._worktree_timer = self.set_interval(refresh_sec, self.vm.refresh_worktree)

        if cfg["auto_fetch_enabled"] and cfg["auto_fetch_interval_ms"] > 0:
            fetch_sec = max(1.0, cfg["auto_fetch_interval_ms"] / 1000.0)
            self._auto_fetch_timer = self.set_interval(
                fetch_sec,
                lambda: self.vm.fetch_changes(silent=True),
            )

    def _open_initial_repository(self) -> None:
        if self._initial_repo_path:
            if self.vm.discover_and_open(self._initial_repo_path):
                return
            self.action_open_repo_modal()
            return
        if self._auto_discover and self.vm.discover_and_open():
            return
        cfg = load_config(self._config_path)
        active = cfg.get("active_repo")
        if active and Path(active).exists() and self.vm.open_repository(active):
            return
        self._update_header()

    # ----- ViewModel event wiring --------------------------------------

    def _connect_viewmodel_events(self) -> None:
        self.vm.repository_changed.connect(self._on_repository_changed)
        self.vm.error_occurred.connect(self._on_error)
        self.vm.status_message.connect(self._on_status_message)
        self.vm.conflict_state_changed.connect(self._on_conflict_state_changed)
        self.vm.busy_changed.connect(self._on_busy_changed)
        self.vm.busy_label_changed.connect(self._on_busy_label_changed)
        self.vm.commit_detail_ready.connect(self._on_commit_detail_ready)

        self.vm.branch_panel_view_model().references_changed.connect(self._on_references_changed)
        self.vm.commit_panel_view_model().file_changes_changed.connect(self._on_status_changed)
        self.vm.graph_view_model().graph_updated.connect(self._on_graph_updated)
        self.vm.graph_view_model().search_results_changed.connect(self._on_search_results)
        self.vm.graph_view_model().commit_revealed.connect(self._on_commit_revealed)

    def _on_repository_changed(self, _path: str | None) -> None:
        if not self.is_mounted:
            return
        self._update_header()
        self.query_one("#status-panel", StatusPanel).clear_commit_inputs()
        self.query_one("#right-pane", ContentSwitcher).current = "status-panel"

    def _on_error(self, message: str) -> None:
        if self.is_mounted:
            self.notify(message, severity="error", timeout=6)

    def _on_status_message(self, message: str) -> None:
        if self.is_mounted:
            self.notify(message, severity="information", timeout=3)

    def _on_conflict_state_changed(self, state: dict | None) -> None:
        if self.is_mounted:
            self.query_one("#conflict-banner", ConflictBanner).set_conflict_state(state)

    def _on_busy_changed(self, _busy: bool) -> None:
        if self.is_mounted:
            self._update_header()

    def _on_busy_label_changed(self, _label: str) -> None:
        if self.is_mounted:
            self._update_header()

    def _on_references_changed(self) -> None:
        if not self.is_mounted:
            return
        bvm = self.vm.branch_panel_view_model()
        gvm = self.vm.graph_view_model()
        self.query_one("#references-panel", ReferencesPanel).update_references(
            local_branches=bvm.local_branches(),
            remote_branches=bvm.remote_branches(),
            tags=bvm.tags(),
            stashes=bvm.stash_list(),
            remotes=bvm.remotes(),
            branch_worktrees=gvm.branch_worktrees(),
        )
        self._update_header()

    def _on_status_changed(self) -> None:
        if not self.is_mounted:
            return
        cvm = self.vm.commit_panel_view_model()
        self.query_one("#status-panel", StatusPanel).update_status(
            cvm.unstaged_files(),
            cvm.staged_files_detailed(),
        )

    def _on_graph_updated(self, rows: list[dict]) -> None:
        if not self.is_mounted:
            return
        gvm = self.vm.graph_view_model()
        self.query_one("#graph-panel", GraphPanel).update_graph(
            rows,
            head_sha=gvm.head_sha(),
            head_branch=gvm.head_branch(),
            truncated_count=gvm.truncated_count(),
        )
        self._update_header()

    def _on_search_results(self, matches: list[str]) -> None:
        if self.is_mounted:
            self.query_one("#graph-panel", GraphPanel).set_search_results(matches)

    def _on_commit_revealed(self, sha: str) -> None:
        if self.is_mounted:
            self.query_one("#graph-panel", GraphPanel).scroll_to_sha(sha)

    def _on_commit_detail_ready(
        self, sha: str, commit: CommitInfo | None, files: list[FileChange],
    ) -> None:
        if not self.is_mounted or sha != self.vm.selected_commit_sha():
            return
        refs: list[str] = []
        row = self.query_one("#graph-panel", GraphPanel).current_row()
        if row is not None:
            for br in row.get("branch_refs") or []:
                name = br.name if hasattr(br, "name") else br.get("name")
                if name:
                    refs.append(str(name))
            for tag in row.get("tags") or []:
                refs.append(f"tag:{tag}")
        self.query_one("#commit-detail-panel", CommitDetailPanel).show_commit(
            commit, files, refs=refs,
        )

    def _update_header(self) -> None:
        if not self.is_mounted:
            return
        mgr = self.vm.repository_manager()
        repo_name = Path(mgr.path).name if (mgr is not None and mgr.path) else None
        bvm = self.vm.branch_panel_view_model()
        branch_name = bvm.current_branch_name()
        ahead: int | None = None
        behind: int | None = None
        for b in bvm.local_branches():
            if b.is_head:
                ahead = b.ahead
                behind = b.behind
                break
        if branch_name is None and mgr is not None and mgr.is_open:
            head_sha = self.vm.graph_view_model().head_sha()
            if head_sha:
                branch_name = f"detached@{head_sha[:7]}"
        self.query_one("#header-bar", HeaderBar).update_state(
            repo_name=repo_name,
            branch=branch_name,
            ahead=ahead,
            behind=behind,
            busy=self.vm.is_busy(),
            status_text=self.vm.busy_label(),
        )

    # ----- Helpers -----------------------------------------------------

    def _is_text_input_focused(self) -> bool:
        return isinstance(self.focused, (Input, TextArea))

    def _default_remote_name(self) -> str:
        remotes = self.vm.list_remotes()
        if any(r.name == "origin" for r in remotes):
            return "origin"
        return remotes[0].name if remotes else "origin"

    # ----- Global actions / keybindings --------------------------------

    def action_focus_references(self) -> None:
        if self._is_text_input_focused():
            return
        panel = self.query_one("#references-panel", ReferencesPanel)
        panel.remove_class("hidden")
        panel.focus_panel()

    def action_focus_graph(self) -> None:
        if self._is_text_input_focused():
            return
        self.query_one("#graph-panel", GraphPanel).focus_panel()

    def action_focus_right(self) -> None:
        if self._is_text_input_focused():
            return
        switcher = self.query_one("#right-pane", ContentSwitcher)
        switcher.remove_class("hidden")
        if switcher.current == "commit-detail-panel":
            self.query_one("#commit-detail-panel", CommitDetailPanel).focus_panel()
        else:
            self.query_one("#status-panel", StatusPanel).focus_panel()

    def action_toggle_left_panel(self) -> None:
        if self._is_text_input_focused():
            return
        self.query_one("#references-panel", ReferencesPanel).toggle_class("hidden")

    def action_toggle_right_panel(self) -> None:
        if self._is_text_input_focused():
            return
        self.query_one("#right-pane", ContentSwitcher).toggle_class("hidden")

    def action_refresh_repo(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.refresh_state()

    def action_fetch_changes(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.fetch_changes(self._default_remote_name())

    def action_pull_changes(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.pull_changes(self._default_remote_name())

    def action_push_changes(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.push_changes(self._default_remote_name())

    def action_undo_command(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.undo()

    def action_redo_command(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.redo()

    def action_abort_conflict(self) -> None:
        if self._is_text_input_focused():
            return
        state = self.vm.conflict_state()
        if state is None:
            self.notify("No active conflict operation to abort.", severity="warning")
            return
        op = str(state.get("operation") or "operation")
        self.push_screen(
            ConfirmModal(
                f"Abort {op}?",
                f"Discard the in-progress {op} and restore the repository to its pre-{op} state?",
                confirm_label=f"Abort {op}",
                destructive=True,
            ),
            lambda confirmed: self.vm.abort_active_operation() if confirmed else None,
        )

    def action_open_help_modal(self) -> None:
        if self._is_text_input_focused():
            return
        self.push_screen(HelpModal())

    def action_open_repo_modal(self) -> None:
        if self._is_text_input_focused():
            return
        cfg = load_config(self._config_path)
        mgr = self.vm.repository_manager()
        self.push_screen(
            RepoModal(
                recent_repos=list(cfg.get("recent_repos", [])),
                config_path=self._config_path,
                current_path=mgr.path if mgr else None,
            ),
            self._handle_repo_modal,
        )

    def _handle_repo_modal(self, result: RepoModalResult | None) -> None:
        if result is None:
            return
        if result.action == "open":
            self.vm.open_repository(result.path)
        elif result.action == "init":
            self.vm.init_repository(result.path)
        elif result.action == "clone":
            self.vm.clone_repository(result.url, result.path)

    def action_open_remote_modal(self) -> None:
        if self._is_text_input_focused():
            return
        self.push_screen(RemoteModal(self.vm.list_remotes()), self._handle_remote_modal)

    def _handle_remote_modal(self, result: tuple[str, str, str] | None) -> None:
        if result is None:
            return
        action, name, url = result
        if action == "add":
            self.vm.add_remote(name, url)
        elif action == "remove":
            self.push_screen(
                ConfirmModal(
                    "Remove Remote?",
                    f"Remove remote '{name}' from this repository?",
                    confirm_label="Remove",
                    destructive=True,
                ),
                lambda ok: self.vm.remove_remote(name) if ok else None,
            )

    def action_open_history_modal(self) -> None:
        if self._is_text_input_focused():
            return
        proc = self.vm.command_processor()
        self.push_screen(
            HistoryModal(proc.undo_entries(), proc.redo_entries()),
            self._handle_history_modal,
        )

    def _handle_history_modal(self, choice: str | None) -> None:
        if choice == "undo":
            self.vm.undo()
        elif choice == "redo":
            self.vm.redo()

    def action_open_settings_modal(self) -> None:
        if self._is_text_input_focused():
            return
        self.push_screen(SettingsModal(self._config_path), self._handle_settings_saved)

    def _handle_settings_saved(self, saved: dict[str, Any] | None) -> None:
        if saved is None:
            return
        self.vm.reload_config()
        self._theme_name = load_theme(saved)
        self._ascii_mode = self._cli_ascii_graph or (load_graph_charset(saved) == "ascii")
        self._apply_theme_and_charset()
        self._configure_timers()
        self.vm.refresh_state()
        self.notify("Settings saved.", severity="information")

    def action_create_branch_prompt(self, target_sha: str | None = None) -> None:
        if self._is_text_input_focused():
            return
        subtitle = f"Starting at {target_sha[:7]}" if target_sha else "Starting at HEAD"
        self.push_screen(
            InputModal(
                "Create Branch",
                [InputFieldSpec("name", "Branch Name", placeholder="feature/my-branch")],
                subtitle=subtitle,
                submit_label="Create",
            ),
            lambda vals: (
                self.vm.create_branch(vals["name"], target_sha=target_sha) if vals else None
            ),
        )

    def action_create_tag_prompt(self, target_sha: str | None = None) -> None:
        if self._is_text_input_focused():
            return
        if target_sha is None:
            sel = self.query_one("#graph-panel", GraphPanel).current_sha()
            if sel and sel != WIP_SHA and not sel.startswith("WIP:"):
                target_sha = sel
        subtitle = f"Target: {target_sha[:7]}" if target_sha else "Target: HEAD"
        self.push_screen(
            InputModal(
                "Create Tag",
                [
                    InputFieldSpec("name", "Tag Name", placeholder="v0.1.0"),
                    InputFieldSpec(
                        "message",
                        "Annotation Message (leave empty for lightweight tag)",
                        required=False,
                    ),
                ],
                subtitle=subtitle,
                submit_label="Create Tag",
            ),
            lambda vals: (
                self.vm.create_tag(
                    vals["name"],
                    target_sha=target_sha,
                    message=vals["message"] or None,
                )
                if vals
                else None
            ),
        )

    def action_stash_push_menu(self) -> None:
        if self._is_text_input_focused():
            return
        items = [
            ActionMenuItem("stash_tracked", "Stash tracked changes"),
            ActionMenuItem("stash_untracked", "Stash tracked + untracked files"),
            ActionMenuItem("stash_staged", "Stash staged changes only"),
        ]
        self.push_screen(ActionMenuModal("Stash Push", items), self._handle_stash_mode)

    def _handle_stash_mode(self, mode: str | None) -> None:
        if mode is None:
            return
        self.push_screen(
            InputModal(
                "Stash Message",
                [InputFieldSpec("message", "Message (optional)", required=False)],
                submit_label="Stash",
            ),
            lambda vals: self._execute_stash_push(mode, vals["message"] or None) if vals else None,
        )

    def _execute_stash_push(self, mode: str, message: str | None) -> None:
        if mode == "stash_tracked":
            self.vm.stash_push(message=message, include_untracked=False)
        elif mode == "stash_untracked":
            self.vm.stash_push(message=message, include_untracked=True)
        elif mode == "stash_staged":
            self.vm.stash_push_staged(message=message)

    def action_stash_pop_top(self) -> None:
        if self._is_text_input_focused():
            return
        self.vm.stash_pop(0)

    def action_request_quit(self) -> None:
        if self._is_text_input_focused():
            return
        self.exit()

    # ----- Widget message handlers -------------------------------------

    def on_conflict_banner_abort_requested(self, _event: ConflictBanner.AbortRequested) -> None:
        self.action_abort_conflict()

    def on_commit_detail_panel_back_to_wip_requested(
        self, _event: CommitDetailPanel.BackToWipRequested,
    ) -> None:
        self.query_one("#right-pane", ContentSwitcher).current = "status-panel"
        self.query_one("#status-panel", StatusPanel).focus_panel()

    def on_status_panel_toggle_stage_requested(
        self, event: StatusPanel.ToggleStageRequested,
    ) -> None:
        if event.currently_staged:
            self.vm.unstage_file(event.path)
        else:
            self.vm.stage_file(event.path)

    def on_status_panel_stage_all_requested(
        self, _event: StatusPanel.StageAllRequested,
    ) -> None:
        self.vm.stage_all_unstaged()

    def on_status_panel_unstage_all_requested(
        self, _event: StatusPanel.UnstageAllRequested,
    ) -> None:
        self.vm.unstage_all_staged()

    def on_status_panel_commit_requested(self, event: StatusPanel.CommitRequested) -> None:
        cvm = self.vm.commit_panel_view_model()
        cvm.set_commit_summary(event.summary)
        cvm.set_commit_description(event.description)
        self.vm.commit_changes()
        if not cvm.has_commit_input():
            self.query_one("#status-panel", StatusPanel).clear_commit_inputs()

    def on_status_panel_file_menu_requested(
        self, event: StatusPanel.FileMenuRequested,
    ) -> None:
        path = event.path
        items: list[ActionMenuItem] = [
            ActionMenuItem(
                "unstage" if event.staged else "stage",
                "Unstage File" if event.staged else "Stage File",
                hint="Space",
            ),
            ActionMenuItem("stash_file", "Stash Single File"),
            ActionMenuItem("ignore_file", f"Add '{path}' to .gitignore"),
        ]
        if "/" in path:
            parent_dir = path.rsplit("/", 1)[0] + "/"
            items.append(ActionMenuItem("ignore_dir", f"Add '{parent_dir}' to .gitignore"))
        if self.vm.can_stop_tracking([path]):
            items.append(ActionMenuItem("stop_tracking", "Stop Tracking (Keep Local File)"))
        if not event.staged:
            items.append(ActionMenuItem("repair_status", "Repair File Status"))
            items.append(ActionMenuItem("discard_file", "Discard File Changes", destructive=True))
        items.append(ActionMenuItem("discard_all", "Discard All Changes", destructive=True))
        items.append(ActionMenuItem("delete_disk", "Delete File from Disk", destructive=True))

        def _dispatch(action: str | None) -> None:
            if action == "stage":
                self.vm.stage_file(path)
            elif action == "unstage":
                self.vm.unstage_file(path)
            elif action == "stash_file":
                self.vm.stash_single_file(path)
            elif action == "ignore_file":
                self.vm.ignore_pattern(path)
            elif action == "ignore_dir":
                self.vm.ignore_pattern(path.rsplit("/", 1)[0] + "/")
            elif action == "stop_tracking":
                self.vm.stop_tracking_files([path])
            elif action == "repair_status":
                self.vm.repair_file_status([path])
            elif action == "discard_file":
                self.push_screen(
                    ConfirmModal(
                        "Discard File Changes?",
                        f"Discard unstaged changes in '{path}'?",
                        confirm_label="Discard",
                        destructive=True,
                    ),
                    lambda ok: self.vm.discard_file_changes(path) if ok else None,
                )
            elif action == "discard_all":
                self.push_screen(
                    ConfirmModal(
                        "Discard All Changes?",
                        "Discard all unstaged and staged modifications in the working tree?",
                        confirm_label="Discard All",
                        destructive=True,
                    ),
                    lambda ok: self.vm.discard_changes() if ok else None,
                )
            elif action == "delete_disk":
                self.push_screen(
                    ConfirmModal(
                        "Delete File Permanently?",
                        f"Delete '{path}' from disk? This action cannot be undone via Undo.",
                        confirm_label="Delete",
                        destructive=True,
                    ),
                    lambda ok: self.vm.delete_file_from_disk(path) if ok else None,
                )

        self.push_screen(ActionMenuModal(f"File: {path}", items), _dispatch)

    def on_graph_panel_commit_highlighted(self, event: GraphPanel.CommitHighlighted) -> None:
        self._handle_graph_selection(event.sha, event.row)

    def on_graph_panel_commit_activated(self, event: GraphPanel.CommitActivated) -> None:
        self._handle_graph_selection(event.sha, event.row)

    @staticmethod
    def _commit_attr(commit: Any, key: str, default: Any = None) -> Any:
        if isinstance(commit, dict):
            return commit.get(key, default)
        if commit is not None and hasattr(commit, key):
            return getattr(commit, key)
        return default

    def _full_commit_message(self, sha: str, commit: Any) -> str:
        mgr = self.vm.repository_manager()
        if mgr is not None and mgr.is_open:
            try:
                return mgr.get_commit(sha).message.strip()
            except Exception:
                pass
        raw = self._commit_attr(commit, "message") or self._commit_attr(commit, "subject") or ""
        return str(raw).strip()

    def _handle_graph_selection(self, sha: str, row: dict) -> None:
        if not self.is_mounted:
            return
        try:
            switcher = self.query_one("#right-pane", ContentSwitcher)
        except NoMatches:
            return
        commit = row.get("commit")
        kind = row.get("kind") or self._commit_attr(commit, "kind", "commit")
        if sha == WIP_SHA or sha.startswith("WIP:") or kind == "wip":
            self.vm.select_commit(WIP_SHA)
            switcher.current = "status-panel"
            return
        self.vm.select_commit(sha)
        switcher.current = "commit-detail-panel"

    def on_graph_panel_search_requested(self, event: GraphPanel.SearchRequested) -> None:
        self.vm.graph_view_model().search_commits(event.query)

    def on_graph_panel_reveal_commit_requested(
        self, event: GraphPanel.RevealCommitRequested,
    ) -> None:
        self.vm.graph_view_model().reveal_commit(event.sha)

    def on_graph_panel_load_more_requested(self, _event: GraphPanel.LoadMoreRequested) -> None:
        self.vm.graph_view_model().load_more_commits()

    def on_graph_panel_commit_menu_requested(
        self, event: GraphPanel.CommitMenuRequested,
    ) -> None:
        sha = event.sha
        row = event.row
        commit = row.get("commit")
        kind = row.get("kind") or self._commit_attr(commit, "kind", "commit")

        if sha == WIP_SHA or kind == "wip":
            self._open_wip_menu()
            return
        if kind == "stash":
            stash = next(
                (s for s in self.vm.branch_panel_view_model().stash_list() if s.sha == sha),
                None,
            )
            if stash is not None:
                self._open_stash_menu(stash)
            return

        parents = list(self._commit_attr(commit, "parents") or row.get("parents") or [])
        pushed = self.vm.is_commit_pushed(sha)
        items: list[ActionMenuItem] = [
            ActionMenuItem("branch_here", "Create Branch Here…", hint="b"),
            ActionMenuItem("tag_here", "Create Tag Here…", hint="t"),
            ActionMenuItem("checkout_commit", "Checkout Commit (Detached)"),
            ActionMenuItem("cherry_pick", "Cherry-pick Commit"),
        ]
        if len(parents) >= 2:
            for idx, p_sha in enumerate(parents, start=1):
                items.append(
                    ActionMenuItem(
                        f"revert_m{idx}",
                        f"Revert Commit (Keep Parent {idx}: {p_sha[:7]})",
                    ),
                )
        else:
            items.append(ActionMenuItem("revert", "Revert Commit"))
        if not pushed:
            items.append(ActionMenuItem("edit_msg", "Edit Commit Message…"))
            if len(parents) == 1 and not self.vm.is_commit_pushed(parents[0]):
                items.append(ActionMenuItem("squash_parent", "Squash with Parent…"))
            items.append(ActionMenuItem("drop", "Drop Commit", destructive=True))

        def _dispatch(action: str | None) -> None:
            if action == "branch_here":
                self.action_create_branch_prompt(target_sha=sha)
            elif action == "tag_here":
                self.action_create_tag_prompt(target_sha=sha)
            elif action == "checkout_commit":
                self.vm.checkout_commit(sha)
            elif action == "cherry_pick":
                self.vm.cherry_pick(sha)
            elif action == "revert":
                self.vm.revert_commit(sha)
            elif action and action.startswith("revert_m"):
                self.vm.revert_commit(sha, mainline=int(action[len("revert_m"):]))
            elif action == "edit_msg":
                cur_msg = self._full_commit_message(sha, commit)
                self.push_screen(
                    InputModal(
                        "Edit Commit Message",
                        [InputFieldSpec("message", "New Message", value=cur_msg)],
                        submit_label="Save",
                    ),
                    lambda vals: (
                        self.vm.edit_commit_message(sha, vals["message"]) if vals else None
                    ),
                )
            elif action == "squash_parent" and len(parents) == 1:
                default_msg = self._full_commit_message(sha, commit)
                self.push_screen(
                    InputModal(
                        "Squash with Parent",
                        [InputFieldSpec("message", "Squashed Commit Message", value=default_msg)],
                        submit_label="Squash",
                    ),
                    lambda vals: (
                        self.vm.squash_commits([sha, parents[0]], vals["message"])
                        if vals
                        else None
                    ),
                )
            elif action == "drop":
                self.push_screen(
                    ConfirmModal(
                        "Drop Commit?",
                        f"Remove commit {sha[:7]} from the current branch history?",
                        confirm_label="Drop",
                        destructive=True,
                    ),
                    lambda ok: self.vm.drop_commit(sha) if ok else None,
                )

        self.push_screen(ActionMenuModal(f"Commit: {sha[:7]}", items), _dispatch)

    def _open_wip_menu(self) -> None:
        items = [
            ActionMenuItem("goto_wip", "Focus Working Tree Panel", hint="3"),
            ActionMenuItem("stage_all", "Stage All Unstaged Files", hint="a"),
            ActionMenuItem("unstage_all", "Unstage All Staged Files", hint="u"),
            ActionMenuItem("stash", "Stash Changes…", hint="s"),
            ActionMenuItem("discard_all", "Discard All Changes", destructive=True),
        ]

        def _dispatch(action: str | None) -> None:
            if action == "goto_wip":
                self.query_one("#right-pane", ContentSwitcher).current = "status-panel"
                self.query_one("#status-panel", StatusPanel).focus_panel()
            elif action == "stage_all":
                self.vm.stage_all_unstaged()
            elif action == "unstage_all":
                self.vm.unstage_all_staged()
            elif action == "stash":
                self.action_stash_push_menu()
            elif action == "discard_all":
                self.push_screen(
                    ConfirmModal(
                        "Discard All Changes?",
                        "Discard all uncommitted modifications in the working tree?",
                        confirm_label="Discard All",
                        destructive=True,
                    ),
                    lambda ok: self.vm.discard_changes() if ok else None,
                )

        self.push_screen(ActionMenuModal("Working Tree (WIP)", items), _dispatch)

    def on_references_panel_ref_activated(self, event: ReferencesPanel.RefActivated) -> None:
        sel = event.selection
        if sel.kind == "local_branch":
            self.vm.checkout_branch(sel.name)
        elif sel.kind == "remote_branch":
            self._activate_remote_branch(sel.name)
        elif sel.kind == "tag":
            self.vm.checkout_commit(sel.name)
        elif sel.kind == "stash" and isinstance(sel.payload, StashInfo):
            self._open_stash_menu(sel.payload)
        elif sel.kind == "remote":
            self.action_open_remote_modal()

    def _activate_remote_branch(self, remote_branch: str) -> None:
        short = remote_branch.split("/", 1)[1] if "/" in remote_branch else remote_branch
        if self.vm.local_branch_exists(short):
            self.push_screen(
                ConfirmModal(
                    "Reset Local Branch to Remote?",
                    f"Local branch '{short}' already exists. Hard-reset it to '{remote_branch}'? "
                    "This cannot be undone via Undo.",
                    confirm_label="Hard Reset",
                    destructive=True,
                ),
                lambda ok: self.vm.reset_local_branch_to_remote(remote_branch) if ok else None,
            )
        else:
            self.vm.fetch_and_checkout_remote_branch(remote_branch)

    def on_references_panel_ref_menu_requested(
        self, event: ReferencesPanel.RefMenuRequested,
    ) -> None:
        sel: RefSelection = event.selection
        if sel.kind == "local_branch" and isinstance(sel.payload, BranchInfo):
            self._open_local_branch_menu(sel.payload)
        elif sel.kind == "remote_branch":
            self._open_remote_branch_menu(sel.name)
        elif sel.kind == "tag":
            self._open_tag_menu(sel.name)
        elif sel.kind == "stash" and isinstance(sel.payload, StashInfo):
            self._open_stash_menu(sel.payload)
        elif sel.kind == "remote" and isinstance(sel.payload, RemoteInfo):
            self._open_remote_menu(sel.payload)

    def _open_local_branch_menu(self, branch: BranchInfo) -> None:
        head = self.vm.branch_panel_view_model().current_branch_name()
        is_current = branch.is_head or (head == branch.name)
        items = [
            ActionMenuItem("checkout", f"Checkout '{branch.name}'", disabled=is_current),
            ActionMenuItem(
                "merge",
                f"Merge '{branch.name}' into '{head or 'HEAD'}' (--no-ff)",
                disabled=is_current,
            ),
            ActionMenuItem(
                "rebase",
                f"Rebase '{head or 'HEAD'}' onto '{branch.name}'",
                disabled=is_current,
            ),
            ActionMenuItem("branch_from", f"Create Branch from '{branch.name}'…"),
            ActionMenuItem("tag_on", f"Create Tag on '{branch.name}'…"),
            ActionMenuItem("rename", f"Rename '{branch.name}'…"),
            ActionMenuItem(
                "delete",
                f"Delete '{branch.name}'",
                destructive=True,
                disabled=is_current,
            ),
            ActionMenuItem(
                "force_delete",
                f"Force Delete '{branch.name}' (-D)",
                destructive=True,
                disabled=is_current,
            ),
        ]

        def _dispatch(action: str | None) -> None:
            if action == "checkout":
                self.vm.checkout_branch(branch.name)
            elif action == "merge":
                self.vm.merge_branch(branch.name, no_ff=True)
            elif action == "rebase":
                self.vm.rebase_branch(branch.name)
            elif action == "branch_from":
                self.action_create_branch_prompt(target_sha=branch.target_sha)
            elif action == "tag_on":
                self.action_create_tag_prompt(target_sha=branch.target_sha)
            elif action == "rename":
                self.push_screen(
                    InputModal(
                        "Rename Branch",
                        [InputFieldSpec("name", "New Branch Name", value=branch.name)],
                        submit_label="Rename",
                    ),
                    lambda vals: self.vm.rename_branch(branch.name, vals["name"]) if vals else None,
                )
            elif action in ("delete", "force_delete"):
                force = action == "force_delete"
                self.push_screen(
                    ConfirmModal(
                        "Delete Branch?",
                        f"{'Force-delete' if force else 'Delete'} local branch '{branch.name}'?",
                        confirm_label="Delete",
                        destructive=True,
                    ),
                    lambda ok: self.vm.delete_branch(branch.name, force=force) if ok else None,
                )

        self.push_screen(ActionMenuModal(f"Branch: {branch.name}", items), _dispatch)

    def _open_remote_branch_menu(self, remote_branch: str) -> None:
        head = self.vm.branch_panel_view_model().current_branch_name()
        items = [
            ActionMenuItem("fetch_checkout", f"Fetch & Checkout '{remote_branch}'"),
            ActionMenuItem("merge", f"Merge '{remote_branch}' into '{head or 'HEAD'}' (--no-ff)"),
            ActionMenuItem(
                "reset_remote",
                f"Reset Local Branch to '{remote_branch}' (Hard)",
                destructive=True,
            ),
        ]

        def _dispatch(action: str | None) -> None:
            if action == "fetch_checkout":
                self._activate_remote_branch(remote_branch)
            elif action == "merge":
                self.vm.merge_branch(remote_branch, no_ff=True)
            elif action == "reset_remote":
                self.push_screen(
                    ConfirmModal(
                        "Hard-Reset Local Branch?",
                        f"Reset local branch to '{remote_branch}'? Unpushed commits may be lost.",
                        confirm_label="Hard Reset",
                        destructive=True,
                    ),
                    lambda ok: self.vm.reset_local_branch_to_remote(remote_branch) if ok else None,
                )

        self.push_screen(ActionMenuModal(f"Remote Branch: {remote_branch}", items), _dispatch)

    def _open_tag_menu(self, tag_name: str) -> None:
        items = [
            ActionMenuItem("checkout", f"Checkout Tag '{tag_name}' (Detached)"),
            ActionMenuItem("delete", f"Delete Tag '{tag_name}'", destructive=True),
        ]

        def _dispatch(action: str | None) -> None:
            if action == "checkout":
                self.vm.checkout_commit(tag_name)
            elif action == "delete":
                self.push_screen(
                    ConfirmModal(
                        "Delete Tag?",
                        f"Delete local tag '{tag_name}'?",
                        confirm_label="Delete",
                        destructive=True,
                    ),
                    lambda ok: self.vm.delete_tag(tag_name) if ok else None,
                )

        self.push_screen(ActionMenuModal(f"Tag: {tag_name}", items), _dispatch)

    def _open_stash_menu(self, stash: StashInfo) -> None:
        items = [
            ActionMenuItem("pop", f"Pop stash@{{{stash.index}}}"),
            ActionMenuItem("apply", f"Apply stash@{{{stash.index}}}"),
            ActionMenuItem("drop", f"Drop stash@{{{stash.index}}}", destructive=True),
        ]

        def _dispatch(action: str | None) -> None:
            if action == "pop":
                self.vm.stash_pop(stash.index)
            elif action == "apply":
                self.vm.stash_apply(stash.index)
            elif action == "drop":
                self.push_screen(
                    ConfirmModal(
                        "Drop Stash?",
                        f"Drop stash@{{{stash.index}}}?",
                        confirm_label="Drop",
                        destructive=True,
                    ),
                    lambda ok: self.vm.stash_drop(stash.index) if ok else None,
                )

        self.push_screen(ActionMenuModal(f"Stash: stash@{{{stash.index}}}", items), _dispatch)

    def _open_remote_menu(self, remote: RemoteInfo) -> None:
        items = [
            ActionMenuItem("fetch", f"Fetch from '{remote.name}'"),
            ActionMenuItem("pull", f"Pull from '{remote.name}'"),
            ActionMenuItem("push", f"Push to '{remote.name}'"),
            ActionMenuItem("manage", "Manage Remotes…"),
        ]

        def _dispatch(action: str | None) -> None:
            if action == "fetch":
                self.vm.fetch_changes(remote.name)
            elif action == "pull":
                self.vm.pull_changes(remote.name)
            elif action == "push":
                self.vm.push_changes(remote.name)
            elif action == "manage":
                self.action_open_remote_modal()

        self.push_screen(ActionMenuModal(f"Remote: {remote.name}", items), _dispatch)
