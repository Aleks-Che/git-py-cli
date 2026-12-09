"""Central :class:`MainViewModel` coordinating Git operations, child ViewModels, and Undo/Redo.

Pure Python — ZERO imports of ``PySide6``, ``textual``, or ``rich``.
"""
from __future__ import annotations

import functools
from collections.abc import Callable
from pathlib import Path

import pygit2

from git_py_cli.core.exceptions import (
    GitError,
    MergeConflictError,
    RebaseConflictError,
    RepositoryNotFoundError,
    StashSaveError,
)
from git_py_cli.core.models import CommitInfo, FileChange, RemoteInfo
from git_py_cli.core.operations import (
    checkout_fetched_branch,
    delete_file_from_disk,
    fetch,
    is_commit_pushed,
    list_remotes,
)
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.core.tracking import tracked_ignored_paths
from git_py_cli.core.worktree_status import (
    read_branch_worktrees,
    read_conflict_state,
    read_other_worktree_changes,
    read_worktree_status,
)
from git_py_cli.utils.config import (
    default_config_path,
    load_config,
    load_push_timeout,
    save_config,
)
from git_py_cli.utils.events import Event
from git_py_cli.utils.task_runner import SyncTaskRunner, TaskRunner
from git_py_cli.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from git_py_cli.viewmodels.commands import (
    AbortMergeCommand,
    AbortRebaseCommand,
    AbortRevertCommand,
    AddRemoteCommand,
    CheckoutCommand,
    CheckoutCommitCommand,
    CherryPickCommand,
    CommandProcessor,
    CommitCommand,
    CreateBranchCommand,
    CreateTagCommand,
    DeleteBranchCommand,
    DeleteTagCommand,
    DiscardChangesCommand,
    DiscardFileCommand,
    DropCommitCommand,
    EditCommitMessageCommand,
    FetchAndCheckoutCommand,
    FetchCommand,
    GitCommand,
    IgnoreCommand,
    MergeCommand,
    PullCommand,
    PushCommand,
    RebaseCommand,
    RemoveRemoteCommand,
    RenameBranchCommand,
    RepairFileStatusCommand,
    RevertCommitCommand,
    SquashCommitsCommand,
    StashApplyCommand,
    StashDropCommand,
    StashPopCommand,
    StashPushCommand,
    StashPushStagedCommand,
    StashSingleFileCommand,
    StopTrackingCommand,
)
from git_py_cli.viewmodels.commit_panel_viewmodel import CommitPanelViewModel
from git_py_cli.viewmodels.graph_viewmodel import WIP_SHA, GraphViewModel


def _guard_busy(method):
    """Reject mutating verbs cleanly when a background mutation is already running."""

    @functools.wraps(method)
    def wrapper(self: MainViewModel, *args, **kwargs):
        if self._is_busy:
            self.error_occurred.emit(
                "Another operation is in progress — wait until it completes.",
            )
            return None
        return method(self, *args, **kwargs)

    return wrapper


class MainViewModel:
    """Top-level pure-Python ViewModel owning RepositoryManager and CommandProcessor."""

    def __init__(
        self,
        *,
        config_path: Path | str | None = None,
        task_runner: TaskRunner | None = None,
    ) -> None:
        self._config_path: Path = (
            Path(config_path) if config_path is not None else default_config_path()
        )
        self._task_runner: TaskRunner = task_runner or SyncTaskRunner()
        cfg = load_config(self._config_path)

        # Public pure-Python events
        self.repository_changed: Event = Event()
        self.error_occurred: Event = Event()
        self.status_message: Event = Event()
        self.conflict_state_changed: Event = Event()
        self.busy_changed: Event = Event()
        self.busy_label_changed: Event = Event()
        self.selection_changed: Event = Event()
        self.commit_detail_ready: Event = Event()
        self.recently_created_changed: Event = Event()

        self._repo_manager: RepositoryManager | None = None
        self._command_processor = CommandProcessor(
            max_undo=cfg["command_processor_history_size"],
            config_path=self._config_path,
        )
        self._command_processor.error_occurred.connect(self._forward_error)

        self._graph_vm = GraphViewModel(
            None,
            history_limit=cfg["graph_history_limit"],
            config_path=self._config_path,
            task_runner=self._task_runner,
        )
        self._commit_vm = CommitPanelViewModel()
        self._branch_vm = BranchPanelViewModel()

        self._graph_vm.error_occurred.connect(self._forward_error)
        self._commit_vm.error_occurred.connect(self._forward_error)
        self._branch_vm.error_occurred.connect(self._forward_error)
        self._graph_vm.commit_revealed.connect(self.select_commit)

        self._is_busy: bool = False
        self._busy_label: str = ""
        self._async_generation: int = 0
        self._detail_request_id: int = 0
        self._worktree_poll_in_flight: bool = False
        self._last_worktree_fingerprint: tuple | None = None
        self._conflict_state: dict | None = None
        self._selected_sha: str | None = None
        self._recently_created: set[str] = set()

    # ----- accessors ---------------------------------------------------

    @property
    def config_path(self) -> Path:
        return self._config_path

    def command_processor(self) -> CommandProcessor:
        return self._command_processor

    def graph_view_model(self) -> GraphViewModel:
        return self._graph_vm

    def commit_panel_view_model(self) -> CommitPanelViewModel:
        return self._commit_vm

    def branch_panel_view_model(self) -> BranchPanelViewModel:
        return self._branch_vm

    def repository_manager(self) -> RepositoryManager | None:
        return self._repo_manager

    def is_busy(self) -> bool:
        return self._is_busy

    def busy_label(self) -> str:
        return self._busy_label

    def conflict_state(self) -> dict | None:
        return self._conflict_state

    def selected_commit_sha(self) -> str | None:
        return self._selected_sha

    def recently_created_branches(self) -> set[str]:
        return set(self._recently_created)

    def can_undo(self) -> bool:
        return bool(self._command_processor.can_undo)

    def can_redo(self) -> bool:
        return bool(self._command_processor.can_redo)

    def local_branch_exists(self, name: str) -> bool:
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        return any(b.name == name for b in self._branch_vm.local_branches())

    def release_repository_handles(self) -> None:
        if self._repo_manager is not None and self._repo_manager.is_open:
            try:
                self._repo_manager.release_handles()
            except GitError:
                pass

    def shutdown(self) -> None:
        """Stop background workers and release libgit2 handles cleanly."""
        self._async_generation += 1
        self._task_runner.shutdown()
        if self._repo_manager is not None:
            try:
                self._repo_manager.close()
            except GitError:
                pass
            self._repo_manager = None

    def reload_config(self) -> dict:
        """Reload JSON settings and apply limits to child components."""
        cfg = load_config(self._config_path)
        self._command_processor.set_max_undo(cfg["command_processor_history_size"])
        self._graph_vm.history_limit = cfg["graph_history_limit"]
        return cfg

    # ----- repository lifecycle ----------------------------------------

    def discover_and_open(self, start_path: str | Path | None = None) -> bool:
        """Discover a Git repository from *start_path* (or cwd) and open it."""
        probe = Path(start_path) if start_path is not None else Path.cwd()
        if not probe.exists():
            self.error_occurred.emit(f"Path does not exist: {probe}")
            return False
        if RepositoryManager.is_valid(str(probe)):
            return self.open_repository(str(probe))
        try:
            discovered = pygit2.discover_repository(str(probe))
        except (pygit2.GitError, KeyError, OSError):
            discovered = None
        if not discovered:
            return False
        git_path = Path(discovered)
        repo_root = git_path.parent if git_path.name == ".git" else git_path
        return self.open_repository(str(repo_root))

    def open_repository(self, path: str) -> bool:
        """Open an existing Git repository at *path* and load its state."""
        manager = RepositoryManager()
        try:
            manager.open(path)
        except (RepositoryNotFoundError, GitError) as exc:
            self.error_occurred.emit(str(exc))
            return False
        self._bind_repository(manager)
        self._remember_recent_repo(str(Path(path).resolve()))
        return True

    def init_repository(self, path: str, initial_head: str = "main") -> bool:
        """Initialize a new Git repository at *path* and open it."""
        manager = RepositoryManager()
        try:
            manager.init(path, initial_head=initial_head)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return False
        self._bind_repository(manager)
        self._remember_recent_repo(str(Path(path).resolve()))
        self.status_message.emit(f"Initialized repository at {path}")
        return True

    @_guard_busy
    def clone_repository(self, url: str, path: str) -> None:
        """Clone *url* into *path* in a background worker and open it on success."""
        ssh_key = self._configured_ssh_key()
        generation = self._async_generation
        self._set_busy(True, "Cloning…")

        def _work() -> str:
            worker_repo = RepositoryManager()
            try:
                worker_repo.clone(url, path, ssh_key_path=ssh_key)
                return str(Path(path).resolve())
            finally:
                worker_repo.close()

        def _on_success(cloned_path: str) -> None:
            if generation != self._async_generation:
                return
            self._set_busy(False)
            if self.open_repository(cloned_path):
                self.status_message.emit(f"Cloned into {cloned_path}")

        def _on_error(exc: Exception) -> None:
            if generation != self._async_generation:
                return
            self.error_occurred.emit(str(exc))

        def _on_finally() -> None:
            if generation == self._async_generation:
                self._set_busy(False)

        self._task_runner.submit_mutation(
            _work,
            on_success=_on_success,
            on_error=_on_error,
            on_finally=_on_finally,
        )

    def close_repository(self) -> None:
        """Close the active repository, reset Undo/Redo stacks, and clear panels."""
        self._async_generation += 1
        self._set_busy(False)
        self._worktree_poll_in_flight = False
        self._last_worktree_fingerprint = None
        if self._repo_manager is not None:
            try:
                self._repo_manager.close()
            except GitError:
                pass
            self._repo_manager = None
        self._command_processor.clear()
        self._recently_created.clear()
        self.recently_created_changed.emit(set())
        self._set_conflict_state(None)
        self._selected_sha = None
        self.selection_changed.emit(None)
        self._branch_vm.set_repository(None, refresh=True)
        self._commit_vm.set_repository(None, refresh=True)
        self._graph_vm.set_repository(None, refresh=True)
        self.repository_changed.emit(None)

    def _bind_repository(self, manager: RepositoryManager) -> None:
        self._async_generation += 1
        self._set_busy(False)
        self._worktree_poll_in_flight = False
        self._last_worktree_fingerprint = None
        if self._repo_manager is not None and self._repo_manager is not manager:
            try:
                self._repo_manager.close()
            except GitError:
                pass
        self._repo_manager = manager
        self._command_processor.clear()
        self._recently_created.clear()
        self.recently_created_changed.emit(set())
        self._selected_sha = None
        self._branch_vm.set_repository(manager, refresh=False)
        self._commit_vm.set_repository(manager, refresh=False)
        self._graph_vm.set_repository(manager, refresh=False)
        self.repository_changed.emit(manager.path)
        self.refresh_state()

    def _remember_recent_repo(self, resolved_path: str) -> None:
        try:
            cfg = load_config(self._config_path)
            recent = [p for p in cfg.get("recent_repos", []) if p != resolved_path]
            recent.insert(0, resolved_path)
            cfg["recent_repos"] = recent[:20]
            cfg["active_repo"] = resolved_path
            save_config(self._config_path, cfg)
        except OSError:
            pass

    # ----- refresh & background polling --------------------------------

    def refresh_state(self) -> None:
        """Reload branches, status, graph, and conflict state for the active repository."""
        mgr = self._repo_manager
        if mgr is None or not mgr.is_open or not mgr.path:
            return
        repo_path = mgr.path
        generation = self._async_generation
        history_limit = self._graph_vm.history_limit
        nav_tip = self._graph_vm.navigation_tip

        def _work() -> dict:
            worker_repo = RepositoryManager(repo_path)
            try:
                file_changes, staged, raw_status = CommitPanelViewModel._compute_status_data(
                    worker_repo,
                )
                branch_data = BranchPanelViewModel._compute_branch_data(worker_repo)
                other_wt = read_other_worktree_changes(worker_repo)
                branch_wt = read_branch_worktrees(worker_repo)
                graph_data = GraphViewModel._compute_graph_data(
                    worker_repo,
                    history_limit=history_limit,
                    other_worktrees=other_wt,
                    raw_status=raw_status,
                    branch_worktrees=branch_wt,
                    navigation_tip=nav_tip,
                )
                conflict = read_conflict_state(worker_repo)
                return {
                    "status": (file_changes, staged, raw_status),
                    "branches": branch_data,
                    "graph": graph_data,
                    "conflict": conflict,
                }
            finally:
                worker_repo.close()

        def _on_success(payload: dict) -> None:
            if generation != self._async_generation:
                return
            file_changes, staged, raw_status = payload["status"]
            self._commit_vm.apply_status_data(file_changes, staged, raw_status)
            self._branch_vm.apply_branch_data(payload["branches"])
            self._graph_vm.apply_graph_data(payload["graph"])
            self._set_conflict_state(payload["conflict"])
            self._last_worktree_fingerprint = self._make_worktree_fingerprint(
                raw_status,
                payload["graph"].get("other_worktrees") or [],
                payload["conflict"],
                payload["graph"].get("head_sha"),
                payload["graph"].get("head_branch"),
            )
            self.release_repository_handles()

        def _on_error(exc: Exception) -> None:
            if generation != self._async_generation:
                return
            self.error_occurred.emit(str(exc))

        self._task_runner.submit_read(_work, on_success=_on_success, on_error=_on_error)

    def refresh_worktree(self) -> None:
        """Poll working tree and external conflict state without blocking UI or altering index."""
        if (
            self._is_busy
            or self._worktree_poll_in_flight
            or self._repo_manager is None
            or not self._repo_manager.is_open
            or not self._repo_manager.path
        ):
            return

        repo_path = self._repo_manager.path
        generation = self._async_generation
        self._worktree_poll_in_flight = True

        def _work() -> dict:
            worker_repo = RepositoryManager(repo_path)
            try:
                snapshot = read_worktree_status(worker_repo)
                raw = snapshot.raw_status
                file_changes = worker_repo.get_status_from_raw(raw)
                staged = CommitPanelViewModel._compute_staged_files_from_raw(raw)
                conflict = read_conflict_state(worker_repo)
                other_wt = read_other_worktree_changes(worker_repo)
                head_sha = (
                    None if worker_repo.repo.head_is_unborn else str(worker_repo.repo.head.target)
                )
                head_branch = (
                    None
                    if worker_repo.repo.head_is_unborn or worker_repo.repo.head_is_detached
                    else worker_repo.repo.head.shorthand
                )
                return {
                    "raw": raw,
                    "file_changes": file_changes,
                    "staged": staged,
                    "conflict": conflict,
                    "other_wt": other_wt,
                    "head_sha": head_sha,
                    "head_branch": head_branch,
                }
            finally:
                worker_repo.close()

        def _on_success(data: dict) -> None:
            if generation != self._async_generation:
                return
            fp = self._make_worktree_fingerprint(
                data["raw"],
                data["other_wt"],
                data["conflict"],
                data["head_sha"],
                data["head_branch"],
            )
            if fp == self._last_worktree_fingerprint:
                return
            head_changed = (
                self._last_worktree_fingerprint is not None
                and self._last_worktree_fingerprint[3:] != fp[3:]
            )
            self._last_worktree_fingerprint = fp
            self._commit_vm.apply_status_data(data["file_changes"], data["staged"], data["raw"])
            self._set_conflict_state(data["conflict"])
            if head_changed:
                self.refresh_state()
            else:
                self._graph_vm.refresh_graph()

        def _on_error(_exc: Exception) -> None:
            # Silent on transient poll errors (e.g. external git lock).
            pass

        def _on_finally() -> None:
            if generation == self._async_generation:
                self._worktree_poll_in_flight = False

        self._task_runner.submit_read(
            _work,
            on_success=_on_success,
            on_error=_on_error,
            on_finally=_on_finally,
        )

    @staticmethod
    def _make_worktree_fingerprint(
        raw_status: dict[str, int],
        other_wt: list,
        conflict: dict | None,
        head_sha: str | None,
        head_branch: str | None,
    ) -> tuple:
        raw_key = tuple(sorted(raw_status.items()))
        wt_key = tuple((w.path, w.branch, w.head_sha, w.count) for w in other_wt)
        conflict_key = (
            (conflict.get("operation"), tuple(conflict.get("conflicting_paths") or []))
            if conflict
            else None
        )
        return (raw_key, wt_key, conflict_key, head_sha, head_branch)

    # ----- selection & commit detail (NO diff) -------------------------

    def select_commit(self, sha: str | None) -> None:
        self._selected_sha = sha
        self.selection_changed.emit(sha)
        if sha and sha != WIP_SHA and not sha.startswith("WIP:"):
            self.request_commit_detail(sha)

    def request_commit_detail(self, sha: str) -> None:
        """Load commit metadata and touched file list (strictly without diff text)."""
        mgr = self._repo_manager
        if mgr is None or not mgr.is_open or not mgr.path:
            self.commit_detail_ready.emit(sha, None, [])
            return
        repo_path = mgr.path
        generation = self._async_generation
        self._detail_request_id += 1
        req_id = self._detail_request_id

        def _work() -> tuple[CommitInfo | None, list[FileChange]]:
            worker_repo = RepositoryManager(repo_path)
            try:
                commit = worker_repo.get_commit(sha)
                files = worker_repo.get_commit_changes(sha)
                return (commit, files)
            finally:
                worker_repo.close()

        def _on_success(result: tuple[CommitInfo | None, list[FileChange]]) -> None:
            if generation != self._async_generation or req_id != self._detail_request_id:
                return
            self.commit_detail_ready.emit(sha, result[0], result[1])

        def _on_error(_exc: Exception) -> None:
            if generation != self._async_generation or req_id != self._detail_request_id:
                return
            self.commit_detail_ready.emit(sha, None, [])

        self._task_runner.submit_read(_work, on_success=_on_success, on_error=_on_error)

    # ----- staging & working-tree actions ------------------------------

    @_guard_busy
    def stage_file(self, path: str) -> None:
        """Stage a single file (documented UX exception outside CommandProcessor)."""
        self._commit_vm.stage_file(path)
        self._graph_vm.refresh_graph()

    @_guard_busy
    def unstage_file(self, path: str) -> None:
        """Unstage a single file (documented UX exception outside CommandProcessor)."""
        self._commit_vm.unstage_file(path)
        self._graph_vm.refresh_graph()

    @_guard_busy
    def stage_all_unstaged(self) -> None:
        self._commit_vm.stage_all()
        self._graph_vm.refresh_graph()

    @_guard_busy
    def unstage_all_staged(self) -> None:
        self._commit_vm.unstage_all()
        self._graph_vm.refresh_graph()

    @_guard_busy
    def commit_changes(self, message: str | None = None) -> None:
        """Create a commit from currently staged changes through CommitCommand."""
        if not self._require_repo():
            return
        raw_msg = message if message is not None else self._commit_vm.combined_commit_message()
        msg = raw_msg.strip()
        if not msg:
            self.error_occurred.emit("Commit message cannot be empty.")
            return
        cfg_path = self._config_path
        self._run_command(
            lambda repo: CommitCommand(repo, msg, config_path=cfg_path),
            busy_label="Committing…",
            on_after_success=self._on_commit_succeeded,
        )

    def _on_commit_succeeded(self, cmd: GitCommand) -> None:
        self._commit_vm.clear_commit_message()
        short = getattr(cmd, "commit_sha", None)
        if short:
            self.status_message.emit(f"Committed {str(short)[:7]}")
        else:
            self.status_message.emit("Commit created")

    @_guard_busy
    def discard_file_changes(self, path: str) -> None:
        if not self._require_repo():
            return
        cfg_path = self._config_path
        self._run_command(
            lambda repo: DiscardFileCommand(repo, path, config_path=cfg_path),
            busy_label=f"Discarding {path}…",
        )

    @_guard_busy
    def discard_changes(self) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: DiscardChangesCommand(repo),
            busy_label="Discarding all changes…",
        )

    @_guard_busy
    def ignore_pattern(self, pattern: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: IgnoreCommand(repo, pattern),
            busy_label="Updating .gitignore…",
        )

    def can_stop_tracking(self, paths: list[str]) -> bool:
        if self._repo_manager is None or not self._repo_manager.is_open or not paths:
            return False
        try:
            matched = tracked_ignored_paths(self._repo_manager, paths)
            return set(paths).issubset(matched)
        except GitError:
            return False

    @_guard_busy
    def stop_tracking_files(self, paths: list[str]) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StopTrackingCommand(repo, list(paths)),
            busy_label="Stopping tracking…",
        )

    @_guard_busy
    def repair_file_status(self, paths: list[str]) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: RepairFileStatusCommand(repo, list(paths)),
            busy_label="Repairing file status…",
        )

    @_guard_busy
    def delete_file_from_disk(self, path: str) -> None:
        """Permanently delete a working-tree file (bypasses CommandProcessor; confirm in UI)."""
        if not self._require_repo():
            return
        assert self._repo_manager is not None
        try:
            delete_file_from_disk(self._repo_manager, path)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return
        self.status_message.emit(f"Deleted {path}")
        self.refresh_state()

    # ----- branches & tags ---------------------------------------------

    @_guard_busy
    def checkout_branch(self, name: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: CheckoutCommand(repo, name),
            busy_label=f"Checking out {name}…",
        )

    @_guard_busy
    def checkout_commit(self, sha: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: CheckoutCommitCommand(repo, sha),
            busy_label=f"Checking out {sha[:7]}…",
        )

    @_guard_busy
    def create_branch(self, name: str, target_sha: str | None = None) -> None:
        if not self._require_repo():
            return

        def _after(_cmd: GitCommand) -> None:
            self._recently_created.add(name)
            self._graph_vm.update_recently_created(self._recently_created)
            self.recently_created_changed.emit(set(self._recently_created))
            self.status_message.emit(f"Created branch {name}")

        self._run_command(
            lambda repo: CreateBranchCommand(repo, name, target_sha=target_sha),
            busy_label=f"Creating branch {name}…",
            on_after_success=_after,
        )

    @_guard_busy
    def delete_branch(self, name: str, *, force: bool = False) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: DeleteBranchCommand(repo, name, force=force),
            busy_label=f"Deleting branch {name}…",
        )

    @_guard_busy
    def rename_branch(self, old_name: str, new_name: str, *, force: bool = False) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: RenameBranchCommand(repo, old_name, new_name, force=force),
            busy_label=f"Renaming {old_name}…",
        )

    @_guard_busy
    def fetch_and_checkout_remote_branch(
        self, remote_branch_name: str, *, force: bool = False,
    ) -> None:
        if not self._require_repo():
            return
        ssh_key = self._configured_ssh_key()
        self._run_command(
            lambda repo: FetchAndCheckoutCommand(
                repo, remote_branch_name, force=force, ssh_key_path=ssh_key,
            ),
            busy_label=f"Fetching & checking out {remote_branch_name}…",
        )

    @_guard_busy
    def reset_local_branch_to_remote(self, remote_branch_name: str) -> None:
        """Destructive hard-reset of local branch to match remote (bypasses CommandProcessor)."""
        if not self._require_repo():
            return
        if "/" not in remote_branch_name:
            self.error_occurred.emit(
                f"Invalid remote branch name {remote_branch_name!r}; expected 'remote/branch'.",
            )
            return
        assert self._repo_manager is not None and self._repo_manager.path is not None
        repo_path = self._repo_manager.path
        remote_name = remote_branch_name.split("/", 1)[0]
        ssh_key = self._configured_ssh_key()
        generation = self._async_generation
        self._set_busy(True, f"Resetting to {remote_branch_name}…")

        def _work() -> None:
            worker_repo = RepositoryManager(repo_path)
            try:
                fetch(worker_repo, remote_name=remote_name, ssh_key_path=ssh_key)
                checkout_fetched_branch(worker_repo, remote_branch_name, force=True)
            finally:
                worker_repo.close()

        def _on_success(_result: None) -> None:
            if generation != self._async_generation:
                return
            self.status_message.emit(f"Reset local branch to {remote_branch_name}")
            self.refresh_state()

        def _on_error(exc: Exception) -> None:
            if generation != self._async_generation:
                return
            self.error_occurred.emit(str(exc))

        def _on_finally() -> None:
            if generation == self._async_generation:
                self._set_busy(False)

        self._task_runner.submit_mutation(
            _work, on_success=_on_success, on_error=_on_error, on_finally=_on_finally,
        )

    @_guard_busy
    def create_tag(
        self,
        name: str,
        target_sha: str | None = None,
        message: str | None = None,
    ) -> None:
        if not self._require_repo():
            return
        cfg_path = self._config_path
        self._run_command(
            lambda repo: CreateTagCommand(
                repo, name, target_sha=target_sha, message=message, config_path=cfg_path,
            ),
            busy_label=f"Creating tag {name}…",
        )

    @_guard_busy
    def delete_tag(self, name: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: DeleteTagCommand(repo, name),
            busy_label=f"Deleting tag {name}…",
        )

    # ----- merge, rebase, cherry-pick, revert & history ----------------

    @_guard_busy
    def merge_branch(
        self,
        source: str,
        target: str | None = None,
        *,
        no_ff: bool = False,
    ) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: MergeCommand(repo, source, target=target, no_ff=no_ff),
            busy_label=f"Merging {source}…",
        )

    @_guard_busy
    def rebase_branch(self, upstream: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: RebaseCommand(repo, upstream),
            busy_label=f"Rebasing onto {upstream}…",
        )

    @_guard_busy
    def cherry_pick(self, sha: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: CherryPickCommand(repo, sha, auto_commit=True),
            busy_label=f"Cherry-picking {sha[:7]}…",
        )

    @_guard_busy
    def revert_commit(self, sha: str, mainline: int = 0) -> None:
        if not self._require_repo():
            return
        cfg_path = self._config_path
        self._run_command(
            lambda repo: RevertCommitCommand(
                repo, sha, mainline=mainline, config_path=cfg_path,
            ),
            busy_label=f"Reverting {sha[:7]}…",
        )

    @_guard_busy
    def drop_commit(self, sha: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: DropCommitCommand(repo, sha),
            busy_label=f"Dropping {sha[:7]}…",
        )

    @_guard_busy
    def edit_commit_message(self, sha: str, message: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: EditCommitMessageCommand(repo, sha, message),
            busy_label="Editing commit message…",
        )

    @_guard_busy
    def squash_commits(self, shas: list[str], message: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: SquashCommitsCommand(repo, list(shas), message),
            busy_label="Squashing commits…",
        )

    def is_commit_pushed(self, sha: str) -> bool:
        if self._repo_manager is None or not self._repo_manager.is_open:
            return False
        try:
            return is_commit_pushed(self._repo_manager, sha)
        except GitError:
            return False

    # ----- conflict abort (strictly NO conflict editor) ----------------

    @_guard_busy
    def abort_merge(self) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: AbortMergeCommand(repo),
            busy_label="Aborting merge…",
            on_after_success=lambda _c: self._set_conflict_state(None),
        )

    @_guard_busy
    def abort_rebase(self) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: AbortRebaseCommand(repo),
            busy_label="Aborting rebase…",
            on_after_success=lambda _c: self._set_conflict_state(None),
        )

    @_guard_busy
    def abort_revert(self) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: AbortRevertCommand(repo),
            busy_label="Aborting revert…",
            on_after_success=lambda _c: self._set_conflict_state(None),
        )

    def abort_active_operation(self) -> None:
        """Abort whichever merge/rebase/revert conflict is currently active."""
        state = self._conflict_state
        if state is None:
            self.error_occurred.emit("No active conflict operation to abort.")
            return
        op = state.get("operation")
        if op == "merge":
            self.abort_merge()
        elif op == "rebase":
            self.abort_rebase()
        elif op == "revert":
            self.abort_revert()
        else:
            self.error_occurred.emit(
                f"Cannot automatically abort operation {op!r}; resolve or reset externally.",
            )

    # ----- remotes & network -------------------------------------------

    def list_remotes(self) -> list[RemoteInfo]:
        if self._repo_manager is None or not self._repo_manager.is_open:
            return []
        try:
            return list_remotes(self._repo_manager)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return []

    @_guard_busy
    def add_remote(self, name: str, url: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: AddRemoteCommand(repo, name, url),
            busy_label=f"Adding remote {name}…",
        )

    @_guard_busy
    def remove_remote(self, name: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: RemoveRemoteCommand(repo, name),
            busy_label=f"Removing remote {name}…",
        )

    def fetch_changes(
        self,
        remote_name: str = "origin",
        refspec: str | None = None,
        *,
        silent: bool = False,
    ) -> None:
        if self._is_busy:
            if not silent:
                self.error_occurred.emit(
                    "Another operation is in progress — wait until it completes.",
                )
            return
        if not self._require_repo(silent=silent):
            return
        ssh_key = self._configured_ssh_key()
        self._run_command(
            lambda repo: FetchCommand(
                repo, remote_name=remote_name, refspec=refspec, ssh_key_path=ssh_key,
            ),
            busy_label=f"Fetching {remote_name}…",
            silent_errors=silent,
        )

    @_guard_busy
    def pull_changes(
        self,
        remote_name: str = "origin",
        refspec: str | None = None,
    ) -> None:
        if not self._require_repo():
            return
        ssh_key = self._configured_ssh_key()
        self._run_command(
            lambda repo: PullCommand(
                repo, remote_name=remote_name, refspec=refspec, ssh_key_path=ssh_key,
            ),
            busy_label=f"Pulling {remote_name}…",
        )

    @_guard_busy
    def push_changes(
        self,
        remote_name: str = "origin",
        refspec: str | None = None,
    ) -> None:
        if not self._require_repo():
            return
        cfg = load_config(self._config_path)
        ssh_key = (cfg.get("ssh_private_key") or "").strip() or None
        timeout = load_push_timeout(cfg)
        self._run_command(
            lambda repo: PushCommand(
                repo,
                remote_name=remote_name,
                refspec=refspec,
                ssh_key_path=ssh_key,
                timeout=timeout,
            ),
            busy_label=f"Pushing to {remote_name}…",
        )

    # ----- stash -------------------------------------------------------

    @_guard_busy
    def stash_push(self, message: str | None = None, *, include_untracked: bool = False) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StashPushCommand(
                repo, message=message, include_untracked=include_untracked,
            ),
            busy_label="Stashing changes…",
        )

    @_guard_busy
    def stash_push_staged(self, message: str | None = None) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StashPushStagedCommand(repo, message=message),
            busy_label="Stashing staged changes…",
        )

    @_guard_busy
    def stash_single_file(self, path: str) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StashSingleFileCommand(repo, path),
            busy_label=f"Stashing {path}…",
        )

    @_guard_busy
    def stash_pop(self, index: int = 0) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StashPopCommand(repo, index=index),
            busy_label=f"Popping stash@{{{index}}}…",
        )

    @_guard_busy
    def stash_apply(self, index: int = 0) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StashApplyCommand(repo, index=index),
            busy_label=f"Applying stash@{{{index}}}…",
        )

    @_guard_busy
    def stash_drop(self, index: int = 0) -> None:
        if not self._require_repo():
            return
        self._run_command(
            lambda repo: StashDropCommand(repo, index=index),
            busy_label=f"Dropping stash@{{{index}}}…",
        )

    # ----- undo / redo -------------------------------------------------

    @_guard_busy
    def undo(self) -> None:
        if not self._require_repo():
            return
        cmd = self._command_processor.prepare_undo()
        if cmd is None:
            self.status_message.emit("Nothing to undo.")
            return
        self._run_undo_or_redo(cmd, action="undo")

    @_guard_busy
    def redo(self) -> None:
        if not self._require_repo():
            return
        cmd = self._command_processor.prepare_redo()
        if cmd is None:
            self.status_message.emit("Nothing to redo.")
            return
        self._run_undo_or_redo(cmd, action="redo")

    # ----- internal execution engine -----------------------------------

    def _run_command(
        self,
        factory: Callable[[RepositoryManager], GitCommand],
        *,
        busy_label: str = "Working…",
        on_after_success: Callable[[GitCommand], None] | None = None,
        silent_errors: bool = False,
    ) -> None:
        assert self._repo_manager is not None and self._repo_manager.path is not None
        repo_path = self._repo_manager.path
        generation = self._async_generation
        self._set_busy(True, busy_label)

        def _work() -> GitCommand:
            worker_repo = RepositoryManager(repo_path)
            cmd = factory(worker_repo)
            try:
                cmd.execute()
                return cmd
            except MergeConflictError as exc:
                # Attach command so main thread can record conflicted undo state if needed.
                exc._git_py_cli_cmd = cmd  # type: ignore[attr-defined]
                raise
            finally:
                worker_repo.close()

        def _on_success(cmd: GitCommand) -> None:
            if generation != self._async_generation:
                return
            self._rebind_command_repo(cmd)
            self._command_processor.record_success(cmd)
            if on_after_success is not None:
                on_after_success(cmd)
            else:
                self.status_message.emit(cmd.name)
            self.refresh_state()

        def _on_error(exc: Exception) -> None:
            if generation != self._async_generation:
                return
            failed_cmd = getattr(exc, "_git_py_cli_cmd", None)
            if isinstance(failed_cmd, GitCommand):
                self._rebind_command_repo(failed_cmd)
                self._command_processor.record_failure(failed_cmd, exc)
            if isinstance(exc, (MergeConflictError, RebaseConflictError)):
                self._sync_conflict_from_disk()
                self.error_occurred.emit(str(exc))
                self.refresh_state()
                return
            if isinstance(exc, StashSaveError):
                self.error_occurred.emit(str(exc))
                self.refresh_state()
                return
            if not silent_errors:
                self.error_occurred.emit(str(exc))

        def _on_finally() -> None:
            if generation == self._async_generation:
                self._set_busy(False)

        self._task_runner.submit_mutation(
            _work,
            on_success=_on_success,
            on_error=_on_error,
            on_finally=_on_finally,
        )

    def _run_undo_or_redo(self, cmd: GitCommand, *, action: str) -> None:
        assert self._repo_manager is not None and self._repo_manager.path is not None
        repo_path = self._repo_manager.path
        generation = self._async_generation
        verb = "Undoing" if action == "undo" else "Redoing"
        self._set_busy(True, f"{verb}: {cmd.name}…")

        def _work() -> GitCommand:
            worker_repo = RepositoryManager(repo_path)
            prev_repo = getattr(cmd, "_repo", None)
            try:
                if hasattr(cmd, "_repo"):
                    cmd._repo = worker_repo  # type: ignore[attr-defined]
                if action == "undo":
                    cmd.undo()
                else:
                    cmd.execute()
                return cmd
            finally:
                if hasattr(cmd, "_repo"):
                    cmd._repo = prev_repo  # type: ignore[attr-defined]
                worker_repo.close()

        def _on_success(done_cmd: GitCommand) -> None:
            if generation != self._async_generation:
                return
            self._rebind_command_repo(done_cmd)
            if action == "undo":
                self._command_processor.record_undo_success(done_cmd)
                self.status_message.emit(f"Undid: {done_cmd.name}")
            else:
                self._command_processor.record_redo_success(done_cmd)
                self.status_message.emit(f"Redid: {done_cmd.name}")
            self.refresh_state()

        def _on_error(exc: Exception) -> None:
            if generation != self._async_generation:
                return
            self._rebind_command_repo(cmd)
            if isinstance(exc, (MergeConflictError, RebaseConflictError)):
                self._sync_conflict_from_disk()
            self.error_occurred.emit(str(exc))
            self.refresh_state()

        def _on_finally() -> None:
            if generation == self._async_generation:
                self._set_busy(False)

        self._task_runner.submit_mutation(
            _work,
            on_success=_on_success,
            on_error=_on_error,
            on_finally=_on_finally,
        )

    def _rebind_command_repo(self, cmd: GitCommand) -> None:
        if hasattr(cmd, "_repo") and self._repo_manager is not None:
            cmd._repo = self._repo_manager  # type: ignore[attr-defined]

    def _sync_conflict_from_disk(self) -> None:
        if self._repo_manager is None or not self._repo_manager.is_open:
            self._set_conflict_state(None)
            return
        try:
            state = read_conflict_state(self._repo_manager)
        except GitError:
            state = None
        self._set_conflict_state(state)

    def _set_conflict_state(self, state: dict | None) -> None:
        if state == self._conflict_state:
            return
        self._conflict_state = state
        self.conflict_state_changed.emit(state)

    def _set_busy(self, busy: bool, label: str = "") -> None:
        self._is_busy = busy
        self._busy_label = label if busy else ""
        self.busy_changed.emit(busy)
        self.busy_label_changed.emit(self._busy_label)

    def _require_repo(self, *, silent: bool = False) -> bool:
        if self._repo_manager is None or not self._repo_manager.is_open:
            if not silent:
                self.error_occurred.emit("No repository is open.")
            return False
        return True

    def _configured_ssh_key(self) -> str | None:
        cfg = load_config(self._config_path)
        key = (cfg.get("ssh_private_key") or "").strip()
        return key or None

    def _forward_error(self, message: str) -> None:
        self.error_occurred.emit(message)


__all__ = ["MainViewModel"]
