"""Read-only working-tree snapshots for background monitoring."""
from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pygit2

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.repository import RepositoryManager


@dataclass(frozen=True)
class WorktreeStatus:
    raw_status: dict[str, int]
    selected_version: tuple | None = None


@dataclass(frozen=True)
class WorktreeChanges:
    """A dirty sibling worktree, detached from its repository handle."""

    path: str
    branch: str | None
    head_sha: str | None
    count: int

    @property
    def node_id(self) -> str:
        return f"WIP:{os.path.normcase(self.path)}"


def _other_worktree_paths(
    manager: RepositoryManager,
    error_callback: Callable[[str], None] | None = None,
) -> list[Path]:
    """List existing sibling checkouts, including the primary from a linked one."""
    primary = RepositoryManager()
    try:
        current = Path(manager.repo.workdir).resolve() if manager.repo.workdir else None
        git_dir = Path(manager.repo.path)
        common_file = git_dir / "commondir"
        common_dir = (
            (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve()
            if common_file.exists() else git_dir
        )
        primary.open(str(common_dir))
        candidates = [primary.repo.workdir] if primary.repo.workdir else []
        for name in primary.repo.list_worktrees():
            try:
                candidates.append(primary.repo.lookup_worktree(name).path)
            except (pygit2.GitError, KeyError, OSError) as exc:
                if error_callback:
                    error_callback(f"Cannot read worktree {name}: {exc}")
    except (GitError, pygit2.GitError, OSError, ValueError) as exc:
        raise GitError(f"Cannot list worktrees: {exc}") from exc
    finally:
        primary.close()

    seen = {current}
    paths = []
    for candidate in candidates:
        path = Path(candidate)
        try:
            path = path.resolve()
            if path in seen or not (path / ".git").exists():
                continue
            seen.add(path)
            paths.append(path)
        except (OSError, ValueError) as exc:
            if error_callback:
                error_callback(f"Cannot read worktree {path}: {exc}")
    return paths


def find_branch_worktree(manager: RepositoryManager, branch_name: str) -> str | None:
    """Return another checkout using this local branch, whether clean or dirty.

    Only registration and HEAD are read; this does not scan or refresh indexes.
    The active checkout and detached HEADs never match a local branch.
    """
    def fail(message: str) -> None:
        raise GitError(message)

    return read_branch_worktrees(manager, fail).get(branch_name)


def read_branch_worktrees(
    manager: RepositoryManager,
    error_callback: Callable[[str], None] | None = None,
) -> dict[str, str]:
    """Map local branches to sibling checkout paths using HEAD, without status scans."""
    result = {}
    for path in _other_worktree_paths(manager, error_callback):
        sibling = RepositoryManager()
        try:
            sibling.open(str(path))
            target = sibling.repo.lookup_reference("HEAD").target
            if isinstance(target, str) and target.startswith("refs/heads/"):
                result[target[len("refs/heads/"):]] = path.as_posix()
        except (GitError, pygit2.GitError, OSError, ValueError, KeyError) as exc:
            if error_callback:
                error_callback(f"Cannot read worktree {path}: {exc}")
        finally:
            sibling.close()
    return result


def read_other_worktree_changes(
    manager: RepositoryManager,
    error_callback: Callable[[str], None] | None = None,
) -> list[WorktreeChanges]:
    """Read each sibling's HEAD and index, skipping clean or unavailable checkouts."""
    result = []
    for path in _other_worktree_paths(manager, error_callback):
        sibling = RepositoryManager()
        try:
            sibling.open(str(path))
            snapshot = read_worktree_status(sibling)
            count = len(sibling.get_status_from_raw(snapshot.raw_status))
            if count:
                repo = sibling.repo
                head = None if repo.head_is_unborn else str(repo.head.target)
                branch = None if repo.head_is_detached else repo.lookup_reference("HEAD").target
                if branch and branch.startswith("refs/heads/"):
                    branch = branch[len("refs/heads/"):]
                result.append(WorktreeChanges(path.as_posix(), branch, head, count))
        except (GitError, pygit2.GitError, OSError, ValueError, KeyError) as exc:
            if error_callback:
                error_callback(f"Cannot read worktree {path}: {exc}")
        finally:
            sibling.close()
    return sorted(result, key=lambda entry: entry.path)


def read_conflict_state(manager: RepositoryManager) -> dict | None:
    """Read operation context and index conflicts, including external Git work."""
    from git_py_cli.core.operations import conflicting_paths, is_rebase_in_progress

    try:
        repo = manager.repo
        git_dir = Path(repo.path)
        markers = {}
        for name in (
            "MERGE_HEAD", "REBASE_HEAD", "REVERT_HEAD", "CHERRY_PICK_HEAD",
            "rebase-merge/msgnum", "rebase-apply/next",
        ):
            try:
                markers[name] = (git_dir / name).read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                pass
        paths = conflicting_paths(manager)
        target = None if repo.head_is_unborn or repo.head_is_detached else repo.head.shorthand
        head = None if repo.head_is_unborn else str(repo.head.target)
        context: dict[str, object] = {}
        if is_rebase_in_progress(manager):
            operation = "rebase"
        elif markers.get("MERGE_HEAD"):
            operation = "merge"
            context = {"source": markers["MERGE_HEAD"].splitlines()[0], "target": target}
        elif markers.get("REVERT_HEAD"):
            operation = "revert"
            context = {"sha": markers["REVERT_HEAD"], "auto_commit": True}
        elif markers.get("CHERRY_PICK_HEAD"):
            operation = "cherry-pick"
        elif paths:
            operation = "conflict"
        else:
            return None
        return {
            "operation": operation,
            "conflicting_paths": paths,
            "in_progress": True,
            "identity": (head, target, tuple(sorted(markers.items()))),
            **context,
        }
    except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
        raise GitError(f"Cannot read Git operation state: {exc}") from exc


def read_worktree_status(
    manager: RepositoryManager,
    selected_path: str | None = None,
    staged: bool = False,
) -> WorktreeStatus:
    """Read status and optional selected file version without changing staged content."""
    try:
        repo = manager.repo
        index = repo.index
        if not repo.head_is_unborn and not (Path(repo.path) / "index").exists():
            raise GitError("Git index does not exist.")
        index.read(force=True)
        raw_status = manager.get_raw_status()
        version = None
        if selected_path is not None:
            try:
                entry = index[selected_path]
                indexed = (str(entry.id), entry.mode)
            except KeyError:
                indexed = None
            head = None if repo.head_is_unborn else str(repo.head.target)
            disk = None
            if not staged and repo.workdir:
                try:
                    stat_info = (Path(repo.workdir) / selected_path).stat()
                    disk = (
                        stat_info.st_mtime_ns,
                        stat_info.st_ctime_ns,
                        stat_info.st_size,
                        stat_info.st_ino,
                    )
                except FileNotFoundError:
                    pass
            version = (selected_path, staged, head, indexed, disk)
        return WorktreeStatus(raw_status, version)
    except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
        raise GitError(f"Cannot read working-tree status: {exc}") from exc


__all__ = [
    "WorktreeChanges",
    "WorktreeStatus",
    "find_branch_worktree",
    "read_branch_worktrees",
    "read_conflict_state",
    "read_other_worktree_changes",
    "read_worktree_status",
]
