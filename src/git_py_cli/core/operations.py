"""High-level Git operation wrappers.

Each function takes either a :class:`RepositoryManager` or a raw
``pygit2.Repository`` (see :func:`git_py_cli.core.repository.unwrap`) and
returns either the resulting value (e.g. a SHA, bool, or dataclass) or
``None``. Every operation translates ``pygit2``, ``subprocess``, and
``OSError`` failures into domain exceptions from
:mod:`git_py_cli.core.exceptions`.

Note on rebase: pygit2 1.x does not expose a high-level ``rebase()``
method. ``rebase_branch`` therefore shells out to the ``git`` CLI
(``git rebase <upstream>``); it raises
:class:`git_py_cli.core.exceptions.GitNotInstalledError` if ``git`` is
not in ``PATH``.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2

from git_py_cli.core.exceptions import (
    AuthError,
    DirtyWorkTreeError,
    GitError,
    GitNotInstalledError,
    InvalidRefError,
    MergeConflictError,
    NetworkError,
    RebaseConflictError,
    StashSaveError,
)
from git_py_cli.core.models import BranchAttribution, CommitInfo, RemoteInfo
from git_py_cli.core.repository import RepositoryManager, unwrap

if TYPE_CHECKING:
    from collections.abc import Sequence


DEFAULT_PUSH_TIMEOUT_SECONDS = 30 * 60

_REPO_STATE_NONE: int = (
    int(pygit2.enums.RepositoryState.NONE)
    if hasattr(getattr(pygit2, "enums", None), "RepositoryState")
    else int(getattr(pygit2, "GIT_REPOSITORY_STATE_NONE", 0))
)


# Status flags that block a ``GIT_CHECKOUT_SAFE`` operation. Untracked
# (``GIT_STATUS_WT_NEW``) and ignored (``GIT_STATUS_IGNORED``) entries are
# excluded to match ``git checkout`` semantics.
_CONFLICTING_STATUS_FLAGS = (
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

# Bitmask of pygit2 status flags indicating a change recorded in the index.
_STAGED_FLAGS = (
    pygit2.GIT_STATUS_INDEX_NEW
    | pygit2.GIT_STATUS_INDEX_MODIFIED
    | pygit2.GIT_STATUS_INDEX_DELETED
    | pygit2.GIT_STATUS_INDEX_RENAMED
    | pygit2.GIT_STATUS_INDEX_TYPECHANGE
)


# ----- helpers --------------------------------------------------------------


def _now_signature(
    name: str = "git-py-cli",
    email: str = "git-py-cli@localhost",
) -> pygit2.Signature:
    return pygit2.Signature(name, email, int(time.time()), 0)


def _to_commit_info(commit: pygit2.Commit) -> CommitInfo:
    author = commit.author
    committer = commit.committer
    return CommitInfo(
        sha=str(commit.id),
        short_sha=str(commit.short_id),
        message=commit.message,
        author_name=author.name,
        author_email=author.email,
        author_time=author.time,
        committer_name=committer.name,
        committer_email=committer.email,
        committer_time=committer.time,
        parents=[str(p) for p in commit.parent_ids],
    )


# ----- index staging / unstaging -------------------------------------------


def stage_file(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Stage a single working-tree path (add or remove if deleted on disk)."""
    stage_files(repo, [path])


def stage_files(
    repo: RepositoryManager | pygit2.Repository,
    paths: Sequence[str],
) -> None:
    """Stage ``paths`` in a single index read/write batch.

    Re-reads the index with ``index.read(force=True)`` before applying updates
    so external Git changes are preserved. Paths missing from disk (and not
    symlinks) are removed from the index to stage their deletion.
    """
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return
    with unwrap(repo) as r:
        if r.is_bare or r.workdir is None:
            raise GitError("Cannot stage files in a bare repository.")
        root = Path(r.workdir)
        try:
            index = r.index
            index.read(force=True)
            for path in unique_paths:
                full_path = root / path
                if not full_path.exists() and not full_path.is_symlink():
                    index.remove(path)
                else:
                    index.add(path)
            index.write()
        except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
            raise GitError(f"Failed to stage files: {exc}") from exc


def unstage_file(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Unstage a single path back to its ``HEAD`` index entry."""
    unstage_files(repo, [path])


def unstage_files(
    repo: RepositoryManager | pygit2.Repository,
    paths: Sequence[str],
) -> None:
    """Reset ``paths`` in the index back to ``HEAD`` in a single index write.

    Re-reads the index with ``index.read(force=True)`` before applying updates.
    On an unborn ``HEAD`` or for newly added paths absent from ``HEAD``, the
    entry is removed from the index. For tracked paths present in ``HEAD``,
    the ``HEAD`` OID and filemode are restored into the index.
    """
    unique_paths = list(dict.fromkeys(paths))
    if not unique_paths:
        return
    with unwrap(repo) as r:
        if r.is_bare:
            raise GitError("Cannot unstage files in a bare repository.")
        try:
            index = r.index
            index.read(force=True)
            head_tree = None if r.head_is_unborn else r.head.peel(pygit2.Commit).tree
            changed = False
            for path in unique_paths:
                head_entry = None
                if head_tree is not None:
                    try:
                        candidate = head_tree[path]
                    except (KeyError, ValueError):
                        candidate = None
                    if candidate is not None and candidate.filemode != pygit2.GIT_FILEMODE_TREE:
                        head_entry = candidate
                if head_entry is None:
                    if path in index:
                        index.remove(path)
                        changed = True
                else:
                    index.add(
                        pygit2.IndexEntry(
                            path,
                            head_entry.id,
                            head_entry.filemode,
                        ),
                    )
                    changed = True
            if changed:
                index.write()
        except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
            raise GitError(f"Failed to unstage files: {exc}") from exc


# ----- commit ---------------------------------------------------------------


def commit_changes(
    repo: RepositoryManager | pygit2.Repository,
    message: str,
    author: pygit2.Signature | None = None,
    committer: pygit2.Signature | None = None,
    stage_all: bool = True,
) -> CommitInfo:
    """Stage tracked changes (when ``stage_all=True``) and create a commit on ``HEAD``.

    Untracked files are *not* staged automatically — stage them explicitly via
    :func:`stage_file` / :func:`stage_files`.

    Always re-reads the index with ``index.read(force=True)`` before writing
    the commit tree so external Git operations are never overwritten. Unless
    supplied explicitly, the committer uses the author's signature (including
    timestamp and timezone).
    """
    if not message or not message.strip():
        raise GitError("Commit message must not be empty.")
    author = author or _now_signature()
    committer = committer or author
    with unwrap(repo) as r:
        try:
            if is_merge_in_progress(r):
                raise GitError("Finish the merge with git merge --continue before committing.")
            index = r.index
            index.read(force=True)
            if stage_all:
                tracked_change_flags = _CONFLICTING_STATUS_FLAGS & ~pygit2.GIT_STATUS_INDEX_NEW
                excluded_flags = pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED
                tracked_paths = [
                    path
                    for path, flags in r.status().items()
                    if flags & tracked_change_flags and not flags & excluded_flags
                ]
                if tracked_paths:
                    index.add_all(tracked_paths)
                index.write()
            tree_oid = index.write_tree()
            parents = [] if r.head_is_unborn else [r.head.target]
            commit_oid = r.create_commit(
                "HEAD",
                author,
                committer,
                message,
                tree_oid,
                parents,
            )
            return _to_commit_info(r[commit_oid])
        except (KeyError, TypeError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Commit failed: {exc}") from exc


def move_commit_head(
    repo: RepositoryManager, ref: str, expected: str, target: str, *, redo: bool = False,
) -> None:
    """Move the original ref only if its tip and the redo index still match."""
    with unwrap(repo) as r:
        try:
            if r.state() != _REPO_STATE_NONE or r.head_is_unborn or r.head.name != ref:
                raise GitError("Cannot move HEAD: the branch or Git operation has changed.")
            if redo:
                r.index.read(force=True)
                if r.index.write_tree() != r[target].tree_id:
                    raise GitError("Cannot redo commit: the staged contents have changed.")
            result = _run_git_in_workdir(
                r, [f"--git-dir={r.path}", "update-ref", "--no-deref", "-m",
                    "redo commit" if redo else "undo commit", ref, target, expected],
            )
            if result.returncode:
                raise GitError(f"Cannot move HEAD: {result.stderr.strip()}")
        except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Cannot move HEAD: {exc}") from exc


# ----- branches -------------------------------------------------------------


def create_branch(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    target_sha: str | None = None,
) -> str:
    """Create a local branch at ``target_sha`` (default: ``HEAD``). Returns the new branch name."""
    with unwrap(repo) as r:
        if target_sha is None:
            if r.head_is_unborn:
                raise GitError("Cannot create a branch: HEAD is unborn.")
            target = r.head.target
            target_obj = r[target]
        else:
            try:
                target_obj = r.revparse_single(target_sha).peel(pygit2.Commit)
            except (KeyError, pygit2.GitError, ValueError) as exc:
                raise InvalidRefError(f"Unknown target revision: {target_sha!r}") from exc
        try:
            r.create_branch(name, target_obj)
        except pygit2.GitError as exc:
            raise GitError(f"Failed to create branch {name!r}: {exc}") from exc
    return name


def delete_branch(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    force: bool = False,
) -> None:
    """Delete local branch ``name``.

    If ``force`` is ``False``, refuse to delete the branch the working
    tree is currently on.
    """
    with unwrap(repo) as r:
        try:
            branch = r.lookup_branch(name)
        except (KeyError, ValueError) as exc:
            raise InvalidRefError(f"Unknown branch: {name!r}") from exc
        if branch is None:
            raise InvalidRefError(f"Unknown branch: {name!r}")
        if branch.is_head() and not force:
            raise GitError(
                f"Cannot delete the current branch {name!r} (pass force=True to override).",
            )
        try:
            r.branches.delete(name)
        except pygit2.GitError as exc:
            raise GitError(f"Failed to delete branch {name!r}: {exc}") from exc


def checkout_branch(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    strategy: int = pygit2.GIT_CHECKOUT_SAFE,
) -> dict | None:
    """Switch ``HEAD`` to local branch ``name``.

    ``strategy`` defaults to ``GIT_CHECKOUT_SAFE`` which refuses to
    overwrite local changes; pass ``GIT_CHECKOUT_FORCE`` to override.

    Returns ``None`` on success, or ``{"dirty_files": [str, ...]}`` when
    ``GIT_CHECKOUT_SAFE`` detects uncommitted tracked changes.
    """
    with unwrap(repo) as r:
        refname = f"refs/heads/{name}"
        try:
            branch = r.lookup_branch(name)
        except (KeyError, ValueError) as exc:
            raise InvalidRefError(f"Unknown branch: {name!r}") from exc
        if branch is None:
            raise InvalidRefError(f"Unknown branch: {name!r}")

        return _checkout_target(r, branch.target, refname, strategy)


def _checkout_target(
    repo: pygit2.Repository, oid: pygit2.Oid, refname: str | None, strategy: int,
) -> dict | None:
    """Check out the destination against the current HEAD before switching refs."""
    destination = refname or str(oid)
    try:
        if strategy == pygit2.GIT_CHECKOUT_SAFE:
            repo.index.read(force=True)
            dirty = _dirty_paths(repo)
            if dirty:
                return {"dirty_files": dirty}
            ensure_safe_tree_update(repo, str(oid), f"check out {destination}")
            strategy |= pygit2.GIT_CHECKOUT_DONT_OVERWRITE_IGNORED
        previous_ref = repo.lookup_reference("HEAD").target
        previous = None if repo.head_is_unborn else repo.head.target
        repo.checkout_tree(repo[oid], strategy=strategy)
        try:
            repo.set_head(refname or oid)
        except (ValueError, OSError, pygit2.GitError) as exc:
            # Git's two-tree checkout restores only paths still matching our destination.
            if repo.lookup_reference("HEAD").target != previous_ref or (
                previous is not None and repo.head.target != previous
            ):
                raise GitError("HEAD changed during checkout. Check the working tree.") from exc
            original = previous if previous is not None else repo.TreeBuilder().write()
            rollback = _run_git_in_workdir(
                repo, [f"--git-dir={repo.path}", f"--work-tree={repo.workdir}", "read-tree",
                       "-u", "-m", str(oid), str(original)],
            )
            if rollback.returncode:
                raise GitError(f"Checkout rollback failed: {rollback.stderr.strip()}") from exc
            raise
    except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
        raise DirtyWorkTreeError(f"Cannot check out {destination!r}: {exc}") from exc
    return None


def _rollback_head(
    repo: pygit2.Repository,
    previous_head: str | None,
) -> None:
    """Restore HEAD to ``previous_head`` after a failed checkout."""
    if previous_head is None:
        return
    try:
        repo.set_head(previous_head)
    except pygit2.GitError:
        pass


def _dirty_paths(repo: pygit2.Repository) -> list[str]:
    """Return paths with conflicting changes that block a SAFE checkout."""
    out: list[str] = []
    for path, flags in repo.status().items():
        if flags & _CONFLICTING_STATUS_FLAGS:
            out.append(path)
    return out


def checkout_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    strategy: int = pygit2.GIT_CHECKOUT_SAFE,
) -> dict | None:
    """Switch ``HEAD`` to a specific commit (detached HEAD mode)."""
    with unwrap(repo) as r:
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc

        return _checkout_target(r, commit.id, None, strategy)


def checkout_fetched_branch(
    repo: RepositoryManager | pygit2.Repository,
    remote_branch: str,
    *,
    force: bool = False,
) -> bool:
    """Check out a fetched local tracking branch; return whether it diverged.

    A forced reset updates the requested local ref, even when a different
    branch is currently checked out. Ordinary checkout preserves local work.
    """
    if "/" not in remote_branch:
        raise InvalidRefError(f"Not a remote branch: {remote_branch!r}")
    local_name = remote_branch.split("/", 1)[1]
    with unwrap(repo) as r:
        try:
            remote = r.lookup_branch(remote_branch, pygit2.GIT_BRANCH_REMOTE)
            if remote is None:
                raise InvalidRefError(f"Unknown remote branch: {remote_branch!r}")
            local = r.lookup_branch(local_name)
            diverged = bool(
                local is not None and local.target != remote.target
                and not r.descendant_of(remote.target, local.target)
            )
            destination = local.target if diverged and not force else remote.target
            destructive = force and local is not None
            if not destructive:
                ensure_safe_tree_update(r, str(destination), f"check out {remote_branch}")
            r.checkout_tree(r[destination], strategy=pygit2.GIT_CHECKOUT_FORCE)
            if local is None:
                local = r.create_branch(local_name, r[destination])
            elif local.target != destination:
                local.set_target(destination, f"update from {remote_branch}")
            local.upstream = remote
            r.set_head(local.name)
            return diverged and not force
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot check out {remote_branch!r}: {exc}") from exc


def rename_branch(
    repo: RepositoryManager | pygit2.Repository,
    old_name: str,
    new_name: str,
    force: bool = False,
) -> str:
    """Rename local branch ``old_name`` to ``new_name``. Returns ``new_name``."""
    with unwrap(repo) as r:
        try:
            branch = r.lookup_branch(old_name)
        except (KeyError, ValueError) as exc:
            raise InvalidRefError(f"Unknown branch: {old_name!r}") from exc
        if branch is None:
            raise InvalidRefError(f"Unknown branch: {old_name!r}")
        try:
            branch.rename(new_name, force)
        except pygit2.AlreadyExistsError as exc:
            raise GitError(
                f"Branch {new_name!r} already exists (pass force=True to overwrite).",
            ) from exc
        except pygit2.GitError as exc:
            raise GitError(f"Failed to rename branch {old_name!r}: {exc}") from exc
    return new_name


# ----- merge / rebase / cherry-pick / revert --------------------------------


def merge_branch(
    repo: RepositoryManager | pygit2.Repository,
    source: str,
    target: str | None = None,
    message: str | None = None,
    no_ff: bool = False,
) -> bool:
    """Merge ``source`` (branch name, SHA, or ref) into ``target`` (default: current branch).

    - If ``source`` is up-to-date, returns ``False`` and does nothing.
    - If ``source`` is a fast-forward of ``HEAD`` and ``no_ff=False``, moves
      the ref and returns ``False``.
    - If ``source`` is a fast-forward and ``no_ff=True``, performs a SAFE
      checkout of the source tree before creating a two-parent merge commit
      and returns ``True``.
    - Otherwise performs a three-way merge; raises :class:`MergeConflictError`
      if conflicts occur, or creates the merge commit and returns ``True``.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot merge: HEAD is unborn.")
        current_branch = None if r.head_is_detached else r.head.shorthand
        target_branch = target or current_branch
        if target_branch is None:
            raise GitError("merge_branch requires a target branch (HEAD is detached).")
        if current_branch is None:
            raise GitError("Cannot merge with a detached HEAD; check out a local branch first.")

        try:
            source_oid = r.revparse_single(source).peel(pygit2.Commit).id
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(
                f"Unknown source: {source!r}. "
                "If this is a remote branch, fetch it first.",
            ) from exc

        target_name = target_branch
        target_ref_name = f"refs/heads/{target_name}"
        try:
            r.lookup_reference(target_ref_name)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise GitError(f"Unknown target branch: {target_name!r}.") from exc

        previous_head_name = None if r.head_is_detached else r.head.name
        previous_head_oid = None if r.head_is_unborn else str(r.head.target)
        if current_branch != target_name:
            try:
                r.checkout(target_ref_name, strategy=pygit2.GIT_CHECKOUT_SAFE)
                r.index.read(force=True)
            except pygit2.GitError as exc:
                _rollback_head(r, previous_head_name)
                raise GitError(
                    f"Cannot check out merge target {target_name!r}: {exc}",
                ) from exc

        analysis, _ = r.merge_analysis(source_oid)
        if analysis & pygit2.GIT_MERGE_ANALYSIS_UP_TO_DATE:
            return False
        is_fastforward = bool(analysis & pygit2.GIT_MERGE_ANALYSIS_FASTFORWARD)
        if is_fastforward and not no_ff:
            ref = r.lookup_reference(target_ref_name)
            previous_oid = str(ref.target)
            try:
                r.checkout_tree(r[source_oid].tree, strategy=pygit2.GIT_CHECKOUT_SAFE)
                ref.set_target(source_oid)
                r.head.set_target(source_oid)
                r.checkout(target_ref_name, strategy=pygit2.GIT_CHECKOUT_SAFE)
            except pygit2.GitError as exc:
                try:
                    ref.set_target(previous_oid)
                except Exception:
                    pass
                try:
                    if previous_head_name is not None:
                        r.set_head(previous_head_name)
                    elif previous_head_oid is not None:
                        r.create_reference_direct("HEAD", previous_head_oid, force=True)
                except Exception:
                    pass
                raise GitError(f"Fast-forward merge failed: {exc}") from exc
            return False

        head_oid = r.head.target
        if is_fastforward:
            # Update the index/worktree while HEAD still names the old target.
            # After create_commit moves HEAD, SAFE checkout treats the old
            # index entries as staged edits and preserves them, leaving reverse
            # changes for every modified/deleted file.
            try:
                source_tree = r[source_oid].tree
                r.checkout_tree(source_tree, strategy=pygit2.GIT_CHECKOUT_SAFE)
                tree_oid = source_tree.id
            except pygit2.GitError as exc:
                raise GitError(f"Fast-forward no-ff merge failed: {exc}") from exc
        else:
            try:
                r.merge(source_oid)
            except pygit2.GitError as exc:
                if previous_head_name is not None:
                    r.set_head(previous_head_name)
                raise GitError(f"Merge failed: {exc}") from exc
            conflicts = _collect_conflicts(r)
            if conflicts:
                raise MergeConflictError(
                    f"Merge of {source!r} produced conflicts in {len(conflicts)} file(s).",
                    conflicting_paths=conflicts,
                    source_oid=str(source_oid),
                    target_branch=target_name,
                    target_oid=str(head_oid),
                )
            try:
                tree_oid = r.index.write_tree()
            except pygit2.GitError as exc:
                raise GitError(f"Failed to write merge tree: {exc}") from exc

        try:
            merge_msg = message or f"Merge {source} into {target_name}"
            sig = _now_signature()
            merge_oid = r.create_commit(
                "HEAD",
                sig,
                sig,
                merge_msg,
                tree_oid,
                [head_oid, source_oid],
            )
            ref = r.lookup_reference(f"refs/heads/{target_name}")
            ref.set_target(merge_oid)
            r.checkout_head(
                strategy=pygit2.GIT_CHECKOUT_SAFE | pygit2.GIT_CHECKOUT_RECREATE_MISSING,
            )
        except pygit2.GitError as exc:
            raise GitError(f"Failed to create merge commit: {exc}") from exc
        _clear_merge_state(r)
    return True


def _collect_conflicts(repo: pygit2.Repository) -> list[str]:
    """Return the list of paths currently in conflict in the index."""
    conflicts: list[str] = []
    conflicts_attr = getattr(repo.index, "conflicts", None)
    if not conflicts_attr:
        return conflicts
    for entry in conflicts_attr:
        for side in entry:
            if side is not None:
                conflicts.append(side.path)
                break
    return conflicts


def conflicting_paths(repo: RepositoryManager | pygit2.Repository) -> list[str]:
    """Return conflicting index paths after re-reading the index from disk."""
    with unwrap(repo) as r:
        try:
            r.index.read(force=True)
            return _collect_conflicts(r)
        except (OSError, pygit2.GitError) as exc:
            raise GitError(f"Cannot read index conflicts: {exc}") from exc


def ensure_safe_tree_update(
    repo: RepositoryManager | pygit2.Repository,
    target: str,
    action: str,
) -> None:
    """Refuse a forced checkout/reset that would destroy local files.

    Untracked and ignored files are allowed unless a path in the destination
    tree would overwrite them (including file/directory collisions).
    """
    try:
        _ensure_safe_tree_update(repo, target, action)
    except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
        raise GitError(f"Cannot verify worktree safety before {action}: {exc}") from exc


def _untracked_tree_collision(
    r: pygit2.Repository, path: str, destinations: set[str], directories: set[str],
) -> str | None:
    """Find the actual obstruction inside a possibly collapsed status directory.

    libgit2 can report an ignored directory as one entry even with
    ``untracked_files='all'``. Existing directories may contain unrelated files;
    inspect only destination paths and their ancestors, without following links.
    """
    normalized = os.path.normcase(path).replace("\\", "/").rstrip("/")
    ancestors = {normalized[:i] for i, char in enumerate(normalized) if char == "/"}
    if normalized in destinations or ancestors & destinations:
        return path
    if normalized not in directories:
        return None
    if not path.endswith("/"):
        return path
    for destination in sorted(destinations):
        if not destination.startswith(normalized + "/"):
            continue
        current = Path(r.workdir)
        parts = destination.split("/")
        for index, part in enumerate(parts):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                break
            is_reparse = getattr(info, "st_file_attributes", 0) & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0,
            )
            if index == len(parts) - 1 or not stat.S_ISDIR(info.st_mode) or is_reparse:
                return "/".join(parts[:index + 1])
    return None


def _ensure_safe_tree_update(
    repo: RepositoryManager | pygit2.Repository, target: str, action: str,
) -> None:
    with unwrap(repo) as r:
        r.index.read(force=True)
        dirty = _dirty_paths(r)
        tree = r.revparse_single(target).peel(pygit2.Commit).tree
        destinations: set[str] = set()

        def collect(node: pygit2.Tree, prefix: str = "") -> None:
            for entry in node:
                path = prefix + entry.name
                if entry.type == pygit2.GIT_OBJECT_TREE:
                    collect(r[entry.id], path + "/")
                else:
                    destinations.add(os.path.normcase(path).replace("\\", "/"))

        collect(tree)
        directories = {
            path[:i]
            for path in destinations
            for i, char in enumerate(path)
            if char == "/"
        }
        for path, flags in r.status(untracked_files="all", ignored=True).items():
            if flags & (pygit2.GIT_STATUS_CONFLICTED | pygit2.GIT_STATUS_WT_UNREADABLE):
                dirty.append(path)
            if not flags & (pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED):
                continue
            collision = _untracked_tree_collision(r, path, destinations, directories)
            if collision is not None:
                dirty.append(collision)
        if dirty:
            raise DirtyWorkTreeError(
                f"Cannot {action}: uncommitted changes or untracked/ignored files "
                f"would be lost. Commit, stash or move them first: {', '.join(sorted(set(dirty)))}",
            )


def _clear_merge_state(repo: pygit2.Repository) -> None:
    """Remove in-progress merge state files from the git dir."""
    gd = _git_dir(repo)
    for state_file in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "MERGE_AUTO"):
        path = gd / state_file
        if path.is_file():
            try:
                path.unlink()
            except OSError as exc:
                raise GitError(
                    f"Failed to clear {state_file}: {exc}",
                ) from exc


def rebase_branch(
    repo: RepositoryManager | pygit2.Repository,
    upstream: str,
) -> None:
    """Rebase the current branch onto ``upstream`` via the ``git`` CLI."""
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot rebase: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot rebase in detached HEAD state. "
                "Switch to a branch first.",
            )
        if r.workdir is None:
            raise GitError("Cannot rebase a bare repository.")
        try:
            completed = _run_git_in_workdir(
                r,
                ["rebase", upstream],
                timeout=300.0,
            )
        except GitError as exc:
            text = str(exc)
            if "conflict" in text.lower():
                raise RebaseConflictError(
                    "Rebase stopped with conflicts. Resolve externally or abort the rebase.\n"
                    f"{text}",
                ) from exc
            raise
    if completed.returncode != 0:
        if "conflict" in (completed.stderr + completed.stdout).lower():
            raise RebaseConflictError(
                "Rebase stopped with conflicts. Resolve externally or abort the rebase.\n"
                f"{completed.stderr}",
            )
        raise GitError(f"Rebase failed: {completed.stderr.strip() or completed.stdout.strip()}")


# ----- merge / rebase / revert state checks and abort ----------------------


def _git_dir(repo: pygit2.Repository) -> Path:
    """Return the path to the repository's git directory."""
    return Path(repo.path)


def is_merge_in_progress(repo: RepositoryManager | pygit2.Repository) -> bool:
    """Return ``True`` if a merge is in progress (``MERGE_HEAD`` exists)."""
    with unwrap(repo) as r:
        merge_head = _git_dir(r) / "MERGE_HEAD"
    return merge_head.is_file()


def merge_head_oid(repo: RepositoryManager | pygit2.Repository) -> str | None:
    """Return the OID recorded in ``MERGE_HEAD``, or ``None``."""
    with unwrap(repo) as r:
        path = _git_dir(r) / "MERGE_HEAD"
    if not path.is_file():
        return None
    try:
        first_line = path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    return first_line or None


def is_rebase_in_progress(repo: RepositoryManager | pygit2.Repository) -> bool:
    """Return ``True`` if a rebase is in progress."""
    with unwrap(repo) as r:
        if r.is_bare:
            return False
        gd = _git_dir(r)
    return (gd / "rebase-apply").is_dir() or (gd / "rebase-merge").is_dir()


def _refresh_index(repo: pygit2.Repository) -> None:
    """Reload the in-memory index after an external Git mutation."""
    repo.index.read(force=True)


def _run_git_in_workdir(
    repo: pygit2.Repository,
    args: list[str],
    *,
    timeout: float = 60.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in ``repo.workdir``; raise domain errors on failure."""
    workdir = repo.workdir
    if workdir is None:
        raise GitError("Cannot run git in a bare repository.")
    git = shutil.which("git")
    if git is None:
        raise GitNotInstalledError("`git` CLI is not in PATH.")
    try:
        completed = subprocess.run(
            [git, *args],
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        _refresh_index(repo)
        return completed
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            f"git {' '.join(args)} timed out after {timeout:.0f}s",
        ) from exc
    except OSError as exc:
        raise GitError(f"Failed to spawn git: {exc}") from exc


def abort_merge(repo: RepositoryManager | pygit2.Repository) -> None:
    """Abort the in-progress merge via ``git merge --abort``."""
    with unwrap(repo) as r:
        if not is_merge_in_progress(r):
            raise GitError("No merge in progress.")
        completed = _run_git_in_workdir(r, ["merge", "--abort"])
    if completed.returncode != 0:
        raise GitError(
            f"git merge --abort failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def abort_rebase(repo: RepositoryManager | pygit2.Repository) -> None:
    """Abort the in-progress rebase via ``git rebase --abort``."""
    with unwrap(repo) as r:
        if not is_rebase_in_progress(r):
            raise GitError("No rebase in progress.")
        completed = _run_git_in_workdir(r, ["rebase", "--abort"])
    if completed.returncode != 0:
        raise GitError(
            f"git rebase --abort failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def cherry_pick(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    *,
    create_commit: bool = False,
) -> CommitInfo:
    """Cherry-pick ``sha`` onto the current HEAD.

    By default the change is only staged (HEAD does not move). With
    ``create_commit=True`` the staged result is committed immediately with
    the original message and authorship.
    """
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot cherry-pick: HEAD is unborn.")
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        try:
            r.cherrypick(commit.id)
        except pygit2.GitError as exc:
            raise GitError(f"Cherry-pick failed: {exc}") from exc
        conflicts = _collect_conflicts(r)
        if conflicts:
            raise MergeConflictError(
                f"Cherry-pick of {sha!r} produced conflicts.",
                conflicting_paths=conflicts,
            )
        if create_commit:
            created = commit_changes(
                r,
                commit.message,
                author=commit.author,
                stage_all=False,
            )
            r.state_cleanup()
            return created
        head = r[r.head.target]
    return _to_commit_info(head)


def revert(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> CommitInfo:
    """Apply the inverse of ``sha`` to the index and worktree without committing."""
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot revert: HEAD is unborn.")
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        try:
            r.revert(commit)
        except pygit2.GitError as exc:
            raise GitError(f"Revert failed: {exc}") from exc
        conflicts = _collect_conflicts(r)
        if conflicts:
            raise MergeConflictError(
                f"Revert of {sha!r} produced conflicts.",
                conflicting_paths=conflicts,
            )
        head = r[r.head.target]
    return _to_commit_info(head)


def revert_head_oid(repo: RepositoryManager | pygit2.Repository) -> str | None:
    """Return the commit being reverted, including in a linked worktree."""
    with unwrap(repo) as r:
        marker = _git_dir(r) / "REVERT_HEAD"
        try:
            return marker.read_text(encoding="ascii").strip() if marker.is_file() else None
        except (OSError, UnicodeError) as exc:
            raise GitError(f"Cannot read revert state: {exc}") from exc


def _commit_revert_result(
    r: pygit2.Repository, sha: str, author: pygit2.Signature | None,
) -> CommitInfo:
    """Commit only the prepared index, retaining operation state on failure."""
    try:
        commit = r.revparse_single(sha).peel(pygit2.Commit)
        r.index.read(force=True)
        if r.index.conflicts:
            raise MergeConflictError(
                "Revert still has unresolved conflicts.", conflicting_paths=_collect_conflicts(r),
            )
        subject = commit.message.splitlines()[0] if commit.message else str(commit.id)[:7]
        message = f'Revert "{subject}"\n\nThis reverts commit {commit.id}.\n'
        result = commit_changes(r, message, author=author, stage_all=False)
        r.state_cleanup()
        return result
    except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
        raise GitError(f"Cannot complete revert: {exc}") from exc


def _ensure_revert_paths_safe(
    r: pygit2.Repository, commit: pygit2.Commit, mainline: int,
) -> None:
    """Protect ignored files too: libgit2's default revert checkout replaces them."""
    if not commit.parent_ids:
        return
    parent = commit.parents[mainline - 1 if mainline else 0]
    destinations = {
        os.path.normcase(delta.new_file.path).replace("\\", "/")
        for delta in r.diff(commit.tree, parent.tree).deltas
        if delta.status != pygit2.GIT_DELTA_DELETED
    }
    directories = {
        path[:i] for path in destinations for i, char in enumerate(path) if char == "/"
    }
    for path, flags in r.status(untracked_files="all", ignored=True).items():
        if not flags & (pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED):
            continue
        collision = _untracked_tree_collision(r, path, destinations, directories)
        if collision is not None:
            raise DirtyWorkTreeError(
                f"Cannot revert: untracked or ignored path {collision!r} would be overwritten. "
                "Move or stash it first.",
            )


def revert_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    *,
    author: pygit2.Signature | None = None,
    mainline: int = 0,
) -> CommitInfo:
    """Revert ``sha`` with a new commit on the checked-out local branch.

    Require a clean tracked index/worktree and no unfinished Git operation.
    ``mainline`` is the one-based parent to retain for a merge commit.
    Conflicts leave REVERT_HEAD and the index available for external resolution
    or :func:`abort_revert`.
    """
    with unwrap(repo) as r:
        try:
            if r.is_bare or r.head_is_unborn or r.head_is_detached:
                raise GitError("Cannot revert a commit: switch to a local branch first.")
            if r.state() != _REPO_STATE_NONE:
                raise GitError("Finish or abort the current Git operation before reverting.")
            try:
                commit = r.revparse_single(sha).peel(pygit2.Commit)
            except (KeyError, ValueError, pygit2.GitError) as exc:
                raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
            if len(commit.parent_ids) > 1 and not 1 <= mainline <= len(commit.parent_ids):
                raise GitError("Choose the mainline parent when reverting a merge commit.")
            if len(commit.parent_ids) <= 1 and mainline:
                raise GitError("A mainline parent is only supported for merge commits.")
            r.index.read(force=True)
            if any(flags & _CONFLICTING_STATUS_FLAGS for flags in r.status().values()):
                raise DirtyWorkTreeError("Commit or stash local changes before reverting a commit.")
            _ensure_revert_paths_safe(r, commit, mainline)
            if mainline:
                completed = _run_git_in_workdir(
                    r, ["revert", "--no-commit", "-m", str(mainline), str(commit.id)],
                )
                r.index.read(force=True)
                conflicts = _collect_conflicts(r)
                if conflicts:
                    raise MergeConflictError(
                        f"Revert of {sha!r} produced conflicts.", conflicting_paths=conflicts,
                    )
                if completed.returncode:
                    raise GitError(f"Revert failed: {completed.stderr.strip()}")
            else:
                revert(r, str(commit.id))
            if r.index.write_tree() == r.head.peel(pygit2.Commit).tree_id:
                r.state_cleanup()
                raise GitError("The selected commit has no changes to revert on this branch.")
            return _commit_revert_result(r, str(commit.id), author)
        except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Revert failed: {exc}") from exc


def abort_revert(repo: RepositoryManager | pygit2.Repository) -> None:
    """Abort a single in-progress revert, preserving unrelated local changes."""
    with unwrap(repo) as r:
        if not revert_head_oid(r):
            raise GitError("No revert in progress.")
        completed = _run_git_in_workdir(r, ["revert", "--abort"])
        if completed.returncode:
            raise GitError(f"Cannot abort revert: {completed.stderr.strip()}")
        try:
            r.index.read(force=True)
        except (OSError, pygit2.GitError) as exc:
            raise GitError(f"Cannot refresh index after aborting revert: {exc}") from exc


def drop_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> None:
    """Remove ``sha`` from the current branch's history."""
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot drop a commit: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot drop a commit in detached HEAD state. "
                "Switch to a branch first.",
            )
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        if len(commit.parent_ids) > 1:
            raise GitError("Cannot drop a merge commit.")
        if not commit.parent_ids:
            raise GitError("Cannot drop the root commit.")
        if r.head.target == commit.id:
            ensure_safe_tree_update(r, str(commit.parent_ids[0]), f"drop {sha[:7]}")
            reset(r, str(commit.parent_ids[0]), mode="hard")
            return
        if not r.descendant_of(r.head.target, commit.id):
            raise GitError(
                f"Commit {sha[:7]} is not an ancestor of HEAD; "
                "only commits on the current branch can be dropped.",
            )
        full_sha = str(commit.id)
        completed = _run_git_in_workdir(
            r,
            ["rebase", "--onto", f"{full_sha}^", full_sha],
            timeout=300.0,
        )
    if completed.returncode != 0:
        if "conflict" in (completed.stderr + completed.stdout).lower():
            raise RebaseConflictError(
                f"Drop of {sha[:7]} stopped with conflicts. "
                "Resolve externally or abort the rebase.\n"
                f"{completed.stderr}",
            )
        raise GitError(
            f"Drop commit failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def edit_commit_message(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    message: str,
) -> CommitInfo:
    """Rewrite the message of ``sha`` and return the new commit."""
    if not message or not message.strip():
        raise GitError("Commit message must not be empty.")
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot edit a commit message: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot edit a commit message in detached HEAD state. "
                "Switch to a branch first.",
            )
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        if r.head.target == commit.id:
            new_oid = r.create_commit(
                None,
                commit.author,
                _now_signature(),
                message,
                commit.tree_id,
                list(commit.parent_ids),
            )
            r.head.set_target(new_oid, "amend: rewrite commit message")
            return _to_commit_info(r[new_oid])
        if not r.descendant_of(r.head.target, commit.id):
            raise GitError(
                f"Commit {sha[:7]} is not an ancestor of HEAD; "
                "only commits on the current branch can be reworded.",
            )
        new_info = _reword_history(r, commit, message)
    return new_info


def _reword_history(
    r: pygit2.Repository,
    commit: pygit2.Commit,
    message: str,
) -> CommitInfo:
    """Rewrite a commit and its descendants, preserving the original DAG."""
    head = r.head
    original_head = head.target
    replacements: dict[pygit2.Oid, pygit2.Oid] = {}
    try:
        walk = r.walk(original_head, pygit2.GIT_SORT_TOPOLOGICAL | pygit2.GIT_SORT_REVERSE)
        for current in walk:
            parents = [replacements.get(parent, parent) for parent in current.parent_ids]
            if current.id != commit.id and parents == current.parent_ids:
                continue
            replacements[current.id] = r.create_commit(
                None, current.author, current.committer,
                message if current.id == commit.id else current.message,
                current.tree_id, parents,
            )
        if r.head.name != head.name or r.head.target != original_head:
            raise GitError("HEAD changed while rewriting history; the branch was not updated.")
        head.set_target(replacements[original_head], "reword: rewrite commit message")
        return _to_commit_info(r[replacements[commit.id]])
    except (KeyError, ValueError, pygit2.GitError) as exc:
        raise GitError(f"Cannot rewrite commit message: {exc}") from exc


def is_commit_pushed(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> bool:
    """Return ``True`` when ``sha`` is reachable from any remote ref."""
    with unwrap(repo) as r:
        try:
            commit = r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        try:
            for name in r.listall_references():
                if not name.startswith("refs/remotes/"):
                    continue
                try:
                    tip = r.references[name].resolve().target
                except KeyError:
                    continue  # A dangling remote HEAD does not identify a published commit.
                if tip == commit.id or r.descendant_of(tip, commit.id):
                    return True
        except (ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot check remote references: {exc}") from exc
    return False


def _name_rev(repo: pygit2.Repository, sha: str, refs: str) -> str | None:
    """``git name-rev --name-only`` of ``sha`` against ``refs``."""
    completed = _run_git_in_workdir(
        repo,
        ["name-rev", "--name-only", "--no-undefined", f"--refs={refs}", sha],
        timeout=10.0,
    )
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def branch_of_commit(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
) -> BranchAttribution | None:
    """Return the branch ``sha`` was developed on (first-parent lineage), or ``None``."""
    with unwrap(repo) as r:
        try:
            r.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc

        priority: list[tuple[str, str]] = []
        try:
            head_name = r.head.name
        except pygit2.GitError:
            head_name = ""
        if head_name.startswith("refs/heads/"):
            priority.append((head_name, head_name[len("refs/heads/"):]))
        for trunk in ("main", "master"):
            priority.append((f"refs/heads/{trunk}", trunk))
            priority.append((f"refs/remotes/origin/{trunk}", f"origin/{trunk}"))
        seen: set[str] = set()
        for ref, display in priority:
            if ref in seen:
                continue
            seen.add(ref)
            try:
                r.references[ref]
            except KeyError:
                continue
            contained = _run_git_in_workdir(
                r,
                ["merge-base", "--is-ancestor", sha, ref],
                timeout=10.0,
            )
            if contained.returncode != 0:
                continue
            name = _name_rev(r, sha, ref)
            if name is not None and "^" not in name:
                return BranchAttribution(display, certain=True)

        for pattern in ("refs/heads/*", "refs/remotes/*"):
            name = _name_rev(r, sha, pattern)
            if name is None:
                continue
            certain = "^" not in name
            name = re.split(r"[~^]", name, maxsplit=1)[0]
            if name.startswith("remotes/"):
                name = name[len("remotes/"):]
            return BranchAttribution(name, certain)
    return None


def squash_commits(
    repo: RepositoryManager | pygit2.Repository,
    shas: list[str],
    message: str,
) -> CommitInfo:
    """Squash a contiguous first-parent chain of commits into one."""
    if not message or not message.strip():
        raise GitError("Commit message must not be empty.")
    if len(shas) < 2:
        raise GitError("Squash requires at least two commits.")
    with unwrap(repo) as r:
        if r.head_is_unborn:
            raise GitError("Cannot squash commits: HEAD is unborn.")
        if r.head_is_detached:
            raise GitError(
                "Cannot squash commits in detached HEAD state. "
                "Switch to a branch first.",
            )
        commits: list[pygit2.Commit] = []
        for sha in shas:
            try:
                commits.append(r.revparse_single(sha).peel(pygit2.Commit))
            except (KeyError, pygit2.GitError, ValueError) as exc:
                raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        for i, commit in enumerate(commits):
            if len(commit.parent_ids) > 1:
                raise GitError(
                    f"Cannot squash merge commit {str(commit.id)[:7]}.",
                )
            if i + 1 < len(commits):
                nxt = commits[i + 1]
                if not commit.parent_ids or commit.parent_ids[0] != nxt.id:
                    raise GitError(
                        "Selected commits do not form a contiguous chain.",
                    )
        oldest = commits[-1]
        if not oldest.parent_ids:
            raise GitError("Cannot squash the root commit.")
        if is_commit_pushed(r, str(oldest.id)):
            raise GitError("Cannot squash a published commit.")
        if (
            r.head.target != commits[0].id
            and not r.descendant_of(r.head.target, commits[0].id)
        ):
            raise GitError(
                "Selected commits are not ancestors of HEAD; "
                "only commits on the current branch can be squashed.",
            )
        base_sha = str(oldest.parent_ids[0])
        if r.head.target == commits[0].id:
            top = commits[0]
            new_oid = r.create_commit(
                None,
                oldest.author,
                _now_signature(),
                message,
                top.tree_id,
                [oldest.parent_ids[0]],
            )
            r.head.set_target(new_oid, "squash: collapse tip range")
            return _to_commit_info(r[new_oid])
        new_oid = _squash_via_interactive_rebase(
            r,
            [str(c.id) for c in reversed(commits)],
            base_sha,
            message,
        )
        return _to_commit_info(r[new_oid])


def _squash_via_interactive_rebase(
    r: pygit2.Repository,
    range_shas_oldest_first: list[str],
    base_sha: str,
    message: str,
) -> pygit2.Oid:
    """Squash ``range_shas_oldest_first`` via ``git rebase -i``."""
    import sys
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="git_py_cli_squash_"))
    try:
        seq_script = tmp / "seq_editor.py"
        seq_script.write_text(
            "import sys\n"
            f"oldest = {range_shas_oldest_first[0]!r}\n"
            f"range_shas = {range_shas_oldest_first!r}\n"
            "path = sys.argv[1]\n"
            "with open(path, encoding='utf-8') as fh:\n"
            "    lines = fh.readlines()\n"
            "with open(path, 'w', encoding='utf-8') as fh:\n"
            "    for line in lines:\n"
            "        parts = line.split()\n"
            "        if len(parts) >= 2 and parts[0] == 'pick':\n"
            "            for full in range_shas:\n"
            "                if full.startswith(parts[1]) and full != oldest:\n"
            "                    line = line.replace('pick', 'squash', 1)\n"
            "                    break\n"
            "        fh.write(line)\n",
            encoding="utf-8",
        )
        msg_file = tmp / "message.txt"
        msg_file.write_text(message, encoding="utf-8")
        msg_script = tmp / "msg_editor.py"
        msg_script.write_text(
            "import shutil\n"
            "import sys\n"
            f"shutil.copyfile({str(msg_file)!r}, sys.argv[1])\n",
            encoding="utf-8",
        )
        python = sys.executable or "python"
        env = {
            **os.environ,
            "GIT_SEQUENCE_EDITOR": f'"{python}" "{seq_script}"',
            "GIT_EDITOR": f'"{python}" "{msg_script}"',
        }
        completed = _run_git_in_workdir(
            r,
            ["rebase", "-i", base_sha],
            timeout=300.0,
            env=env,
        )
        if completed.returncode != 0:
            if "conflict" in (completed.stderr + completed.stdout).lower():
                raise RebaseConflictError(
                    "Squash stopped with conflicts. "
                    "Resolve externally or abort the rebase.\n"
                    f"{completed.stderr}",
                )
            raise GitError(
                f"Squash failed: "
                f"{completed.stderr.strip() or completed.stdout.strip()}",
            )
        tip = r[r.head.target]
        chain = [tip]
        while chain[-1].parent_ids and str(chain[-1].parent_ids[0]) != base_sha:
            chain.append(r[chain[-1].parent_ids[0]])
        if str(chain[-1].parent_ids[0] if chain[-1].parent_ids else "") != base_sha:
            raise GitError("Squash result sanity check failed: base not found.")
        return chain[-1].id
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def snapshot_index_entry(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> tuple[str, int] | None:
    """Return the index OID and mode for ``path``, or ``None`` when absent."""
    with unwrap(repo) as r:
        try:
            r.index.read(force=True)
            entry = r.index[path]
        except KeyError:
            return None
        except (OSError, pygit2.GitError) as exc:
            raise GitError(f"Failed to read index entry for {path!r}: {exc}") from exc
        return str(entry.id), int(entry.mode)


def restore_index_entry(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
    snapshot: tuple[str, int] | None,
) -> None:
    """Restore one index entry from :func:`snapshot_index_entry`."""
    with unwrap(repo) as r:
        try:
            r.index.read(force=True)
            if snapshot is None:
                if path in r.index:
                    r.index.remove(path)
            else:
                oid, mode = snapshot
                entry = pygit2.IndexEntry(
                    path,
                    pygit2.Oid(hex=oid),
                    pygit2.enums.FileMode(mode),
                )
                r.index.add(entry)
            r.index.write()
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to restore index entry for {path!r}: {exc}") from exc


def unstage_changes(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Reset the index entry for ``path`` to match ``HEAD`` (``git reset HEAD -- <path>``)."""
    with unwrap(repo) as r:
        try:
            r.index.read(force=True)
        except (OSError, pygit2.GitError) as exc:
            raise GitError(f"Failed to read index before unstaging {path!r}: {exc}") from exc
        if path in r.index:
            if r.head_is_unborn:
                r.index.remove(path)
                r.index.write()
                return
        else:
            if r.head_is_unborn:
                return
            try:
                r.revparse_single(f"HEAD:{path}")
            except (KeyError, pygit2.GitError, ValueError):
                return
        workdir = r.workdir
    if workdir is None:
        raise GitError("Cannot unstage in a bare repository.")
    completed = _run_git_in_workdir(r, ["reset", "HEAD", "--", path], timeout=30.0)
    if completed.returncode != 0:
        raise GitError(
            f"Failed to unstage {path!r}: "
            f"{completed.stderr.strip() or completed.stdout.strip()}",
        )


def reset(
    repo: RepositoryManager | pygit2.Repository,
    target: str,
    mode: str = "mixed",
) -> None:
    """Reset ``HEAD`` to ``target`` (``soft``, ``mixed``, or ``hard``)."""
    modes = {
        "soft": pygit2.GIT_RESET_SOFT,
        "mixed": pygit2.GIT_RESET_MIXED,
        "hard": pygit2.GIT_RESET_HARD,
    }
    if mode not in modes:
        raise GitError(f"Invalid reset mode: {mode!r}. Use one of {sorted(modes)}.")
    with unwrap(repo) as r:
        try:
            commit = r.revparse_single(target).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown target: {target!r}") from exc
        try:
            r.reset(commit.id, modes[mode])
        except pygit2.GitError as exc:
            raise GitError(f"Reset failed: {exc}") from exc


# ----- stash ----------------------------------------------------------------


def _stash_ref_oid(repo: pygit2.Repository) -> str | None:
    """Read the stash tip; distinguish a missing stash from an unreadable ref."""
    try:
        return str(repo.lookup_reference("refs/stash").resolve().target)
    except KeyError:
        return None
    except (pygit2.GitError, ValueError) as exc:
        raise GitError(f"Stash lookup failed: {exc}") from exc


def _file_lock_details(details: str) -> tuple[str | None, bool, bool]:
    """Extract libgit2's path and recognize a sharing/locking violation."""
    match = re.search(r"could not (rmdir|remove|unlink|open) '(.+)': (.*)", details, re.S)
    path = match[2] if match else None
    reason = (match[3] if match else details).casefold()
    markers = [
        "being used by another process",
        "another process has locked",
        "занят другим процессом",
        "другой процесс заблокировал",
        "sharing violation",
    ]
    if os.name == "nt":
        import ctypes

        markers.extend(ctypes.FormatError(code).strip().casefold() for code in (32, 33))
    locked = any(marker and marker in reason for marker in markers)
    return path, bool(match and match[1] == "rmdir"), locked


def _stash_save_error(
    repo: pygit2.Repository, previous_oid: str | None, details: str,
) -> StashSaveError:
    try:
        current_oid = _stash_ref_oid(repo)
    except GitError:
        current_oid = None
    saved_oid = current_oid if current_oid != previous_oid else None
    path, is_directory, locked = _file_lock_details(details)
    if saved_oid:
        message = (
            f"Stash {saved_oid[:12]} сохранён, но очистка рабочей папки не завершена.\n"
            "Часть изменений осталась в Uncommitted Changes."
        )
    else:
        message = "Не удалось завершить создание stash."
    if locked:
        subject = "Папка занята" if is_directory else "Файл занят" if path else "Путь занят"
        message += f"\n\n{subject} другим процессом."
        if path:
            message += f"\n{path}"
        message += (
            "\n\nЗакройте использующую этот путь программу или перейдите из этой папки "
            "в терминале. Затем проверьте оставшиеся изменения."
        )
    else:
        message += f"\n\nПричина: {details}"
    return StashSaveError(
        message, details=details, saved_oid=saved_oid, blocked_path=path, is_locked=locked,
    )


def stash_push(
    repo: RepositoryManager | pygit2.Repository,
    message: str = "WIP",
    include_untracked: bool = True,
    paths: list[str] | None = None,
) -> str | None:
    """Stash uncommitted changes; returns the stash OID, or ``None`` if clean."""
    with unwrap(repo) as r:
        previous_oid = _stash_ref_oid(r)
        try:
            oid = r.stash(
                _now_signature(),
                message,
                include_untracked=include_untracked,
                paths=paths,
            )
        except (pygit2.GitError, KeyError) as exc:
            msg = str(exc).lower()
            if "nothing to stash" in msg:
                return None
            raise _stash_save_error(r, previous_oid, str(exc)) from exc
    return str(oid) if oid else None


def stash_push_staged(
    repo: RepositoryManager | pygit2.Repository,
    message: str = "WIP staged",
) -> str | None:
    """Stash only the staged (index) changes, leaving unrelated worktree edits intact."""
    with unwrap(repo) as r:
        staged_paths: list[str] = []
        for path, flag in r.status().items():
            if flag & _STAGED_FLAGS:
                staged_paths.append(path)
        if not staged_paths:
            return None
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot stash in a bare repository.")
        previous_oid = _stash_ref_oid(r)
    args = ["stash", "push", "-m", message, "--"] + staged_paths
    completed = _run_git_in_workdir(r, args, timeout=30.0)
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        if "no local changes to save" in stderr.lower():
            return None
        raise _stash_save_error(r, previous_oid, stderr) from None
    return stash_oid_at(repo, 0)


def stash_pop(
    repo: RepositoryManager | pygit2.Repository,
    index: int = 0,
    *,
    reinstate_index: bool = False,
) -> None:
    """Apply and drop the stash at ``index`` (0 is the most recent)."""
    with unwrap(repo) as r:
        try:
            r.stash_pop(index, reinstate_index=reinstate_index)
        except (pygit2.GitError, KeyError) as exc:
            conflicts = _collect_conflicts(r)
            if conflicts:
                raise MergeConflictError(
                    "Stash pop produced conflicts.",
                    conflicting_paths=conflicts,
                ) from exc
            raise GitError(f"Stash pop failed: {exc}") from exc


def stash_apply(
    repo: RepositoryManager | pygit2.Repository,
    index: int = 0,
) -> None:
    """Apply the stash at ``index`` without removing it from the stash list."""
    with unwrap(repo) as r:
        try:
            r.stash_apply(index)
        except (pygit2.GitError, KeyError) as exc:
            conflicts = _collect_conflicts(r)
            if conflicts:
                raise MergeConflictError(
                    "Stash apply produced conflicts.",
                    conflicting_paths=conflicts,
                ) from exc
            raise GitError(f"Stash apply failed: {exc}") from exc


def stash_drop(
    repo: RepositoryManager | pygit2.Repository,
    index: int = 0,
) -> None:
    """Remove the stash at ``index`` from the stash list."""
    with unwrap(repo) as r:
        try:
            r.stash_drop(index)
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Stash drop failed: {exc}") from exc


def stash_oid_at(
    repo: RepositoryManager | pygit2.Repository,
    index: int,
) -> str | None:
    """Return the OID of the stash commit at ``index``, or ``None`` if out of range."""
    with unwrap(repo) as r:
        try:
            for idx, entry in enumerate(r.listall_stashes()):
                if idx == index:
                    sha = entry.commit_id if hasattr(entry, "commit_id") else entry
                    return str(sha)
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Stash lookup failed: {exc}") from exc
    return None


def find_stash_index_by_oid(
    repo: RepositoryManager | pygit2.Repository,
    oid: str,
) -> int | None:
    """Return the current stash-list index for ``oid``, or ``None`` if absent."""
    wanted = oid.lower()
    with unwrap(repo) as r:
        try:
            for index, entry in enumerate(r.listall_stashes()):
                entry_oid = entry.commit_id if hasattr(entry, "commit_id") else entry
                if str(entry_oid).lower() == wanted:
                    return index
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Stash lookup failed: {exc}") from exc
    return None


def stash_affected_paths(
    repo: RepositoryManager | pygit2.Repository,
    index: int,
) -> set[str]:
    """List worktree and index paths that applying a stash may change."""
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot apply a stash in a bare repository.")
        try:
            oid = stash_oid_at(r, index)
            if oid is None:
                raise GitError(f"Stash apply failed: stash index {index} was not found.")
            stash_commit = r[pygit2.Oid(hex=oid)].peel(pygit2.Commit)
            if not stash_commit.parents:
                raise GitError(f"Stash apply failed: {oid} is not a valid stash commit.")

            paths: set[str] = set()
            for patch in r.diff(stash_commit.parents[0].tree, stash_commit.tree):
                old_path = patch.delta.old_file.path
                new_path = patch.delta.new_file.path
                if old_path:
                    paths.add(old_path)
                if new_path:
                    paths.add(new_path)

            if len(stash_commit.parents) >= 2:
                for patch in r.diff(
                    stash_commit.parents[0].tree,
                    stash_commit.parents[1].tree,
                ):
                    old_path = patch.delta.old_file.path
                    new_path = patch.delta.new_file.path
                    if old_path:
                        paths.add(old_path)
                    if new_path:
                        paths.add(new_path)

            if len(stash_commit.parents) >= 3:
                _collect_tree_paths(r, stash_commit.parents[2].tree, paths)

            return paths
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to list stash paths: {exc}") from exc


def snapshot_stash_apply_state(
    repo: RepositoryManager | pygit2.Repository,
    index: int,
) -> tuple[dict[str, bytes], set[str], dict[str, str]]:
    """Capture worktree and index paths that applying a stash may change."""
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot apply a stash in a bare repository.")
        try:
            paths = stash_affected_paths(r, index)
            root = Path(workdir)
            path_contents: dict[str, bytes] = {}
            missing_paths: set[str] = set()
            index_entries: dict[str, str] = {}
            r.index.read(force=True)
            for path in paths:
                full_path = root / path
                if full_path.exists() or full_path.is_symlink():
                    path_contents[path] = full_path.read_bytes()
                else:
                    missing_paths.add(path)
                try:
                    entry = r.index[path]
                except KeyError:
                    index_entries[path] = ""
                else:
                    index_entries[path] = f"{entry.id}:{int(entry.mode)}"
        except GitError:
            raise
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to snapshot stash apply state: {exc}") from exc
    return path_contents, missing_paths, index_entries


def _collect_tree_paths(
    repo: pygit2.Repository,
    tree: pygit2.Tree,
    paths: set[str],
    prefix: str = "",
) -> None:
    """Add every non-tree path below ``tree`` to ``paths``."""
    for entry in tree:
        path = f"{prefix}/{entry.name}" if prefix else entry.name
        obj = repo[entry.id]
        if isinstance(obj, pygit2.Tree):
            _collect_tree_paths(repo, obj, paths, path)
        else:
            paths.add(path)


def restore_stash_apply_state(
    repo: RepositoryManager | pygit2.Repository,
    path_contents: dict[str, bytes],
    missing_paths: set[str],
    index_entries: dict[str, str],
) -> None:
    """Restore a snapshot returned by :func:`snapshot_stash_apply_state`."""
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot restore stash state in a bare repository.")
        root = Path(workdir)
        try:
            for path, content in path_contents.items():
                full_path = root / path
                if full_path.is_dir() and not full_path.is_symlink():
                    raise GitError(
                        f"Cannot restore {path!r}: a directory now exists at that path.",
                    )
                if full_path.is_symlink():
                    full_path.unlink()
                full_path.parent.mkdir(parents=True, exist_ok=True)
                full_path.write_bytes(content)

            for path in missing_paths:
                full_path = root / path
                if full_path.is_dir() and not full_path.is_symlink():
                    raise GitError(
                        f"Cannot remove applied path {path!r}: it is now a directory.",
                    )
                if full_path.exists() or full_path.is_symlink():
                    full_path.unlink()

            r.index.read(force=True)
            for path, serialised_entry in index_entries.items():
                if not serialised_entry:
                    if path in r.index:
                        r.index.remove(path)
                    continue
                oid, mode = serialised_entry.rsplit(":", 1)
                r.index.add(
                    pygit2.IndexEntry(
                        path,
                        pygit2.Oid(hex=oid),
                        pygit2.enums.FileMode(int(mode)),
                    ),
                )
            r.index.write()
        except GitError:
            raise
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Failed to restore pre-stash worktree state: {exc}") from exc


def restore_stash(
    repo: RepositoryManager | pygit2.Repository,
    sha: str,
    message: str = "WIP (restored)",
) -> None:
    """Restore a previously-dropped stash via ``git stash store``."""
    with unwrap(repo) as r:
        workdir = r.workdir
    if workdir is None:
        raise GitError("Cannot restore stash in a bare repository.")
    git = shutil.which("git")
    if git is None:
        raise GitNotInstalledError("`git` CLI is not in PATH; stash restore requires it.")
    try:
        completed = subprocess.run(
            [git, "stash", "store", "-m", message, sha],
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30.0,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        _refresh_index(r)
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            "git stash store timed out after 30s",
        ) from exc
    except OSError as exc:
        raise GitError(f"Failed to spawn git: {exc}") from exc
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        raise GitError(f"git stash store failed: {stderr}")


# ----- remotes: push / pull / fetch ----------------------------------------


def _wrap_remote_error(url: str, exc: pygit2.GitError) -> GitError:
    msg = str(exc).lower()
    if "auth" in msg or "credential" in msg:
        return AuthError(f"Authentication failed for {url}: {exc}")
    if "could not resolve" in msg or "network" in msg or "timed out" in msg or "tls" in msg:
        return NetworkError(f"Network error contacting {url}: {exc}")
    return GitError(f"Remote operation against {url} failed: {exc}")


_SCP_URL_RE = re.compile(r"^[\w.-]+@[\w.-]+:")
_SSH_SCHEME_RE = re.compile(r"^(ssh|git\+ssh)://", re.IGNORECASE)


def _extract_repo_name(url: str) -> str | None:
    """Extract the repository directory name from a Git URL."""
    if not url:
        return None
    m = _SCP_URL_RE.match(url)
    if m:
        path_part = url[m.end():]
    else:
        from urllib.parse import urlsplit

        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if not parts.scheme:
            return None
        path_part = parts.path
    if not path_part:
        return None
    segments = [s for s in path_part.split("/") if s]
    if not segments:
        return None
    last = segments[-1]
    if last.endswith(".git"):
        last = last[:-4]
    return last or None


def _url_needs_cli_fallback(url: str) -> bool:
    """Return ``True`` if ``url`` is an SSH URL routed through the git CLI."""
    if not url:
        return False
    return bool(_SCP_URL_RE.match(url) or _SSH_SCHEME_RE.match(url))


def _ssh_environment(ssh_key_path: str | None) -> dict[str, str] | None:
    """Use the selected identity while retaining the system Git/SSH environment."""
    if not ssh_key_path:
        return None
    key = Path(ssh_key_path).expanduser().absolute()
    if not key.is_file():
        raise AuthError(f"SSH private key not found: {key}. Select a key in Settings.")
    env = os.environ.copy()
    env["GIT_SSH_COMMAND"] = (
        f"ssh -i {shlex.quote(key.as_posix())} "
        "-o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    )
    env["GIT_SSH_VARIANT"] = "ssh"
    return env


def _fetch_via_cli(
    repo: pygit2.Repository,
    remote_name: str,
    refspec: Sequence[str] | None,
    ssh_key_path: str | None = None,
) -> None:
    """Run ``git fetch <remote> [refspec...]`` in ``repo``'s workdir."""
    args: list[str] = ["fetch", remote_name]
    if refspec:
        if isinstance(refspec, str):
            args.append(refspec)
        else:
            args.extend(refspec)
    completed = _run_git_in_workdir(repo, args, env=_ssh_environment(ssh_key_path))
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        low = stderr.lower()
        url = remote_name
        if "permission denied" in low or "publickey" in low or "authentication" in low:
            raise AuthError(
                f"Authentication failed for {url}: {stderr}",
            ) from None
        if (
            "could not resolve" in low
            or "connection refused" in low
            or "connection timed out" in low
            or "network" in low
            or "no route" in low
        ):
            raise NetworkError(
                f"Network error contacting {url}: {stderr}",
            ) from None
        raise GitError(f"git fetch {url} failed: {stderr}") from None


def _clone_via_cli(
    url: str,
    path: str,
    bare: bool = False,
    ssh_key_path: str | None = None,
) -> None:
    """Run ``git clone <url> <path>`` (or ``--bare``) outside any repo."""
    git = shutil.which("git")
    if git is None:
        raise GitNotInstalledError("`git` CLI is not in PATH.")
    args: list[str] = ["clone", url, path]
    if bare:
        args.insert(2, "--bare")
    env = _ssh_environment(ssh_key_path)
    try:
        completed = subprocess.run(
            [git, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300.0,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            f"git clone {url} -> {path} timed out: {exc}",
        ) from exc
    except OSError as exc:
        raise GitError(
            f"git clone {url} -> {path} failed to start: {exc}",
        ) from exc
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        low = stderr.lower()
        if "permission denied" in low or "publickey" in low or "authentication" in low:
            raise AuthError(
                f"Authentication failed for {url}: {stderr}",
            ) from None
        if (
            "could not resolve" in low
            or "connection refused" in low
            or "connection timed out" in low
            or "network" in low
            or "no route" in low
        ):
            raise NetworkError(
                f"Network error contacting {url}: {stderr}",
            ) from None
        raise GitError(
            f"git clone {url} -> {path} failed: {stderr}",
        ) from None


def add_remote(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    url: str,
) -> str:
    """Create a new remote called ``name`` pointing at ``url``."""
    if not name or not name.strip():
        raise GitError("Remote name must not be empty.")
    if not url or not url.strip():
        raise GitError("Remote URL must not be empty.")
    with unwrap(repo) as r:
        try:
            remote = r.remotes.create(name, url)
        except (pygit2.AlreadyExistsError, ValueError) as exc:
            raise GitError(f"Remote {name!r} already exists.") from exc
        except pygit2.GitError as exc:
            raise GitError(f"Failed to add remote {name!r}: {exc}") from exc
    return remote.name


def remove_remote(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
) -> None:
    """Delete the remote called ``name``."""
    with unwrap(repo) as r:
        try:
            r.remotes.delete(name)
        except KeyError as exc:
            raise InvalidRefError(f"Unknown remote: {name!r}") from exc
        except pygit2.GitError as exc:
            raise GitError(f"Failed to remove remote {name!r}: {exc}") from exc


def list_remotes(repo: RepositoryManager | pygit2.Repository) -> list[RemoteInfo]:
    """Return a snapshot of every remote configured in ``repo``."""
    with unwrap(repo) as r:
        names = list(r.remotes.names())
        result: list[RemoteInfo] = []
        for remote_name in names:
            remote = r.remotes[remote_name]
            fetch_spec = ""
            push_spec = ""
            try:
                specs = list(remote.fetch_refspecs or ())
                if specs:
                    fetch_spec = "\n".join(specs)
            except (AttributeError, pygit2.GitError):
                fetch_spec = ""
            try:
                push_specs = list(getattr(remote, "push_refspecs", None) or ())
                if push_specs:
                    push_spec = "\n".join(push_specs)
            except (AttributeError, pygit2.GitError):
                push_spec = ""
            result.append(
                RemoteInfo(
                    name=remote.name,
                    url=remote.url or "",
                    fetch_refspec=fetch_spec,
                    push_refspec=push_spec,
                ),
            )
    return result


def push(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str = "origin",
    refspec: str | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
    timeout: float = DEFAULT_PUSH_TIMEOUT_SECONDS,
) -> None:
    """Push ``refspec`` to ``remote_name`` (default: current branch or ``HEAD``)."""
    with unwrap(repo) as r:
        try:
            remote = r.remotes[remote_name]
        except KeyError as exc:
            raise InvalidRefError(f"Unknown remote: {remote_name!r}") from exc
        url = remote.push_url or remote.url or ""
        if _url_needs_cli_fallback(url):
            _push_via_cli(
                r, remote_name, refspec, ssh_key_path=ssh_key_path, timeout=timeout,
            )
            return
        spec = refspec
        if not spec:
            if not r.head_is_unborn and not r.head_is_detached:
                branch = r.head.shorthand
                spec = f"refs/heads/{branch}:refs/heads/{branch}"
            else:
                spec = "HEAD"
        try:
            remote.push([spec], callbacks=callbacks)
        except pygit2.GitError as exc:
            raise _wrap_remote_error(url, exc) from exc


def fetch(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str = "origin",
    refspec: Sequence[str] | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
) -> None:
    """Fetch ``refspec`` from ``remote_name`` (default: all configured refspecs)."""
    with unwrap(repo) as r:
        try:
            remote = r.remotes[remote_name]
        except KeyError as exc:
            raise InvalidRefError(f"Unknown remote: {remote_name!r}") from exc
        url = remote.url or ""
        if _url_needs_cli_fallback(url):
            _fetch_via_cli(r, remote_name, refspec, ssh_key_path=ssh_key_path)
            return
        try:
            remote.fetch(refspec, callbacks=callbacks)
        except pygit2.GitError as exc:
            raise _wrap_remote_error(url, exc) from exc


def _push_via_cli(
    repo: pygit2.Repository,
    remote_name: str,
    refspec: str | None,
    ssh_key_path: str | None = None,
    timeout: float = DEFAULT_PUSH_TIMEOUT_SECONDS,
) -> None:
    """Run ``git push <remote> [refspec]`` in ``repo``'s workdir."""
    spec = refspec or "HEAD"
    args: list[str] = ["push", remote_name, spec]
    completed = _run_git_in_workdir(
        repo, args, timeout=timeout, env=_ssh_environment(ssh_key_path),
    )
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        low = stderr.lower()
        url = remote_name
        if "permission denied" in low or "publickey" in low or "authentication" in low:
            raise AuthError(
                f"Authentication failed for {url}: {stderr}",
            ) from None
        if "rejected" in low or "non-fast-forward" in low:
            raise GitError(f"Push to {url} rejected: {stderr}") from None
        if (
            "could not resolve" in low
            or "connection refused" in low
            or "connection timed out" in low
            or "network" in low
            or "no route" in low
        ):
            raise NetworkError(
                f"Network error contacting {url}: {stderr}",
            ) from None
        raise GitError(f"git push {url} failed: {stderr}") from None


def pull(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str = "origin",
    refspec: str | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
) -> bool:
    """Fetch + merge ``remote_name``/``refspec`` into the current branch."""
    with unwrap(repo) as r:
        if r.head_is_unborn:
            return False
        branch_name = r.head.shorthand
        local_branch = r.branches.local.get(branch_name)
        upstream_ref = local_branch.upstream if local_branch is not None else None
        if upstream_ref is None:
            raise GitError(
                f"No upstream branch configured for {branch_name}. Set upstream with git branch "
                "--set-upstream-to or configure remote tracking.",
            )
    fetch(
        repo, remote_name, [refspec] if refspec else None,
        callbacks=callbacks, ssh_key_path=ssh_key_path,
    )
    with unwrap(repo) as r:
        upstream_ref = r.lookup_reference(upstream_ref.name)
    return merge_branch(repo, str(upstream_ref.target))


# ----- tags ----------------------------------------------------------------


def create_tag(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    target_sha: str,
    message: str | None = None,
    tagger: pygit2.Signature | None = None,
) -> str:
    """Create a lightweight or annotated tag and return its direct target OID."""
    ref_name = f"refs/tags/{name}"
    if name.startswith("-") or not pygit2.reference_is_valid_name(ref_name):
        raise InvalidRefError(f"Invalid tag name: {name!r}")
    with unwrap(repo) as r:
        try:
            target = r.get(pygit2.Oid(hex=target_sha))
        except (KeyError, ValueError, pygit2.GitError) as exc:
            raise InvalidRefError(f"Cannot resolve {target_sha[:7]!r}") from exc
        if not isinstance(target, pygit2.Commit):
            raise InvalidRefError(f"Not a commit: {target_sha[:7]!r}")
        try:
            if message is not None:
                tagger = tagger or _now_signature()
                return str(r.create_tag(name, target.id, pygit2.GIT_OBJECT_COMMIT, tagger, message))
            return str(r.create_reference(ref_name, target.id).target)
        except (ValueError, pygit2.GitError) as exc:
            kind = "annotated tag" if message is not None else "lightweight tag"
            raise GitError(f"Failed to create {kind} {name!r}: {exc}") from exc


def delete_tag(
    repo: RepositoryManager | pygit2.Repository,
    name: str,
    *,
    expected_target: str | None = None,
    missing_ok: bool = False,
) -> None:
    """Delete a tag, optionally guarding against external replacement."""
    with unwrap(repo) as r:
        ref_name = f"refs/tags/{name}"
        try:
            ref = r.lookup_reference(ref_name)
        except KeyError as exc:
            if missing_ok:
                return
            raise InvalidRefError(f"Unknown tag: {name!r}") from exc
        except (ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot resolve tag {name!r}: {exc}") from exc
        if expected_target is not None and str(ref.target) != expected_target:
            raise GitError(f"Cannot delete tag {name!r}: it changed after creation.")
        try:
            ref.delete()
        except (ValueError, pygit2.GitError) as exc:
            raise GitError(f"Failed to delete tag {name!r}: {exc}") from exc


# ----- worktree / file utilities -------------------------------------------


def discard_changes(
    repo: RepositoryManager | pygit2.Repository,
) -> None:
    """Discard all uncommitted changes (index + workdir) by hard-resetting to HEAD."""
    with unwrap(repo) as r:
        if r.is_bare:
            raise GitError("Cannot discard changes in a bare repository.")
        if r.head_is_unborn:
            raise GitError("Cannot discard changes: HEAD has no commits yet.")
    reset(repo, "HEAD", "hard")


def discard_file(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Restore the working copy from the index, preserving staged contents."""
    with unwrap(repo) as r:
        if r.workdir is None:
            raise GitError("Cannot discard a file in a bare repository.")
        try:
            index = r.index
            index.read(force=True)
            if path not in index:
                raise GitError(f"No staged version of {path!r} to restore.")
            r.checkout_index(
                index, paths=[path],
                strategy=pygit2.GIT_CHECKOUT_FORCE | pygit2.GIT_CHECKOUT_DISABLE_PATHSPEC_MATCH,
            )
        except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Failed to discard {path!r}: {exc}") from exc


def add_to_gitignore(
    repo: RepositoryManager | pygit2.Repository,
    pattern: str,
) -> None:
    """Append a pattern to the repository's ``.gitignore`` file."""
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot write .gitignore in a bare repository.")
    gitignore_path = Path(workdir) / ".gitignore"
    try:
        gitignore_path.parent.mkdir(parents=True, exist_ok=True)
        existing = ""
        if gitignore_path.exists():
            existing = gitignore_path.read_text(encoding="utf-8")
        if pattern in existing.splitlines():
            return
        with gitignore_path.open("a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(pattern + "\n")
    except OSError as exc:
        raise GitError(f"Failed to write .gitignore: {exc}") from exc


def delete_file_from_disk(
    repo: RepositoryManager | pygit2.Repository,
    path: str,
) -> None:
    """Delete a file or directory from disk without staging the deletion."""
    with unwrap(repo) as r:
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot delete a file in a bare repository.")
    full_path = Path(workdir) / path
    if not full_path.exists():
        raise GitError(f"File not found: {path!r}")
    try:
        if full_path.is_dir():
            shutil.rmtree(full_path)
        else:
            full_path.unlink()
    except OSError as exc:
        raise GitError(f"Failed to delete {path!r}: {exc}") from exc


def apply_file_from_stash(
    repo: RepositoryManager | pygit2.Repository,
    stash_sha: str,
    path: str,
) -> None:
    """Apply a single file from a stash commit to the working tree and index."""
    with unwrap(repo) as r:
        if r.is_bare:
            raise GitError("Cannot apply stash file in a bare repository.")
        workdir = r.workdir
        if workdir is None:
            raise GitError("Cannot apply stash file: no working directory.")
        try:
            oid = pygit2.Oid(hex=stash_sha)
            commit = r.get(oid)
            if commit is None:
                raise GitError(f"Unknown stash commit: {stash_sha[:8]!r}")
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise GitError(f"Unknown stash commit: {stash_sha[:8]!r}") from exc
        tree = commit.tree
        try:
            entry = tree[path]
        except KeyError as exc:
            raise GitError(f"Path {path!r} not found in stash {stash_sha[:8]!r}") from exc
        blob = r.get(entry.id)
        if blob is None:
            raise GitError(f"Cannot read blob for {path!r} in stash")
    full_path = Path(workdir) / path
    try:
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_bytes(blob.data)
    except OSError as exc:
        raise GitError(f"Failed to write {path!r}: {exc}") from exc
    with unwrap(repo) as r:
        try:
            r.index.read(force=True)
            r.index.add(path)
            r.index.write()
        except (pygit2.GitError, KeyError, OSError) as exc:
            raise GitError(f"Failed to stage {path!r} after apply: {exc}") from exc


__all__ = [
    "DEFAULT_PUSH_TIMEOUT_SECONDS",
    "abort_merge",
    "abort_rebase",
    "abort_revert",
    "add_remote",
    "add_to_gitignore",
    "apply_file_from_stash",
    "branch_of_commit",
    "checkout_branch",
    "checkout_commit",
    "checkout_fetched_branch",
    "cherry_pick",
    "commit_changes",
    "conflicting_paths",
    "create_branch",
    "create_tag",
    "delete_branch",
    "delete_file_from_disk",
    "delete_tag",
    "discard_changes",
    "discard_file",
    "drop_commit",
    "edit_commit_message",
    "ensure_safe_tree_update",
    "fetch",
    "find_stash_index_by_oid",
    "is_commit_pushed",
    "is_merge_in_progress",
    "is_rebase_in_progress",
    "list_remotes",
    "merge_branch",
    "merge_head_oid",
    "pull",
    "push",
    "rebase_branch",
    "remove_remote",
    "rename_branch",
    "reset",
    "restore_index_entry",
    "restore_stash",
    "restore_stash_apply_state",
    "revert",
    "revert_commit",
    "revert_head_oid",
    "snapshot_index_entry",
    "snapshot_stash_apply_state",
    "squash_commits",
    "stage_file",
    "stage_files",
    "stash_apply",
    "stash_drop",
    "stash_oid_at",
    "stash_pop",
    "stash_push",
    "stash_push_staged",
    "unstage_changes",
    "unstage_file",
    "unstage_files",
]
