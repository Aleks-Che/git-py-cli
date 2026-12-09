"""Domain data structures for Git objects (commit, branch, tag, file status, ...).

All dataclasses are intentionally decoupled from pygit2 objects so higher
layers never hold references to live libgit2 state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import NamedTuple


class BranchAttribution(NamedTuple):
    """Result of :func:`git_py_cli.core.operations.branch_of_commit`."""

    name: str
    certain: bool


class FileStatus(str, Enum):
    """Working-tree and index file status."""

    NEW = "new"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"
    COPIED = "copied"
    UNTRACKED = "untracked"
    IGNORED = "ignored"
    CONFLICTED = "conflicted"
    TYPE_CHANGED = "type_changed"


@dataclass
class CommitInfo:
    sha: str
    short_sha: str
    message: str
    author_name: str
    author_email: str
    author_time: int
    committer_name: str
    committer_email: str
    committer_time: int
    parents: list[str] = field(default_factory=list)
    kind: str = "commit"  # "commit" | "wip" | "stash"


@dataclass
class BranchInfo:
    name: str
    is_head: bool = False
    is_remote: bool = False
    upstream: str | None = None
    target_sha: str | None = None
    upstream_sha: str | None = None
    ahead: int | None = None
    behind: int | None = None


@dataclass
class TagInfo:
    name: str
    target_sha: str
    is_annotated: bool = False
    message: str | None = None
    tagger_name: str | None = None
    tagger_email: str | None = None


@dataclass
class StashInfo:
    index: int
    message: str
    sha: str
    parent_sha: str | None = None
    author_time: int = 0
    branch: str | None = None


@dataclass
class FileChange:
    """A single working-tree or index status entry."""

    path: str
    status: FileStatus


@dataclass
class RemoteInfo:
    """A single Git remote (``origin``, ``upstream``, ...)."""

    name: str
    url: str
    fetch_refspec: str = ""
    push_refspec: str = ""
