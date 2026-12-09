"""Domain exceptions raised by the core layer."""
from __future__ import annotations


class GitError(Exception):
    """Base class for all domain errors raised by ``core/``."""


class StashSaveError(GitError):
    """A failed stash save, possibly after the stash itself was created.

    ``saved_oid`` identifies a newly observed stash, never a pre-existing entry.
    """

    def __init__(
        self,
        message: str,
        *,
        details: str,
        saved_oid: str | None = None,
        blocked_path: str | None = None,
        is_locked: bool = False,
    ) -> None:
        super().__init__(message)
        self.details = details
        self.saved_oid = saved_oid
        self.blocked_path = blocked_path
        self.is_locked = is_locked


class RepositoryNotFoundError(GitError):
    """The given path does not contain a Git repository (or does not exist)."""


class InvalidRefError(GitError):
    """A reference name is malformed or points to a non-existent object."""


class DirtyWorkTreeError(GitError):
    """The operation requires a clean worktree but uncommitted changes were found."""


class MergeConflictError(GitError):
    """A merge produced index conflicts that must be resolved externally or aborted."""

    def __init__(
        self,
        message: str,
        conflicting_paths: list[str] | None = None,
        *,
        source_oid: str | None = None,
        target_branch: str | None = None,
        target_oid: str | None = None,
    ) -> None:
        super().__init__(message)
        self.conflicting_paths = conflicting_paths or []
        self.source_oid = source_oid
        self.target_branch = target_branch
        self.target_oid = target_oid


class RebaseConflictError(GitError):
    """A rebase stopped mid-flight due to conflicts."""


class AuthError(GitError):
    """Authentication failed for a remote operation (push/pull/fetch/clone)."""


class NetworkError(GitError):
    """Network-level failure during push/pull/fetch/clone (DNS, TLS, timeout, ...)."""


class GitNotInstalledError(GitError):
    """An operation shelled out to the ``git`` CLI but it is not in PATH."""


__all__ = [
    "AuthError",
    "DirtyWorkTreeError",
    "GitError",
    "GitNotInstalledError",
    "InvalidRefError",
    "MergeConflictError",
    "NetworkError",
    "RebaseConflictError",
    "RepositoryNotFoundError",
    "StashSaveError",
]
