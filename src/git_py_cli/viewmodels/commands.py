"""Command pattern and undo/redo processor for ``git-py-cli``.

Per ``docs/DEVELOPMENT_RULES.md``, every mutating Git operation (except the
documented exceptions: single-file stage/unstage toggle and confirmed
destructive ``reset_local_branch_to_remote`` / ``delete_file_from_disk``)
MUST be a subclass of :class:`GitCommand` and routed through
:class:`CommandProcessor`.

This module is pure Python (no ``PySide6``, ``textual``, or ``rich`` imports);
notifications are delivered via :class:`git_py_cli.utils.events.Event`.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections import deque
from pathlib import Path

import pygit2

from git_py_cli.core.exceptions import (
    DirtyWorkTreeError,
    GitError,
    InvalidRefError,
    MergeConflictError,
)
from git_py_cli.core.index_repair import repair_file_status
from git_py_cli.core.operations import (
    DEFAULT_PUSH_TIMEOUT_SECONDS,
    abort_merge,
    abort_rebase,
    abort_revert,
    add_remote,
    add_to_gitignore,
    checkout_branch,
    checkout_commit,
    checkout_fetched_branch,
    cherry_pick,
    commit_changes,
    create_branch,
    create_tag,
    delete_branch,
    delete_tag,
    discard_changes,
    discard_file,
    drop_commit,
    edit_commit_message,
    ensure_safe_tree_update,
    fetch,
    find_stash_index_by_oid,
    is_merge_in_progress,
    is_rebase_in_progress,
    list_remotes,
    merge_branch,
    move_commit_head,
    pull,
    push,
    rebase_branch,
    remove_remote,
    rename_branch,
    reset,
    restore_index_entry,
    restore_stash,
    revert,
    revert_commit,
    snapshot_index_entry,
    squash_commits,
    stash_affected_paths,
    stash_apply,
    stash_drop,
    stash_oid_at,
    stash_pop,
    stash_push,
    stash_push_staged,
)
from git_py_cli.core.path_snapshot import PathSnapshot, restore_paths, snapshot_paths
from git_py_cli.core.repository import RepositoryManager, unwrap
from git_py_cli.core.tracking import TrackingSnapshot, set_tracking, snapshot_tracking
from git_py_cli.utils.config import default_config_path, load_author_signature, load_config
from git_py_cli.utils.events import Event


def _resolve_author_signature(
    explicit: pygit2.Signature | None,
    config_path: Path | str | None = None,
) -> pygit2.Signature:
    """Return *explicit* or resolve the configured Git author signature."""
    if explicit is not None:
        return explicit
    cfg_path = Path(config_path) if config_path is not None else default_config_path()
    return load_author_signature(load_config(cfg_path))


class GitCommand(ABC):
    """Base class for all mutating Git operations.

    Subclasses must capture every input they need for ``execute()`` and
    ``undo()`` in ``__init__``; :class:`CommandProcessor` owns no Git state.
    """

    _timestamp: float | None = None
    # Commands that have no effect (or whose undo has no effect) are excluded
    # from the undo/redo stacks. Subclasses may update this during ``execute``
    # once the outcome is known (e.g. an up-to-date merge).
    is_noop: bool = False

    @abstractmethod
    def execute(self) -> None:
        """Apply the command to the repository."""

    @abstractmethod
    def undo(self) -> None:
        """Reverse the command's effect on the repository."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable name displayed in the undo/redo history."""

    @property
    def timestamp(self) -> float | None:
        """Wall-clock timestamp recorded by :class:`CommandProcessor`, or ``None``."""
        return self._timestamp


class RepairFileStatusCommand(GitCommand):
    """Refresh stale index metadata; there is no content change to undo."""

    is_noop = True

    def __init__(self, repo: RepositoryManager, paths: list[str]) -> None:
        self._repo = repo
        self._paths = list(paths)

    @property
    def name(self) -> str:
        return "Repair File Status"

    def execute(self) -> None:
        repair_file_status(self._repo, self._paths)

    def undo(self) -> None:
        pass


class CommandProcessor:
    """Centralised executor and undo/redo history manager for :class:`GitCommand`.

    Each successful :meth:`execute` clears the redo stack; undoing and redoing
    move commands between the undo and redo stacks. Observers subscribe to
    :attr:`stack_changed` and :attr:`error_occurred`.
    """

    def __init__(
        self,
        *,
        max_undo: int | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        self.stack_changed: Event = Event()
        self.error_occurred: Event = Event[str]()
        self._config_path: Path | None = (
            Path(config_path) if config_path is not None else None
        )
        if max_undo is None:
            cfg_path = self._config_path or default_config_path()
            try:
                configured = load_config(cfg_path).get(
                    "command_processor_history_size",
                    100,
                )
            except (OSError, TypeError, ValueError):
                configured = 100
            max_undo = (
                configured
                if isinstance(configured, int) and not isinstance(configured, bool)
                else 100
            )
        elif isinstance(max_undo, bool) or not isinstance(max_undo, int):
            raise TypeError("max_undo must be an integer")
        self._max_undo = max(1, max_undo)
        self._undo_stack: deque[GitCommand] = deque(maxlen=self._max_undo)
        self._redo_stack: deque[GitCommand] = deque(maxlen=self._max_undo)

    def _rebuild_with_maxlen(self) -> None:
        """Rebuild both history deques, retaining their newest entries."""
        self._undo_stack = deque(self._undo_stack, maxlen=self._max_undo)
        self._redo_stack = deque(self._redo_stack, maxlen=self._max_undo)

    def set_max_undo(self, n: int) -> None:
        """Change the history bound and immediately trim both stacks."""
        if isinstance(n, bool) or not isinstance(n, int):
            raise TypeError("max_undo must be an integer")
        self._max_undo = max(1, n)
        self._rebuild_with_maxlen()
        self.stack_changed.emit()

    @property
    def max_undo(self) -> int:
        """Maximum number of entries retained in either history stack."""
        return self._max_undo

    def peek_undo_command(self) -> GitCommand | None:
        """Return the most recent undoable command without mutating the stack."""
        return self._undo_stack[-1] if self._undo_stack else None

    def peek_redo_command(self) -> GitCommand | None:
        """Return the next redoable command without mutating either stack."""
        return self._redo_stack[-1] if self._redo_stack else None

    def prepare_undo(self) -> GitCommand | None:
        """Return the next command for async undo without removing it yet.

        The command remains on the undo stack until :meth:`record_undo_success`
        (or :meth:`record_success` with ``action="undo"``) confirms completion,
        so a failed async undo automatically retains history.
        """
        return self.peek_undo_command()

    def prepare_redo(self) -> GitCommand | None:
        """Return the next command for async redo without removing it yet.

        The command remains on the redo stack until :meth:`record_redo_success`
        (or :meth:`record_success` with ``action="redo"``) confirms completion.
        """
        return self.peek_redo_command()

    def execute(self, command: GitCommand) -> None:
        """Run ``command.execute()`` synchronously and update the undo stack."""
        try:
            command.execute()
        except MergeConflictError as exc:
            self.record_failure(command, exc)
            raise
        self.record_success(command)

    def record_failure(self, command: GitCommand, exc: Exception) -> None:
        """Record a partially executed conflicted command on the main thread."""
        if (
            isinstance(exc, MergeConflictError)
            and getattr(command, "_had_conflict_in_execute", False)
        ):
            command._timestamp = time.time()
            command.is_noop = False
            if self.peek_undo_command() is not command:
                self._undo_stack.append(command)
            self._redo_stack.clear()
            self.stack_changed.emit()

    def record_success(self, command: GitCommand, action: str = "execute") -> None:
        """Apply history bookkeeping after a sync or worker operation succeeds."""
        if action == "undo":
            if self.peek_undo_command() is not command:
                raise GitError("Undo history changed while the command was running.")
            self._undo_stack.pop()
            self._redo_stack.append(command)
            self.stack_changed.emit()
            return
        if action == "redo":
            if self.peek_redo_command() is not command:
                raise GitError("Redo history changed while the command was running.")
            self._redo_stack.pop()
        elif action != "execute":
            raise ValueError(f"Unknown CommandProcessor action: {action!r}")
        command._timestamp = time.time()
        if not command.is_noop:
            self._undo_stack.append(command)
        if action == "execute":
            self._redo_stack.clear()
        self.stack_changed.emit()

    def record_undo_success(self, command: GitCommand) -> None:
        """Commit a completed async undo on the main thread."""
        self.record_success(command, action="undo")

    def record_redo_success(self, command: GitCommand) -> None:
        """Commit a completed async redo on the main thread."""
        self.record_success(command, action="redo")

    def undo(self) -> bool:
        """Pop the most recent command and undo it.

        Returns ``True`` when the command was undone and moved to the redo
        stack, or ``False`` when the stack was empty or undo failed. On
        failure, the command stays on the undo stack and :attr:`error_occurred`
        receives the error message.
        """
        if not self._undo_stack:
            return False
        command = self._undo_stack.pop()
        try:
            command.undo()
        except Exception as exc:
            self._undo_stack.append(command)
            self.error_occurred.emit(str(exc))
            self.stack_changed.emit()
            return False
        self._redo_stack.append(command)
        self.stack_changed.emit()
        return True

    def redo(self) -> bool:
        """Re-apply the most recently undone command.

        Returns ``True`` on success, or ``False`` on empty stack or failure
        (in which case the command remains on the redo stack and
        :attr:`error_occurred` receives the error message).
        """
        if not self._redo_stack:
            return False
        command = self._redo_stack.pop()
        try:
            command.execute()
        except Exception as exc:
            self._redo_stack.append(command)
            self.error_occurred.emit(str(exc))
            self.stack_changed.emit()
            return False
        command._timestamp = time.time()
        if not command.is_noop:
            self._undo_stack.append(command)
        self.stack_changed.emit()
        return True

    @property
    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    @property
    def undo_name(self) -> str | None:
        """Human-readable name of the next command to undo, or ``None``."""
        return self._undo_stack[-1].name if self._undo_stack else None

    @property
    def redo_name(self) -> str | None:
        """Human-readable name of the next command to redo, or ``None``."""
        return self._redo_stack[-1].name if self._redo_stack else None

    def undo_stack_snapshot(self) -> list[dict[str, object]]:
        """Return a copy of the undo stack metadata (oldest first)."""
        return [
            {"name": cmd.name, "timestamp": cmd._timestamp}
            for cmd in self._undo_stack
        ]

    def redo_stack_snapshot(self) -> list[dict[str, object]]:
        """Return a copy of the redo stack metadata (oldest first)."""
        return [
            {"name": cmd.name, "timestamp": cmd._timestamp}
            for cmd in self._redo_stack
        ]

    def undo_history(self) -> list[dict[str, object]]:
        """Alias for :meth:`undo_stack_snapshot` (oldest first)."""
        return self.undo_stack_snapshot()

    def redo_history(self) -> list[dict[str, object]]:
        """Alias for :meth:`redo_stack_snapshot` (oldest first)."""
        return self.redo_stack_snapshot()

    def undo_entries(self) -> list[tuple[str, float | None]]:
        """Return ``(name, timestamp)`` pairs for the undo stack (oldest first)."""
        return [(cmd.name, cmd._timestamp) for cmd in self._undo_stack]

    def redo_entries(self) -> list[tuple[str, float | None]]:
        """Return ``(name, timestamp)`` pairs for the redo stack (oldest first)."""
        return [(cmd.name, cmd._timestamp) for cmd in self._redo_stack]

    def snapshot(self) -> dict[str, object]:
        """Return a self-contained history snapshot suitable for ``HistoryModal``."""
        return {
            "undo": self.undo_stack_snapshot(),
            "redo": self.redo_stack_snapshot(),
            "can_undo": self.can_undo,
            "can_redo": self.can_redo,
            "undo_name": self.undo_name,
            "redo_name": self.redo_name,
        }

    def clear(self) -> None:
        """Drop both stacks (e.g. after switching or closing repositories)."""
        self._undo_stack.clear()
        self._redo_stack.clear()
        self.stack_changed.emit()


# ----- undo safety guards ----------------------------------------------------


def _current_head_oid(repo: RepositoryManager) -> str | None:
    """Return the resolved HEAD OID hex, or ``None`` when HEAD is unborn."""
    r = repo.repo
    if r.head_is_unborn:
        return None
    return str(r.head.target)


def _ensure_head_at(
    repo: RepositoryManager,
    expected: str | None,
    action: str,
    expected_ref: str | None = None,
) -> None:
    """Refuse ``action`` when HEAD moved since the operation ran."""
    if expected is None:
        return
    if expected_ref is not None:
        current_ref = None if repo.repo.head_is_unborn else repo.repo.head.name
        if current_ref != expected_ref:
            raise GitError(
                f"Cannot {action}: HEAD is on a different branch "
                f"(expected {expected_ref}, now {current_ref or 'unborn'}).",
            )
    current = _current_head_oid(repo)
    if current == expected:
        return
    cur = current[:7] if current else "unborn"
    raise GitError(
        f"Cannot {action}: HEAD has moved since the operation ran "
        f"(expected {expected[:7]}, now {cur}). "
        "Reconcile manually (e.g. via the Git CLI) first.",
    )


_UNSAFE_UNDO_STATUS_FLAGS = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED
    | pygit2.GIT_STATUS_INDEX_RENAMED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
    | pygit2.GIT_STATUS_WT_MODIFIED
    | pygit2.GIT_STATUS_WT_DELETED
    | pygit2.GIT_STATUS_WT_RENAMED
    | pygit2.GIT_STATUS_WT_TYPECHANGE
)


def _ensure_no_uncommitted_changes(
    repo: RepositoryManager,
    action: str,
    target: str | None = None,
) -> None:
    """Refuse a destructive ``action`` while the index/worktree is dirty."""
    if target is not None:
        ensure_safe_tree_update(repo, target, action)
        return
    repo.repo.index.read(force=True)
    dirty = [
        path
        for path, flags in repo.repo.status().items()
        if flags & _UNSAFE_UNDO_STATUS_FLAGS
    ]
    if not dirty:
        return
    n = len(dirty)
    preview = ", ".join(sorted(dirty)[:10])
    suffix = f" and {n - 10} more" if n > 10 else ""
    raise GitError(
        f"Cannot {action}: uncommitted changes in {n} file(s) would be "
        f"lost. Commit, stash or discard them first: {preview}{suffix}",
    )


# ----- commit ----------------------------------------------------------------


class CommitCommand(GitCommand):
    """Create a commit on ``HEAD``; undo via ``git reset --soft HEAD~1``.

    Uses ``stage_all=False`` because the staging panel manages the index
    explicitly. When ``author`` is omitted, resolves the configured author
    signature via :func:`git_py_cli.utils.config.load_author_signature`.
    """

    def __init__(
        self,
        repo: RepositoryManager,
        message: str,
        author: pygit2.Signature | None = None,
        committer: pygit2.Signature | None = None,
        *,
        config_path: Path | str | None = None,
    ) -> None:
        self._repo = repo
        self._message = message
        self._author = author
        self._committer = committer
        self._config_path = Path(config_path) if config_path is not None else None
        self._previous_head: str | None = None
        self.commit_sha: str | None = None
        self._ref: str | None = None

    def execute(self) -> None:
        if not self._message or not self._message.strip():
            raise GitError("Commit message must not be empty.")
        if self.commit_sha is not None:
            assert self._previous_head is not None and self._ref is not None
            move_commit_head(self._repo, self._ref, self._previous_head, self.commit_sha, redo=True)
            return
        r = self._repo.repo
        self._ref = None if r.head_is_unborn else r.head.name
        author = _resolve_author_signature(self._author, self._config_path)
        commit = commit_changes(
            self._repo,
            self._message,
            author=author,
            committer=self._committer,
            stage_all=False,
        )

        self.commit_sha = commit.sha
        self._previous_head = commit.parents[0] if commit.parents else None
        self.is_noop = self._previous_head is None

    def undo(self) -> None:
        if self._previous_head is None:
            return
        assert self._ref is not None and self.commit_sha is not None
        move_commit_head(self._repo, self._ref, self.commit_sha, self._previous_head)

    @property
    def name(self) -> str:
        first_line = self._message.splitlines()[0] if self._message else ""
        if len(first_line) > 50:
            first_line = first_line[:49] + "…"
        suffix = f": {first_line}" if first_line else ""
        return f"commit{suffix}"


# ----- branches --------------------------------------------------------------


class CheckoutCommand(GitCommand):
    """Switch branches, retaining both HEAD identities for a guarded undo."""

    def __init__(self, repo: RepositoryManager, target_branch: str) -> None:
        self._repo = repo
        self._target = target_branch
        self._previous_oid: str | None = None
        self._previous_branch: str | None = None
        self._new_oid: str | None = None
        self._new_ref: str | None = None

    def _checkout(self) -> dict | None:
        return checkout_branch(self._repo, self._target)

    def execute(self) -> None:
        r = self._repo.repo
        self._previous_oid = _current_head_oid(self._repo)
        self._previous_branch = None if r.head_is_unborn or r.head_is_detached else r.head.shorthand
        self._check_result(self._checkout())
        self._new_oid = _current_head_oid(self._repo)
        self._new_ref = r.head.name
        self.is_noop = self._previous_oid is None

    @staticmethod
    def _check_result(result: dict | None) -> None:
        if result is not None:
            paths = ", ".join(result["dirty_files"])
            raise DirtyWorkTreeError(f"Cannot check out with uncommitted changes: {paths}")

    def undo(self) -> None:
        if self._previous_oid is None:
            return
        _ensure_head_at(self._repo, self._new_oid, "undo checkout", self._new_ref)
        if self._previous_branch is None:
            result = checkout_commit(self._repo, self._previous_oid)
        else:
            result = checkout_branch(self._repo, self._previous_branch)
        self._check_result(result)

    @property
    def name(self) -> str:
        return f"checkout {self._target}"


class CheckoutCommitCommand(CheckoutCommand):
    """Check out a detached commit using the same safety checks as a branch."""

    def __init__(self, repo: RepositoryManager, sha: str) -> None:
        super().__init__(repo, sha)

    def _checkout(self) -> dict | None:
        return checkout_commit(self._repo, self._target)

    @property
    def name(self) -> str:
        return f"checkout {self._target[:7]}"


class CreateBranchCommand(GitCommand):
    """Create local branch ``name``; undo by deleting it."""

    def __init__(
        self,
        repo: RepositoryManager,
        name: str,
        target_sha: str | None = None,
    ) -> None:
        self._repo = repo
        self._name = name
        self._target_sha = target_sha
        self._existed_before = False

    def execute(self) -> None:
        existing = {b.name for b in self._repo.branches if not b.is_remote}
        self._existed_before = self._name in existing
        create_branch(self._repo, self._name, self._target_sha)

    def undo(self) -> None:
        if self._existed_before:
            return
        delete_branch(self._repo, self._name, force=True)

    @property
    def name(self) -> str:
        return f"create branch {self._name}"


class DeleteBranchCommand(GitCommand):
    """Delete local branch ``name``; undo by recreating it on its old target."""

    def __init__(self, repo: RepositoryManager, name: str, force: bool = False) -> None:
        self._repo = repo
        self._name = name
        self._force = force
        self._target_sha: str | None = None
        self._existed_before = False

    def execute(self) -> None:
        existing = {b.name for b in self._repo.branches if not b.is_remote}
        self._existed_before = self._name in existing
        if self._existed_before:
            branch = self._repo.repo.lookup_branch(self._name)
            self._target_sha = str(branch.target) if branch is not None else None
        delete_branch(self._repo, self._name, force=self._force)

    def undo(self) -> None:
        if not self._existed_before or self._target_sha is None:
            return
        create_branch(self._repo, self._name, self._target_sha)

    @property
    def name(self) -> str:
        return f"delete branch {self._name}"


class RenameBranchCommand(GitCommand):
    """Rename ``old_name`` to ``new_name``; undo by swapping the names back."""

    def __init__(
        self,
        repo: RepositoryManager,
        old_name: str,
        new_name: str,
        force: bool = False,
    ) -> None:
        self._repo = repo
        self._old_name = old_name
        self._new_name = new_name
        self._force = force

    def execute(self) -> None:
        rename_branch(self._repo, self._old_name, self._new_name, force=self._force)

    def undo(self) -> None:
        rename_branch(self._repo, self._new_name, self._old_name, force=True)

    @property
    def name(self) -> str:
        return f"rename branch {self._old_name} → {self._new_name}"


# ----- merge / rebase / cherry-pick / revert --------------------------------


class MergeCommand(GitCommand):
    """Merge ``source`` into ``target`` (or HEAD); undo by resetting or aborting."""

    def __init__(
        self,
        repo: RepositoryManager,
        source: str,
        target: str | None = None,
        message: str | None = None,
        no_ff: bool = False,
    ) -> None:
        self._repo = repo
        self._source = source
        self._target = target
        self._message = message
        self._no_ff = no_ff
        self._target_ref_name: str | None = None
        self._target_sha_before: str | None = None
        self._head_ref_name_before: str | None = None
        self._head_sha_before: str | None = None
        self._merge_oid: str | None = None
        self._expected_head_after: str | None = None
        self._expected_head_ref_after: str | None = None
        self._head_moved = False
        self._had_conflict_in_execute = False

    def execute(self) -> None:
        repo = self._repo.repo
        if repo.head_is_unborn:
            raise GitError("Cannot merge: HEAD is unborn.")
        target_name = self._target or (None if repo.head_is_detached else repo.head.shorthand)
        if target_name is None:
            raise GitError("merge_branch requires a target branch (HEAD is detached).")

        self._target_ref_name = f"refs/heads/{target_name}"
        try:
            target_ref = repo.lookup_reference(self._target_ref_name)
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Unknown target branch: {target_name!r}.") from exc
        self._target_sha_before = str(target_ref.target)
        self._head_ref_name_before = None
        self._head_sha_before = None
        if not repo.head_is_unborn and not repo.head_is_detached:
            self._head_ref_name_before = repo.head.name
            self._head_sha_before = str(repo.head.target)

        try:
            merge_branch(
                self._repo,
                self._source,
                target=self._target,
                message=self._message,
                no_ff=self._no_ff,
            )
        except MergeConflictError:
            self._had_conflict_in_execute = True
            self._merge_oid = None
            self._expected_head_after = _current_head_oid(self._repo)
            self._expected_head_ref_after = repo.head.name
            self._head_moved = False
            self.is_noop = False
            raise

        ref_after = repo.lookup_reference(self._target_ref_name)
        after_sha = str(ref_after.target)
        self._merge_oid = after_sha if after_sha != self._target_sha_before else None
        self._expected_head_after = _current_head_oid(self._repo)
        self._expected_head_ref_after = repo.head.name
        self._head_moved = (
            self._head_ref_name_before != (None if repo.head_is_detached else repo.head.name)
            or (
                self._head_sha_before is not None
                and not repo.head_is_unborn
                and str(repo.head.target) != self._head_sha_before
            )
        )
        self.is_noop = self._merge_oid is None and not self._head_moved

    def undo(self) -> None:
        if self._had_conflict_in_execute:
            _ensure_head_at(
                self._repo,
                self._target_sha_before,
                "undo the conflicted merge",
                self._target_ref_name,
            )
            if is_merge_in_progress(self._repo):
                abort_merge(self._repo)
            self._restore_previous_head()
            self._had_conflict_in_execute = False
            return
        if self._target_ref_name is None or self._target_sha_before is None:
            return
        repo = self._repo.repo
        target_ref = repo.lookup_reference(self._target_ref_name)
        if self._merge_oid is None and not self._head_moved:
            return

        if self._merge_oid is not None:
            current_target = str(target_ref.target)
            if current_target != self._merge_oid:
                raise GitError(
                    f"Cannot undo the merge: branch "
                    f"{self._target_ref_name.removeprefix('refs/heads/')!r} "
                    f"has moved since the merge (expected "
                    f"{self._merge_oid[:7]}, now {current_target[:7]}). "
                    "Reconcile manually (e.g. via the Git CLI) first.",
                )
        _ensure_head_at(
            self._repo,
            self._expected_head_after,
            "undo the merge",
            self._expected_head_ref_after,
        )
        destination = self._head_sha_before or self._target_sha_before
        if self._head_ref_name_before != self._target_ref_name:
            if self._head_ref_name_before is not None:
                destination = str(repo.lookup_reference(self._head_ref_name_before).target)
        _ensure_no_uncommitted_changes(self._repo, "undo the merge", destination)

        try:
            target_ref.set_target(self._target_sha_before)
            if self._head_ref_name_before is not None:
                repo.set_head(self._head_ref_name_before)
                repo.checkout_head(strategy=pygit2.GIT_CHECKOUT_FORCE)
            elif self._head_sha_before is not None:
                repo.create_reference_direct("HEAD", self._head_sha_before, force=True)
                repo.checkout_head(strategy=pygit2.GIT_CHECKOUT_FORCE)
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Failed to undo merge: {exc}") from exc

    def _restore_previous_head(self) -> None:
        """Restore the original branch after abort, protecting local files."""
        repo = self._repo.repo
        if self._head_ref_name_before is None:
            return
        try:
            current = None if repo.head_is_detached else repo.head.name
            if current != self._head_ref_name_before:
                destination = str(repo.lookup_reference(self._head_ref_name_before).target)
                ensure_safe_tree_update(self._repo, destination, "restore the original branch")
                repo.set_head(self._head_ref_name_before)
                repo.checkout_head(strategy=pygit2.GIT_CHECKOUT_FORCE)
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot restore the original branch: {exc}") from exc

    @property
    def name(self) -> str:
        suffix = f" into {self._target}" if self._target else ""
        return f"merge {self._source}{suffix}"


class AbortMergeCommand(GitCommand):
    """Cancel an in-progress merge without adding an undoable history entry."""

    is_noop = True

    def __init__(self, repo: RepositoryManager) -> None:
        self._repo = repo

    def execute(self) -> None:
        abort_merge(self._repo)

    def undo(self) -> None:
        pass

    @property
    def name(self) -> str:
        return "abort merge"


class RebaseCommand(GitCommand):
    """Rebase the current branch onto ``upstream``; undo by aborting or resetting."""

    def __init__(self, repo: RepositoryManager, upstream: str) -> None:
        self._repo = repo
        self._upstream = upstream
        self._previous_head: str | None = None
        self._previous_head_was_detached: bool = False
        self._new_head: str | None = None
        self._new_head_ref: str | None = None

    def execute(self) -> None:
        pygit2_repo = self._repo.repo
        if not pygit2_repo.head_is_unborn:
            self._previous_head = str(pygit2_repo.head.target)
            self._previous_head_was_detached = pygit2_repo.head_is_detached
        rebase_branch(self._repo, self._upstream)
        self._new_head = _current_head_oid(self._repo)
        self._new_head_ref = self._repo.repo.head.name

    def undo(self) -> None:
        if is_rebase_in_progress(self._repo):
            abort_rebase(self._repo)
            return
        if self._previous_head is None:
            return
        _ensure_head_at(self._repo, self._new_head, "undo the rebase", self._new_head_ref)
        _ensure_no_uncommitted_changes(self._repo, "undo the rebase", self._previous_head)
        reset(self._repo, self._previous_head, mode="hard")

    @property
    def name(self) -> str:
        return f"rebase onto {self._upstream}"


class AbortRebaseCommand(GitCommand):
    """Cancel an in-progress rebase without adding an undoable history entry."""

    is_noop = True

    def __init__(self, repo: RepositoryManager) -> None:
        self._repo = repo

    def execute(self) -> None:
        abort_rebase(self._repo)

    def undo(self) -> None:
        pass

    @property
    def name(self) -> str:
        return "abort rebase"


class CherryPickCommand(GitCommand):
    """Cherry-pick ``sha`` onto the current HEAD; undo the touched index paths."""

    def __init__(
        self,
        repo: RepositoryManager,
        sha: str,
        *,
        auto_commit: bool = False,
    ) -> None:
        self._repo = repo
        self._sha = sha
        self._auto_commit = auto_commit
        self._previous_head: str | None = None
        self._previous_head_was_detached: bool = False
        self._index_paths: dict[str, int] = {}
        self._index_entries: dict[str, tuple[str, int] | None] = {}
        self._index_captured = False

    def _capture_index(self) -> None:
        if self._index_captured:
            return
        status = self._repo.repo.status()
        self._index_paths = {path: int(flag) for path, flag in status.items()}
        self._index_entries = {
            path: snapshot_index_entry(self._repo, path)
            for path in self._index_paths
        }
        self._index_captured = True

    def _restore_index(self) -> None:
        for path, entry in self._index_entries.items():
            restore_index_entry(self._repo, path, entry)

    def execute(self) -> None:
        self._capture_index()
        pygit2_repo = self._repo.repo
        if not pygit2_repo.head_is_unborn:
            self._previous_head = str(pygit2_repo.head.target)
            self._previous_head_was_detached = pygit2_repo.head_is_detached
        cherry_pick(self._repo, self._sha, create_commit=self._auto_commit)

    def undo(self) -> None:
        if self._previous_head is None:
            return
        reset(self._repo, self._previous_head, mode="mixed")
        self._restore_index()

    @property
    def name(self) -> str:
        short = self._sha[:7] if len(self._sha) >= 7 else self._sha
        return f"cherry-pick {short}"


class DropCommitCommand(GitCommand):
    """Drop ``sha`` from the current branch; undo by aborting or resetting."""

    def __init__(self, repo: RepositoryManager, sha: str) -> None:
        self._repo = repo
        self._sha = sha
        self._previous_head: str | None = None
        self._new_head: str | None = None
        self._new_head_ref: str | None = None

    def execute(self) -> None:
        pygit2_repo = self._repo.repo
        if not pygit2_repo.head_is_unborn:
            self._previous_head = str(pygit2_repo.head.target)
        drop_commit(self._repo, self._sha)
        self._new_head = _current_head_oid(self._repo)
        self._new_head_ref = self._repo.repo.head.name

    def undo(self) -> None:
        if is_rebase_in_progress(self._repo):
            abort_rebase(self._repo)
            return
        if self._previous_head is None:
            return
        _ensure_head_at(self._repo, self._new_head, "undo the drop", self._new_head_ref)
        _ensure_no_uncommitted_changes(self._repo, "undo the drop", self._previous_head)
        reset(self._repo, self._previous_head, mode="hard")

    @property
    def name(self) -> str:
        short = self._sha[:7] if len(self._sha) >= 7 else self._sha
        return f"drop commit {short}"


class EditCommitMessageCommand(GitCommand):
    """Rewrite a commit message and undo by restoring only the original branch ref."""

    def __init__(self, repo: RepositoryManager, sha: str, message: str) -> None:
        self._repo = repo
        self._sha = sha
        self._message = message
        self._previous_head: str | None = None
        self._new_head: str | None = None
        self._new_head_ref: str | None = None

    def execute(self) -> None:
        self._previous_head = _current_head_oid(self._repo)
        edit_commit_message(self._repo, self._sha, self._message)
        self._new_head = _current_head_oid(self._repo)
        self._new_head_ref = self._repo.repo.head.name

    def undo(self) -> None:
        if self._previous_head is None:
            return
        _ensure_head_at(
            self._repo, self._new_head, "undo the message edit", self._new_head_ref,
        )
        try:
            self._repo.repo.head.set_target(
                self._previous_head, "undo: restore pre-reword tip",
            )
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Failed to undo message edit: {exc}") from exc

    @property
    def name(self) -> str:
        return f"edit message {self._sha[:7]}"


class SquashCommitsCommand(GitCommand):
    """Squash a contiguous chain of commits; undo by resetting."""

    def __init__(self, repo: RepositoryManager, shas: list[str], message: str) -> None:
        self._repo = repo
        self._shas = list(shas)
        self._message = message
        self._previous_head: str | None = None
        self._new_head: str | None = None
        self._new_head_ref: str | None = None
        self._was_tip = False

    def execute(self) -> None:
        pygit2_repo = self._repo.repo
        self._was_tip = False
        if not pygit2_repo.head_is_unborn:
            self._previous_head = str(pygit2_repo.head.target)
            try:
                top = pygit2_repo.revparse_single(self._shas[0]).peel(pygit2.Commit)
                self._was_tip = top.id == pygit2_repo.head.target
            except (KeyError, ValueError, pygit2.GitError, IndexError):
                self._was_tip = False
        squash_commits(self._repo, self._shas, self._message)
        self._new_head = _current_head_oid(self._repo)
        self._new_head_ref = self._repo.repo.head.name

    def undo(self) -> None:
        if is_rebase_in_progress(self._repo):
            abort_rebase(self._repo)
            return
        if self._previous_head is None:
            return
        _ensure_head_at(self._repo, self._new_head, "undo the squash", self._new_head_ref)
        if self._was_tip:
            try:
                self._repo.repo.head.set_target(
                    self._previous_head,
                    "undo: restore pre-squash tip",
                )
            except (KeyError, ValueError, pygit2.GitError) as exc:
                raise GitError(f"Failed to undo squash: {exc}") from exc
            return
        _ensure_no_uncommitted_changes(self._repo, "undo the squash", self._previous_head)
        reset(self._repo, self._previous_head, mode="hard")

    @property
    def name(self) -> str:
        return f"squash {len(self._shas)} commits"


class RevertCommitCommand(GitCommand):
    """Create a revert commit and retain its result for safe Undo/Redo."""

    def __init__(
        self,
        repo: RepositoryManager,
        sha: str,
        *,
        author: pygit2.Signature | None = None,
        mainline: int = 0,
        config_path: Path | str | None = None,
    ) -> None:
        self._repo = repo
        self._sha = sha
        self._author = author
        self._mainline = mainline
        self._config_path = Path(config_path) if config_path is not None else None
        self._previous_head: str | None = None
        self._new_head: str | None = None
        self._head_ref: str | None = None

    def execute(self) -> None:
        if self._new_head is not None:
            _ensure_head_at(self._repo, self._previous_head, "redo the revert", self._head_ref)
            _ensure_no_uncommitted_changes(self._repo, "redo the revert", self._new_head)
            reset(self._repo, self._new_head, mode="hard")
            return
        self._previous_head = _current_head_oid(self._repo)
        if self._previous_head is not None:
            self._head_ref = self._repo.repo.head.name
        author = _resolve_author_signature(self._author, self._config_path)
        result = revert_commit(
            self._repo, self._sha, author=author, mainline=self._mainline,
        )
        self._new_head = result.sha

    def undo(self) -> None:
        if self._previous_head is None or self._new_head is None:
            return
        _ensure_head_at(self._repo, self._new_head, "undo the revert", self._head_ref)
        _ensure_no_uncommitted_changes(self._repo, "undo the revert", self._previous_head)
        reset(self._repo, self._previous_head, mode="hard")

    @property
    def name(self) -> str:
        return f"revert commit {self._sha[:7]}"


class AbortRevertCommand(GitCommand):
    """Cancel an unfinished revert without adding an undoable history entry."""

    is_noop = True

    def __init__(self, repo: RepositoryManager) -> None:
        self._repo = repo

    def execute(self) -> None:
        abort_revert(self._repo)

    def undo(self) -> None:
        pass

    @property
    def name(self) -> str:
        return "abort revert"


class RevertCommand(GitCommand):
    """Revert ``sha`` into index/worktree; undo by resetting ``--mixed``."""

    def __init__(self, repo: RepositoryManager, sha: str) -> None:
        self._repo = repo
        self._sha = sha
        self._previous_head: str | None = None
        self._previous_head_was_detached: bool = False
        self._index_paths: dict[str, int] = {}
        self._index_entries: dict[str, tuple[str, int] | None] = {}
        self._index_captured = False

    def _capture_index(self) -> None:
        if self._index_captured:
            return
        status = self._repo.repo.status()
        self._index_paths = {path: int(flag) for path, flag in status.items()}
        self._index_entries = {
            path: snapshot_index_entry(self._repo, path)
            for path in self._index_paths
        }
        self._index_captured = True

    def _restore_index(self) -> None:
        for path, entry in self._index_entries.items():
            restore_index_entry(self._repo, path, entry)

    def execute(self) -> None:
        self._capture_index()
        pygit2_repo = self._repo.repo
        if not pygit2_repo.head_is_unborn:
            self._previous_head = str(pygit2_repo.head.target)
            self._previous_head_was_detached = pygit2_repo.head_is_detached
        revert(self._repo, self._sha)

    def undo(self) -> None:
        if self._previous_head is None:
            return
        reset(self._repo, self._previous_head, mode="mixed")
        self._restore_index()

    @property
    def name(self) -> str:
        short = self._sha[:7] if len(self._sha) >= 7 else self._sha
        return f"revert {short}"


# ----- remotes: push / pull / fetch / add / remove ---------------------------


class PushCommand(GitCommand):
    """Push ``refspec`` to ``remote_name`` (one-way; ``is_noop = True``)."""

    is_noop = True

    def __init__(
        self,
        repo: RepositoryManager,
        remote_name: str = "origin",
        refspec: str | None = None,
        callbacks: pygit2.RemoteCallbacks | None = None,
        ssh_key_path: str | None = None,
        timeout: float = DEFAULT_PUSH_TIMEOUT_SECONDS,
    ) -> None:
        self._repo = repo
        self._remote_name = remote_name
        self._refspec = refspec
        self._callbacks = callbacks
        self._ssh_key_path = ssh_key_path
        self._timeout = timeout

    def execute(self) -> None:
        push(
            self._repo,
            self._remote_name,
            self._refspec,
            callbacks=self._callbacks,
            ssh_key_path=self._ssh_key_path,
            timeout=self._timeout,
        )

    def undo(self) -> None:
        return

    @property
    def name(self) -> str:
        spec = self._refspec or "HEAD"
        return f"push {self._remote_name}/{spec}"


class PullCommand(GitCommand):
    """Fetch + merge ``refspec`` from ``remote_name`` into HEAD."""

    def __init__(
        self,
        repo: RepositoryManager,
        remote_name: str = "origin",
        refspec: str | None = None,
        callbacks: pygit2.RemoteCallbacks | None = None,
        ssh_key_path: str | None = None,
    ) -> None:
        self._repo = repo
        self._remote_name = remote_name
        self._refspec = refspec
        self._callbacks = callbacks
        self._ssh_key_path = ssh_key_path
        self._previous_head: str | None = None
        self._new_head: str | None = None
        self._new_head_ref: str | None = None
        self._head_moved = False
        self._had_conflict_in_execute = False

    def execute(self) -> None:
        pygit2_repo = self._repo.repo
        if not pygit2_repo.head_is_unborn:
            self._previous_head = str(pygit2_repo.head.target)
        else:
            self._previous_head = None
        try:
            pull(
                self._repo,
                self._remote_name,
                self._refspec,
                callbacks=self._callbacks,
                ssh_key_path=self._ssh_key_path,
            )
        except MergeConflictError:
            self._had_conflict_in_execute = True
            self._head_moved = False
            self.is_noop = False
            raise
        self._new_head = _current_head_oid(self._repo)
        self._new_head_ref = None if pygit2_repo.head_is_unborn else pygit2_repo.head.name
        if self._previous_head is None:
            self._head_moved = False
        else:
            try:
                self._head_moved = str(pygit2_repo.head.target) != self._previous_head
            except pygit2.GitError:
                self._head_moved = False

    def undo(self) -> None:
        if getattr(self, "_had_conflict_in_execute", False):
            if is_merge_in_progress(self._repo):
                abort_merge(self._repo)
            self._had_conflict_in_execute = False
            return
        if self._previous_head is None or not self._head_moved:
            return
        _ensure_head_at(self._repo, self._new_head, "undo the pull", self._new_head_ref)
        _ensure_no_uncommitted_changes(self._repo, "undo the pull", self._previous_head)
        reset(self._repo, self._previous_head, mode="hard")

    @property
    def name(self) -> str:
        spec = self._refspec or "HEAD"
        return f"pull {self._remote_name}/{spec}"


class FetchCommand(GitCommand):
    """Fetch ``refspec`` from ``remote_name`` (``is_noop = True``)."""

    is_noop = True

    def __init__(
        self,
        repo: RepositoryManager,
        remote_name: str = "origin",
        refspec: str | None = None,
        callbacks: pygit2.RemoteCallbacks | None = None,
        ssh_key_path: str | None = None,
    ) -> None:
        self._repo = repo
        self._remote_name = remote_name
        self._refspec = refspec
        self._callbacks = callbacks
        self._ssh_key_path = ssh_key_path

    def execute(self) -> None:
        fetch(
            self._repo,
            self._remote_name,
            [self._refspec] if self._refspec else None,
            callbacks=self._callbacks,
            ssh_key_path=self._ssh_key_path,
        )

    def undo(self) -> None:
        return

    @property
    def name(self) -> str:
        spec = self._refspec or "all"
        return f"fetch {self._remote_name}/{spec}"


class FetchAndCheckoutCommand(GitCommand):
    """Fetch and update one tracking branch without touching other local refs."""

    def __init__(
        self,
        repo: RepositoryManager,
        remote_branch: str,
        *,
        force: bool = False,
        ssh_key_path: str | None = None,
    ) -> None:
        self._repo = repo
        self._remote_branch = remote_branch
        self._force = force
        self._ssh_key_path = ssh_key_path
        self._previous_ref: str | None = None
        self._previous_oid: str | None = None
        self._local_oid: str | None = None
        self._local_upstream: str | None = None
        self._new_head: str | None = None
        self.diverged = False

    @property
    def name(self) -> str:
        verb = "reset to" if self._force else "fetch and checkout"
        return f"{verb} {self._remote_branch}"

    def execute(self) -> None:
        if "/" not in self._remote_branch:
            raise InvalidRefError(f"Not a remote branch: {self._remote_branch!r}")
        remote, local_name = self._remote_branch.split("/", 1)
        fetch(
            self._repo,
            remote,
            [f"+refs/heads/{local_name}:refs/remotes/{remote}/{local_name}"],
            ssh_key_path=self._ssh_key_path,
        )
        r = self._repo.repo
        self._previous_ref = r.head.name if not r.head_is_unborn else None
        self._previous_oid = _current_head_oid(self._repo)
        local = r.lookup_branch(local_name)
        self._local_oid = str(local.target) if local is not None else None
        self._local_upstream = (
            local.upstream.shorthand
            if local is not None and local.upstream is not None
            else None
        )
        self.diverged = checkout_fetched_branch(
            self._repo, self._remote_branch, force=self._force,
        )
        self._new_head = _current_head_oid(self._repo)

    def undo(self) -> None:
        if self._previous_oid is None:
            raise GitError("Cannot restore an unborn branch after remote checkout.")
        r = self._repo.repo
        local_name = self._remote_branch.split("/", 1)[1]
        local_ref = f"refs/heads/{local_name}"
        _ensure_head_at(self._repo, self._new_head, "undo remote checkout", local_ref)
        destination = self._previous_oid
        if self._previous_ref not in (local_ref, "HEAD", None):
            destination = str(r.lookup_reference(self._previous_ref).target)
        ensure_safe_tree_update(self._repo, destination, "undo remote checkout")
        try:
            r.checkout_tree(
                r[pygit2.Oid(hex=destination)],
                strategy=pygit2.GIT_CHECKOUT_FORCE,
            )
            local = r.lookup_branch(local_name)
            if self._local_oid is not None and local is not None:
                local.set_target(self._local_oid)
                local.upstream = (
                    r.lookup_branch(self._local_upstream, pygit2.GIT_BRANCH_REMOTE)
                    if self._local_upstream is not None
                    else None
                )
            r.set_head(
                pygit2.Oid(hex=destination)
                if self._previous_ref == "HEAD" or self._previous_ref is None
                else self._previous_ref,
            )
            if self._local_oid is None and local is not None:
                local.delete()
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot undo remote checkout: {exc}") from exc


class AddRemoteCommand(GitCommand):
    """Add a remote; undo by removing it."""

    def __init__(self, repo: RepositoryManager, name: str, url: str) -> None:
        self._repo = repo
        self._name = name
        self._url = url
        self._existed_before = False

    def execute(self) -> None:
        existing = {r.name for r in list_remotes(self._repo)}
        self._existed_before = self._name in existing
        add_remote(self._repo, self._name, self._url)

    def undo(self) -> None:
        if self._existed_before:
            return
        remove_remote(self._repo, self._name)

    @property
    def name(self) -> str:
        return f"add remote {self._name}"


class RemoveRemoteCommand(GitCommand):
    """Remove a remote; undo by re-adding it with the original URL."""

    def __init__(self, repo: RepositoryManager, name: str) -> None:
        self._repo = repo
        self._name = name
        self._saved_url: str | None = None
        self._existed_before = False

    def execute(self) -> None:
        remotes = list_remotes(self._repo)
        self._existed_before = False
        self._saved_url = None
        for r in remotes:
            if r.name == self._name:
                self._existed_before = True
                self._saved_url = r.url
                break
        remove_remote(self._repo, self._name)

    def undo(self) -> None:
        if not self._existed_before or not self._saved_url:
            return
        add_remote(self._repo, self._name, self._saved_url)

    @property
    def name(self) -> str:
        return f"remove remote {self._name}"


# ----- stash: push / pop / apply / drop --------------------------------------


def _undo_stash_push(repo: RepositoryManager, oid: str | None) -> None:
    if oid is None:
        return
    index = find_stash_index_by_oid(repo, oid)
    if index is None:
        raise GitError(f"Stash entry {oid[:12]} no longer exists.")
    stash_pop(repo, index, reinstate_index=True)


class StashPushCommand(GitCommand):
    """Push the current worktree changes onto the stash list."""

    def __init__(
        self,
        repo: RepositoryManager,
        message: str = "WIP",
        include_untracked: bool = True,
    ) -> None:
        self._repo = repo
        self._message = message
        self._include_untracked = include_untracked
        self._stash_oid_at_saved: str | None = None

    def execute(self) -> None:
        self._stash_oid_at_saved = stash_push(
            self._repo,
            self._message,
            include_untracked=self._include_untracked,
        )

        self.is_noop = self._stash_oid_at_saved is None

    def undo(self) -> None:
        _undo_stash_push(self._repo, self._stash_oid_at_saved)

    @property
    def name(self) -> str:
        label = (self._message or "WIP").splitlines()[0]
        if len(label) > 40:
            label = label[:39] + "…"
        return f"stash push: {label}"


class StashApplyCommand(GitCommand):
    """Apply one stash and remember the affected paths on both sides of the operation."""

    _pop = False

    def __init__(self, repo: RepositoryManager, index: int = 0) -> None:
        self._repo = repo
        self._index = index
        self._oid: str | None = None
        self._message = "WIP"
        self._before: dict[str, PathSnapshot] = {}
        self._after: dict[str, PathSnapshot] = {}
        self._head: str | None = None
        self._ref: str | None = None

    def execute(self) -> None:
        if self._oid is None:
            index = self._index
            self._oid = stash_oid_at(self._repo, index)
        else:
            index = find_stash_index_by_oid(self._repo, self._oid)
        if self._oid is None or index is None:
            raise GitError("The selected stash no longer exists.")
        paths = stash_affected_paths(self._repo, index)
        self._before = snapshot_paths(self._repo, paths)
        self._head = _current_head_oid(self._repo)
        self._ref = self._repo.repo.head.name
        if self._pop:
            self._message = self._repo.stash_list[index].message
        stash_apply(self._repo, index)
        self._after = snapshot_paths(self._repo, paths)
        if self._pop:
            index = find_stash_index_by_oid(self._repo, self._oid)
            if index is not None:
                stash_drop(self._repo, index)

    def undo(self) -> None:
        _ensure_head_at(self._repo, self._head, "undo stash", self._ref)
        if self._pop and self._oid is not None:
            if snapshot_paths(self._repo, self._after) != self._after:
                raise GitError("Cannot undo stash pop: an affected file or index entry changed.")
            if find_stash_index_by_oid(self._repo, self._oid) is None:
                restore_stash(self._repo, self._oid, self._message)
        restore_paths(self._repo, self._before, self._after)

    @property
    def name(self) -> str:
        verb = "pop" if self._pop else "apply"
        return f"stash {verb} @{{{self._index}}}"


class StashPopCommand(StashApplyCommand):
    """Keep the saved entry reachable until the post-apply snapshot is complete."""

    _pop = True


class StashDropCommand(GitCommand):
    """Drop the stash at ``index``; undo via ``git stash store``."""

    def __init__(self, repo: RepositoryManager, index: int = 0) -> None:
        self._repo = repo
        self._index = index
        self._captured_oid: str | None = None
        self._captured_message: str | None = None

    def execute(self) -> None:
        self._captured_oid = stash_oid_at(self._repo, self._index)
        if self._captured_oid is not None:
            try:
                for idx, entry in enumerate(self._repo.repo.listall_stashes()):
                    if idx == self._index:
                        raw = entry.message.strip()
                        if ": " in raw:
                            self._captured_message = raw.split(": ", 1)[1]
                        else:
                            self._captured_message = raw
                        break
            except (pygit2.GitError, KeyError):
                self._captured_message = None
        stash_drop(self._repo, self._index)

    def undo(self) -> None:
        if self._captured_oid is None:
            return
        if not self._captured_message:
            self._captured_message = "WIP (restored)"
        try:
            restore_stash(self._repo, self._captured_oid, self._captured_message)
        except Exception:
            pass  # best-effort

    @property
    def name(self) -> str:
        return f"stash drop @{{{self._index}}}"


class StashPushStagedCommand(GitCommand):
    """Stash only the staged (index) changes; undo pops or drops that stash."""

    def __init__(self, repo: RepositoryManager, message: str = "WIP staged") -> None:
        self._repo = repo
        self._message = message
        self._pushed_oid: str | None = None

    def execute(self) -> None:
        self._pushed_oid = stash_push_staged(self._repo, self._message)

        self.is_noop = self._pushed_oid is None

    def undo(self) -> None:
        _undo_stash_push(self._repo, self._pushed_oid)

    @property
    def name(self) -> str:
        return "stash push (staged only)"


class StashSingleFileCommand(GitCommand):
    """Stash changes for a single file; undo pops or drops that stash."""

    def __init__(self, repo: RepositoryManager, path: str) -> None:
        self._repo = repo
        self._path = path
        self._pushed_oid: str | None = None

    def execute(self) -> None:
        self._pushed_oid = stash_push(
            self._repo,
            message=f"WIP: {self._path}",
            paths=[self._path],
        )

        self.is_noop = self._pushed_oid is None

    def undo(self) -> None:
        _undo_stash_push(self._repo, self._pushed_oid)

    @property
    def name(self) -> str:
        return f"stash {self._path}"


# ----- worktree / tracking / ignore ------------------------------------------


class DiscardFileCommand(GitCommand):
    """Discard only unstaged content, with a guarded worktree backup for undo."""

    def __init__(
        self,
        repo: RepositoryManager,
        path: str,
        *,
        max_backup_bytes: int | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        self._repo = repo
        self._path = path
        self._head: str | None = None
        self._ref: str | None = None
        self._before: dict[str, PathSnapshot] = {}
        self._after: dict[str, PathSnapshot] = {}
        if max_backup_bytes is None:
            cfg_path = Path(config_path) if config_path is not None else default_config_path()
            max_backup_bytes = load_config(cfg_path)["discard_file_max_backup_bytes"]
        if type(max_backup_bytes) is not int or max_backup_bytes < 0:
            raise ValueError("max_backup_bytes must be a non-negative integer")
        self._max_backup_bytes = max_backup_bytes

    def execute(self) -> None:
        if self._before:
            _ensure_head_at(self._repo, self._head, "redo discard", self._ref)
            restore_paths(self._repo, self._after, self._before)
            return
        self._head = _current_head_oid(self._repo)
        self._ref = self._repo.repo.head.name if self._head is not None else None
        before = snapshot_paths(self._repo, [self._path], limit=self._max_backup_bytes)
        state = before[self._path]
        if state.index is None:
            after = {self._path: PathSnapshot(None, None)}
            restore_paths(self._repo, after, before)
        else:
            discard_file(self._repo, self._path)
            after = snapshot_paths(self._repo, [self._path])
        self._before, self._after = before, after
        self.is_noop = before == after

    def undo(self) -> None:
        _ensure_head_at(self._repo, self._head, "undo discard", self._ref)
        restore_paths(self._repo, self._before, self._after)

    @property
    def name(self) -> str:
        return f"discard {self._path}"


class DiscardChangesCommand(GitCommand):
    """Discard all uncommitted changes in the working tree (``is_noop = True``)."""

    is_noop = True

    def __init__(self, repo: RepositoryManager) -> None:
        self._repo = repo

    def execute(self) -> None:
        with unwrap(self._repo) as r:
            if r.is_bare or r.head_is_unborn:
                return
        discard_changes(self._repo)

    def undo(self) -> None:
        pass

    @property
    def name(self) -> str:
        return "discard changes"


class StopTrackingCommand(GitCommand):
    """Remove selected ignored files from the index, keeping working copies."""

    def __init__(self, repo: RepositoryManager, paths: list[str]) -> None:
        self._repo = repo
        self._paths = list(dict.fromkeys(paths))
        self._snapshot: TrackingSnapshot | None = None

    def execute(self) -> None:
        snapshot = self._snapshot or snapshot_tracking(self._repo, self._paths)
        set_tracking(self._repo, snapshot, tracked=False)
        self._snapshot = snapshot

    def undo(self) -> None:
        if self._snapshot is not None:
            set_tracking(self._repo, self._snapshot, tracked=True)

    @property
    def name(self) -> str:
        return (
            f"stop tracking {self._paths[0]}"
            if len(self._paths) == 1
            else f"stop tracking {len(self._paths)} files"
        )


class IgnoreCommand(GitCommand):
    """Add a pattern to ``.gitignore``; undo removes the added trailing line."""

    def __init__(self, repo: RepositoryManager, pattern: str) -> None:
        self._repo = repo
        self._pattern = pattern
        self._added = False

    def execute(self) -> None:
        already_present = False
        with unwrap(self._repo) as r:
            workdir = r.workdir
        if workdir is not None:
            gitignore_path = Path(workdir) / ".gitignore"
            if gitignore_path.exists():
                try:
                    already_present = self._pattern in gitignore_path.read_text(
                        encoding="utf-8",
                    ).splitlines()
                except OSError:
                    already_present = False
        add_to_gitignore(self._repo, self._pattern)
        self._added = not already_present
        self.is_noop = already_present

    def undo(self) -> None:
        if not self._added:
            return
        with unwrap(self._repo) as r:
            workdir = r.workdir
            if workdir is None:
                return
        gitignore_path = Path(workdir) / ".gitignore"
        if not gitignore_path.exists():
            return
        try:
            lines = gitignore_path.read_text(encoding="utf-8").splitlines()
            if lines and lines[-1] == self._pattern:
                gitignore_path.write_text(
                    "\n".join(lines[:-1]) + ("\n" if len(lines) > 1 else ""),
                    encoding="utf-8",
                )
        except OSError:
            pass
        self._added = False

    @property
    def name(self) -> str:
        return f"ignore {self._pattern}"


# ----- tags ------------------------------------------------------------------


class CreateTagCommand(GitCommand):
    """Create a tag (lightweight or annotated); undo by deleting it."""

    def __init__(
        self,
        repo: RepositoryManager,
        name: str,
        target_sha: str,
        message: str | None = None,
        tagger: pygit2.Signature | None = None,
        *,
        config_path: Path | str | None = None,
    ) -> None:
        self._repo = repo
        self._name = name
        self._target_sha = target_sha
        self._message = message
        self._tagger = tagger
        self._config_path = Path(config_path) if config_path is not None else None
        self._created_oid: str | None = None

    def execute(self) -> None:
        tagger = self._tagger
        if self._message is not None and tagger is None:
            tagger = _resolve_author_signature(None, self._config_path)
        self._created_oid = create_tag(
            self._repo, self._name, self._target_sha, self._message, tagger,
        )

    def undo(self) -> None:
        if self._created_oid is None:
            return
        delete_tag(
            self._repo, self._name, expected_target=self._created_oid, missing_ok=True,
        )

    @property
    def name(self) -> str:
        suffix = " (annotated)" if self._message is not None else ""
        return f"create tag {self._name}{suffix}"


class DeleteTagCommand(GitCommand):
    """Delete a tag (lightweight or annotated); undo by recreating it."""

    def __init__(self, repo: RepositoryManager, name: str) -> None:
        self._repo = repo
        self._name = name
        self._target_sha: str | None = None
        self._is_annotated: bool = False
        self._message: str | None = None
        self._tagger: pygit2.Signature | None = None

    def execute(self) -> None:
        self._capture_existing_tag()
        delete_tag(self._repo, self._name)

    def _capture_existing_tag(self) -> None:
        self._target_sha = None
        self._is_annotated = False
        self._message = None
        self._tagger = None
        with unwrap(self._repo) as r:
            ref_name = f"refs/tags/{self._name}"
            try:
                ref = r.lookup_reference(ref_name)
                obj = r[ref.target]
            except (KeyError, ValueError, pygit2.GitError):
                return
            if obj.type == pygit2.GIT_OBJECT_TAG:
                tag: pygit2.Tag = obj
                self._is_annotated = True
                self._message = tag.message if tag.message is not None else ""
                if tag.tagger is not None:
                    t = tag.tagger
                    self._tagger = pygit2.Signature(t.name, t.email, t.time, t.offset)
                try:
                    self._target_sha = str(tag.peel(pygit2.Commit).id)
                except (KeyError, ValueError, pygit2.GitError):
                    target = tag.target
                    self._target_sha = str(target.id if hasattr(target, "id") else target)
            else:
                self._is_annotated = False
                self._target_sha = str(obj.id)

    def undo(self) -> None:
        if self._target_sha is None:
            return
        if self._is_annotated:
            create_tag(
                self._repo,
                self._name,
                self._target_sha,
                message=self._message if self._message is not None else "",
                tagger=self._tagger,
            )
        else:
            create_tag(self._repo, self._name, self._target_sha)

    @property
    def name(self) -> str:
        return f"delete tag {self._name}"


__all__ = [
    "AbortMergeCommand",
    "AbortRebaseCommand",
    "AbortRevertCommand",
    "AddRemoteCommand",
    "CheckoutCommand",
    "CheckoutCommitCommand",
    "CherryPickCommand",
    "CommandProcessor",
    "CommitCommand",
    "CreateBranchCommand",
    "CreateTagCommand",
    "DeleteBranchCommand",
    "DeleteTagCommand",
    "DiscardChangesCommand",
    "DiscardFileCommand",
    "DropCommitCommand",
    "EditCommitMessageCommand",
    "FetchAndCheckoutCommand",
    "FetchCommand",
    "GitCommand",
    "IgnoreCommand",
    "MergeCommand",
    "PullCommand",
    "PushCommand",
    "RebaseCommand",
    "RemoveRemoteCommand",
    "RenameBranchCommand",
    "RepairFileStatusCommand",
    "RevertCommand",
    "RevertCommitCommand",
    "SquashCommitsCommand",
    "StashApplyCommand",
    "StashDropCommand",
    "StashPopCommand",
    "StashPushCommand",
    "StashPushStagedCommand",
    "StashSingleFileCommand",
    "StopTrackingCommand",
]
