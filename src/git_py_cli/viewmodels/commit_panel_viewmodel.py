"""ViewModel for the working-tree (WIP) staging and commit-message panel.

Holds:

* ``file_changes`` — current working-tree + index status.
* ``staged_files`` / ``staged_files_detailed`` / ``unstaged_files`` —
  side-specific index and worktree status derived from raw ``pygit2`` status
  bitfields (a partially staged file appears in both lists).
* ``commit_summary`` / ``commit_description`` — commit message drafts that are
  preserved across status refreshes (:meth:`apply_status_data` /
  :meth:`refresh_status`) and cleared on repository switch or explicit clear.

All index mutations delegate to :mod:`git_py_cli.core.operations`; this
ViewModel never touches ``pygit2.Index`` directly and excludes diff viewing,
AI generation, image previews, and inline file editing.
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pygit2

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.models import FileChange, FileStatus
from git_py_cli.core.operations import (
    stage_file as op_stage_file,
)
from git_py_cli.core.operations import (
    stage_files as op_stage_files,
)
from git_py_cli.core.operations import (
    unstage_file as op_unstage_file,
)
from git_py_cli.core.operations import (
    unstage_files as op_unstage_files,
)
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.utils.events import Event

# Bitmask of pygit2 status flags indicating changes recorded in the index.
_STAGED_FLAGS = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED
    | pygit2.GIT_STATUS_INDEX_RENAMED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
)

# Bitmask of pygit2 status flags indicating working-tree changes not yet staged.
_UNSTAGED_FLAGS = (
    pygit2.GIT_STATUS_WT_NEW
    | pygit2.GIT_STATUS_WT_MODIFIED
    | pygit2.GIT_STATUS_WT_DELETED
    | pygit2.GIT_STATUS_WT_RENAMED
    | pygit2.GIT_STATUS_WT_TYPECHANGE
)


class CommitPanelViewModel:
    """State and verb methods for the WIP staging and commit-message panel."""

    def __init__(self) -> None:
        self.file_changes_changed: Event = Event()
        """Emitted whenever the status snapshot is replaced."""

        self.staged_files_changed: Event = Event[list[str]]()
        """Emitted with the sorted list of currently staged paths."""

        self.commit_summary_changed: Event = Event[str]()
        """Emitted when ``commit_summary`` changes."""

        self.commit_description_changed: Event = Event[str]()
        """Emitted when ``commit_description`` changes."""

        self.commit_message_changed: Event = Event[str]()
        """Emitted with the combined commit message (summary + description)."""

        self.error_occurred: Event = Event[str]()
        """Emitted when reading status or mutating staging fails."""

        self._repo: RepositoryManager | None = None
        self._file_changes: list[FileChange] = []
        self._raw_status: dict[str, int] = {}
        self._staged_files: set[str] = set()
        self._commit_summary: str = ""
        self._commit_description: str = ""

    # ----- read-only state ---------------------------------------------

    def repository_manager(self) -> RepositoryManager | None:
        return self._repo

    def file_changes(self) -> list[FileChange]:
        """Return a copy of the current working-tree / index status list."""
        return list(self._file_changes)

    def staged_files(self) -> list[str]:
        """Return the sorted list of currently staged paths."""
        return sorted(self._staged_files)

    def staged_paths_set(self) -> set[str]:
        """Return the staged paths as a set for O(1) membership checks."""
        return set(self._staged_files)

    def unstaged_paths(self) -> list[str]:
        """Return sorted paths with working-tree changes not recorded in the index."""
        return sorted(
            path
            for path, flag in self._raw_status.items()
            if flag & _UNSTAGED_FLAGS
        )

    def unstaged_files(self) -> list[FileChange]:
        """Return one side-specific record for every working-tree change."""
        result: list[FileChange] = []
        for path, flag in sorted(self._raw_status.items()):
            status = self._worktree_status(flag)
            if status is not None:
                result.append(FileChange(path=path, status=status))
        return result

    def staged_files_detailed(self) -> list[FileChange]:
        """Return one side-specific record for every index change."""
        result: list[FileChange] = []
        for path, flag in sorted(self._raw_status.items()):
            status = self._index_status(flag)
            if status is not None:
                result.append(FileChange(path=path, status=status))
        return result

    def raw_status(self) -> dict[str, int]:
        """Return a copy of the latest raw status bitfield mapping."""
        return dict(self._raw_status)

    def commit_summary(self) -> str:
        return self._commit_summary

    def commit_description(self) -> str:
        return self._commit_description

    def commit_message(self) -> str:
        """Return the combined commit message (alias for :meth:`combined_commit_message`)."""
        return self.combined_commit_message()

    def combined_commit_message(self) -> str:
        """Build the commit message string from summary and optional description."""
        if self._commit_description.strip():
            return f"{self._commit_summary}\n\n{self._commit_description}"
        return self._commit_summary

    def has_commit_input(self) -> bool:
        """Return ``True`` if either summary or description has non-whitespace text."""
        return bool(self._commit_summary.strip() or self._commit_description.strip())

    # ----- repository binding ------------------------------------------

    def set_repository(
        self,
        manager: RepositoryManager | None,
        *,
        refresh: bool = True,
    ) -> None:
        """Bind (or unbind) the repository and reset commit message drafts.

        Pass ``refresh=False`` to defer status reading so a background worker
        can deliver the snapshot via :meth:`apply_status_data`.
        """
        self._repo = manager
        self._file_changes = []
        self._raw_status = {}
        self._staged_files = set()
        self.clear_commit_message()
        if refresh:
            self.refresh_status()

    # ----- status refresh ----------------------------------------------

    def refresh_status(self) -> None:
        """Re-read working-tree and index status while preserving commit drafts."""
        if self._repo is None or not self._repo.is_open:
            self.apply_status_data([], set(), {})
            return
        try:
            file_changes, staged, raw_status = self._compute_status_data(self._repo)
        except (GitError, pygit2.GitError, OSError) as exc:
            self.error_occurred.emit(str(exc))
            self.apply_status_data([], set(), {})
            return
        self.apply_status_data(file_changes, staged, raw_status)

    def apply_status_data(
        self,
        file_changes: list[FileChange],
        staged: Iterable[str],
        raw_status: dict[str, int],
    ) -> None:
        """Publish a status snapshot while preserving commit summary/description drafts."""
        self._file_changes = list(file_changes)
        self._staged_files = set(staged)
        self._raw_status = dict(raw_status)
        self.file_changes_changed.emit()
        self.staged_files_changed.emit(sorted(self._staged_files))

    # ----- staging verbs -----------------------------------------------

    def stage_file(self, path: str) -> None:
        """Stage a single working-tree path via :func:`git_py_cli.core.operations.stage_file`."""
        if self._repo is None or not self._repo.is_open:
            return
        try:
            op_stage_file(self._repo, path)
        except GitError as exc:
            self.error_occurred.emit(f"Failed to stage {path!r}: {exc}")
            return
        self.refresh_status()

    def unstage_file(self, path: str) -> None:
        """Unstage a single path via :func:`git_py_cli.core.operations.unstage_file`."""
        if self._repo is None or not self._repo.is_open:
            return
        try:
            op_unstage_file(self._repo, path)
        except GitError as exc:
            self.error_occurred.emit(f"Failed to unstage {path!r}: {exc}")
            return
        self.refresh_status()

    def stage_all(self) -> None:
        """Stage every currently unstaged path in a single batched index write."""
        if self._repo is None or not self._repo.is_open:
            return
        paths = self.unstaged_paths()
        if not paths:
            return
        try:
            op_stage_files(self._repo, paths)
        except GitError as exc:
            self.error_occurred.emit(f"Failed to stage all files: {exc}")
            return
        self.refresh_status()

    def unstage_all(self) -> None:
        """Unstage every currently staged path in a single batched index write."""
        if self._repo is None or not self._repo.is_open:
            return
        paths = self.staged_files()
        if not paths:
            return
        try:
            op_unstage_files(self._repo, paths)
        except GitError as exc:
            self.error_occurred.emit(f"Failed to unstage all files: {exc}")
            return
        self.refresh_status()

    # ----- commit message draft verbs ----------------------------------

    def set_commit_summary(self, text: str) -> None:
        """Update commit summary; emits summary and combined message events on change."""
        if text == self._commit_summary:
            return
        self._commit_summary = text
        self.commit_summary_changed.emit(text)
        self.commit_message_changed.emit(self.combined_commit_message())

    def set_commit_description(self, text: str) -> None:
        """Update commit description; emits description and combined message events on change."""
        if text == self._commit_description:
            return
        self._commit_description = text
        self.commit_description_changed.emit(text)
        self.commit_message_changed.emit(self.combined_commit_message())

    def set_commit_message(self, text: str) -> None:
        """Set summary from a single string and clear description."""
        if text == self._commit_summary and self._commit_description == "":
            return
        self._commit_summary = text
        self._commit_description = ""
        self.commit_summary_changed.emit(text)
        self.commit_description_changed.emit("")
        self.commit_message_changed.emit(self.combined_commit_message())

    def clear_commit_message(self) -> None:
        """Reset both summary and description fields to empty."""
        self._commit_summary = ""
        self._commit_description = ""
        self.commit_summary_changed.emit("")
        self.commit_description_changed.emit("")
        self.commit_message_changed.emit("")

    def clear_commit_input(self) -> None:
        """Alias for :meth:`clear_commit_message`."""
        self.clear_commit_message()

    # ----- worker / status helpers -------------------------------------

    @staticmethod
    def _compute_staged_files_from_raw(raw_status: dict[str, int]) -> set[str]:
        """Extract staged path set from a pre-fetched ``pygit2`` status dict."""
        return {path for path, flag in raw_status.items() if flag & _STAGED_FLAGS}

    @staticmethod
    def _compute_status_data(
        repo: RepositoryManager,
    ) -> tuple[list[FileChange], set[str], dict[str, int]]:
        """Read file changes, staged paths, and raw status flags for *repo*.

        Pure data-in/data-out — safe to call from a background worker thread
        using its own :class:`RepositoryManager`.
        """
        if not repo.is_bare and not repo.repo.head_is_unborn:
            index_path = Path(repo.repo.path) / "index"
            if not index_path.exists():
                raise GitError(f"Git index does not exist: {index_path}")
        raw_status = repo.get_raw_status()
        file_changes = repo.get_status_from_raw(raw_status)
        staged = CommitPanelViewModel._compute_staged_files_from_raw(raw_status)
        return file_changes, staged, dict(raw_status)

    @staticmethod
    def _worktree_status(flag: int) -> FileStatus | None:
        if flag & pygit2.GIT_STATUS_CONFLICTED:
            return FileStatus.CONFLICTED
        if flag & pygit2.GIT_STATUS_WT_NEW:
            return FileStatus.UNTRACKED
        if flag & pygit2.GIT_STATUS_WT_RENAMED:
            return FileStatus.RENAMED
        if flag & pygit2.GIT_STATUS_WT_DELETED:
            return FileStatus.DELETED
        if flag & pygit2.GIT_STATUS_WT_TYPECHANGE:
            return FileStatus.TYPE_CHANGED
        if flag & pygit2.GIT_STATUS_WT_MODIFIED:
            return FileStatus.MODIFIED
        return None

    @staticmethod
    def _index_status(flag: int) -> FileStatus | None:
        if flag & pygit2.GIT_STATUS_CONFLICTED:
            return FileStatus.CONFLICTED
        if flag & pygit2.GIT_STATUS_INDEX_NEW:
            return FileStatus.NEW
        if flag & pygit2.GIT_STATUS_INDEX_RENAMED:
            return FileStatus.RENAMED
        if flag & pygit2.GIT_STATUS_INDEX_DELETED:
            return FileStatus.DELETED
        if flag & pygit2.GIT_STATUS_INDEX_TYPECHANGE:
            return FileStatus.TYPE_CHANGED
        if flag & pygit2.GIT_STATUS_INDEX_MODIFIED:
            return FileStatus.MODIFIED
        return None


__all__ = ["CommitPanelViewModel"]
