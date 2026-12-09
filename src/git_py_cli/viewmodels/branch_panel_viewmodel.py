"""ViewModel for the left references panel (branches, remotes, tags, stash).

Pure data container: exposes a snapshot of the currently bound
:class:`git_py_cli.core.repository.RepositoryManager` through read-only
getters and :class:`git_py_cli.utils.events.Event` notifications. The panel
layer only subscribes and renders.

Per ``docs/DEVELOPMENT_RULES.md`` this ViewModel never mutates the repository
— mutating actions flow through ``MainViewModel`` → ``GitCommand`` →
``CommandProcessor``, which then refreshes this ViewModel.
"""
from __future__ import annotations

from typing import Any

import pygit2

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.models import BranchInfo, RemoteInfo, StashInfo, TagInfo
from git_py_cli.core.operations import list_remotes
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.utils.events import Event


def _short_name(ref_name: str) -> str:
    """Return the part after ``<remote>/`` for a remote-tracking branch."""
    if "/" in ref_name:
        return ref_name.split("/", 1)[1]
    return ref_name


class BranchPanelViewModel:
    """Read-only ViewModel feeding the references panel."""

    def __init__(self) -> None:
        self.references_changed: Event = Event()
        """Emitted after :meth:`refresh` or :meth:`apply_branch_data` updates the snapshot."""

        self.error_occurred: Event = Event[str]()
        """Emitted when reading repository references fails."""

        self._repo: RepositoryManager | None = None
        self._local_branches: list[BranchInfo] = []
        self._remote_branches: list[BranchInfo] = []
        self._tags: list[TagInfo] = []
        self._stash_list: list[StashInfo] = []
        self._remotes: list[RemoteInfo] = []
        self._current_branch_name: str | None = None

    # ----- read-only state ---------------------------------------------

    def local_branches(self) -> list[BranchInfo]:
        return list(self._local_branches)

    def remote_branches(self) -> list[BranchInfo]:
        return list(self._remote_branches)

    def tags(self) -> list[TagInfo]:
        return list(self._tags)

    def stash_list(self) -> list[StashInfo]:
        return list(self._stash_list)

    def remotes(self) -> list[RemoteInfo]:
        """Return configured Git remotes (``origin``, ``upstream``, ...)."""
        return list(self._remotes)

    def current_branch_name(self) -> str | None:
        """Current local branch name, or ``None`` if unborn or detached."""
        return self._current_branch_name

    def repository_manager(self) -> RepositoryManager | None:
        return self._repo

    # ----- repository binding ------------------------------------------

    def set_repository(
        self,
        manager: RepositoryManager | None,
        *,
        refresh: bool = True,
    ) -> None:
        """Bind (or unbind) the repository.

        Pass ``refresh=False`` to defer branch/tag/stash enumeration so the
        caller can batch it inside a background worker and deliver the result
        via :meth:`apply_branch_data`.
        """
        self._repo = manager
        if refresh:
            self.refresh()

    @staticmethod
    def _suppress_same_name_remotes(
        local: list[BranchInfo],
        remote: list[BranchInfo],
    ) -> list[BranchInfo]:
        """Filter remote branches that duplicate a local branch *tip*.

        A remote branch like ``origin/release`` is suppressed only when a local
        branch named ``release`` points at the **same commit**. When tips
        differ (ahead/behind/diverged), the remote entry is kept so upstream
        updates stay visible.

        The synthetic ``refs/remotes/<remote>/HEAD`` pseudo-ref is dropped
        unconditionally.
        """
        local_tips = {b.name: b.target_sha for b in local}
        kept: list[BranchInfo] = []
        for branch in remote:
            short = _short_name(branch.name)
            if short == "HEAD":
                continue
            local_tip = local_tips.get(short)
            if local_tip is not None and local_tip == branch.target_sha:
                continue
            kept.append(branch)
        return kept

    def refresh(self) -> None:
        """Re-read branches, tags, stashes, and remotes from the bound repository.

        On no open repository (or a Core error) all lists are cleared,
        :attr:`references_changed` is still emitted, and :attr:`error_occurred`
        carries any failure message.
        """
        if self._repo is None or not self._repo.is_open:
            self._clear_state()
            self.references_changed.emit()
            return
        try:
            data = self._compute_branch_data(self._repo)
        except (GitError, pygit2.GitError, OSError) as exc:
            self._clear_state()
            self.error_occurred.emit(str(exc))
            self.references_changed.emit()
            return
        self.apply_branch_data(data)

    @staticmethod
    def _compute_branch_data(repo: RepositoryManager) -> dict[str, Any]:
        """Read branches, tags, stashes, and remotes into a detached snapshot dict.

        Pure data-in/data-out — no event emissions, safe to call from a
        background worker thread using its own :class:`RepositoryManager`.
        """
        all_branches = repo.branches
        local = [b for b in all_branches if not b.is_remote]
        remote = [b for b in all_branches if b.is_remote]
        remote = BranchPanelViewModel._suppress_same_name_remotes(local, remote)
        current = BranchPanelViewModel._head_shorthand_from(repo)
        return {
            "local_branches": local,
            "remote_branches": remote,
            "tags": repo.tags,
            "stash_list": repo.stash_list,
            "remotes": list_remotes(repo),
            "current_branch_name": current,
        }

    def apply_branch_data(self, data: dict[str, Any]) -> None:
        """Populate internal lists from a pre-computed snapshot dict."""
        self._local_branches = list(data.get("local_branches", ()))
        self._remote_branches = list(data.get("remote_branches", ()))
        self._tags = list(data.get("tags", ()))
        self._stash_list = list(data.get("stash_list", ()))
        self._remotes = list(data.get("remotes", ()))
        self._current_branch_name = data.get("current_branch_name")
        self.references_changed.emit()

    # ----- helpers -----------------------------------------------------

    def get_remote_for_branch(self, branch_name: str) -> str | None:
        """Return the remote prefix for a remote-tracking ``branch_name``."""
        if "/" not in branch_name:
            return None
        prefix = branch_name.split("/", 1)[0]
        for remote in self._remotes:
            if remote.name == prefix:
                return prefix
        return prefix

    # ----- internals ---------------------------------------------------

    def _clear_state(self) -> None:
        self._local_branches = []
        self._remote_branches = []
        self._tags = []
        self._stash_list = []
        self._remotes = []
        self._current_branch_name = None

    @staticmethod
    def _head_shorthand_from(repo: RepositoryManager) -> str | None:
        """Return the active local branch name, or ``None`` if unborn/detached."""
        raw = repo.repo
        if raw.head_is_unborn or raw.head_is_detached:
            return None
        return raw.head.shorthand


__all__ = ["BranchPanelViewModel"]
