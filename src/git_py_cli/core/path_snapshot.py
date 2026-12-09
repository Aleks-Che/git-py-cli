"""Guarded snapshots of the worktree and index paths touched by a command."""
from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pygit2

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.repository import RepositoryManager


@dataclass(frozen=True)
class FileSnapshot:
    data: bytes | str
    mode: int


@dataclass(frozen=True)
class PathSnapshot:
    file: FileSnapshot | None
    index: tuple[str, int] | None


def _worktree_path(root: Path, name: str) -> Path:
    relative = Path(name)
    if relative.anchor or ".." in relative.parts or not relative.parts:
        raise GitError(f"Invalid worktree path: {name!r}")
    parent = root
    for part in relative.parts[:-1]:
        parent = parent / part
        try:
            info = parent.lstat()
        except FileNotFoundError:
            break
        is_reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if not stat.S_ISDIR(info.st_mode) or is_reparse:
            raise GitError(f"Cannot restore {name!r}: {parent.name!r} is not a plain directory.")
    return root / relative


def _read_file(path: Path, limit: int | None) -> FileSnapshot | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return FileSnapshot(os.readlink(path), info.st_mode)
    if not stat.S_ISREG(info.st_mode):
        raise GitError(f"Cannot back up non-regular file {path.name!r}.")
    if limit is not None and info.st_size > limit:
        raise GitError(f"File {path.name!r} exceeds the undo backup limit ({limit} bytes).")
    with path.open("rb") as source:
        data = source.read() if limit is None else source.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise GitError(f"File {path.name!r} grew beyond the undo backup limit ({limit} bytes).")
    return FileSnapshot(data, info.st_mode)


def snapshot_paths(
    manager: RepositoryManager, names: Iterable[str], *, limit: int | None = None,
) -> dict[str, PathSnapshot]:
    r = manager.repo
    if r.workdir is None:
        raise GitError("A working directory is required.")
    try:
        root = Path(r.workdir)
        index = r.index
        index.read(force=True)
        if index.conflicts is not None:
            raise GitError("Resolve index conflicts before changing these paths.")
        result = {}
        for name in names:
            entry = index[name] if name in index else None
            result[name] = PathSnapshot(
                _read_file(_worktree_path(root, name), limit),
                (str(entry.id), int(entry.mode)) if entry is not None else None,
            )
        return result
    except (OSError, KeyError, ValueError, pygit2.GitError) as exc:
        raise GitError(f"Cannot read worktree or index: {exc}") from exc


def _write_file(path: Path, snapshot: FileSnapshot | None) -> None:
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Prepare the replacement on the same filesystem so a failed write preserves the original.
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        replacement = Path(temp) / "file"
        if isinstance(snapshot.data, str):
            replacement.symlink_to(snapshot.data)
        else:
            replacement.write_bytes(snapshot.data)
            replacement.chmod(stat.S_IMODE(snapshot.mode))
        os.replace(replacement, path)


def restore_paths(
    manager: RepositoryManager,
    before: dict[str, PathSnapshot],
    expected: dict[str, PathSnapshot],
) -> None:
    """Preflight every affected path before writing. Leave unrelated staging alone."""
    current = snapshot_paths(manager, expected)
    for name, state in current.items():
        if state != expected[name]:
            raise GitError(f"Cannot restore {name!r}: the file or its staged version changed.")
    r = manager.repo
    root = Path(r.workdir)
    updated = []
    try:
        index = r.index
        additions = {
            name for name, state in before.items() if state.index and not current[name].index
        }
        if additions:
            indexed = {entry.path for entry in index}
            for name in additions:
                if any(name.startswith(p + "/") or p.startswith(name + "/") for p in indexed):
                    raise GitError(f"Cannot restore {name!r}: another index entry overlaps it.")
        changed_index = False
        for name, state in before.items():
            if state.index != current[name].index:
                if state.index is None:
                    index.remove(name)
                else:
                    oid, mode = state.index
                    index.add(pygit2.IndexEntry(name, pygit2.Oid(hex=oid), mode))
                changed_index = True
            if state.file != current[name].file:
                _write_file(_worktree_path(root, name), state.file)
                updated.append(name)
        if changed_index:
            index.write()
    except (OSError, KeyError, ValueError, pygit2.GitError) as exc:
        try:
            index.read(force=True)
            for name in reversed(updated):
                _write_file(_worktree_path(root, name), current[name].file)
        except (OSError, pygit2.GitError) as rollback:
            raise GitError(f"Restore failed ({exc}). Rollback failed: {rollback}") from rollback
        raise GitError(f"Cannot restore worktree or index: {exc}") from exc
