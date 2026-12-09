"""Stash operations, state snapshots, and Windows file-lock diagnostics."""
from __future__ import annotations

import os
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import GitError, StashSaveError
from git_py_cli.core.operations import (
    _file_lock_details,
    apply_file_from_stash,
    commit_changes,
    find_stash_index_by_oid,
    restore_stash,
    restore_stash_apply_state,
    snapshot_stash_apply_state,
    stash_apply,
    stash_drop,
    stash_oid_at,
    stash_pop,
    stash_push,
    stash_push_staged,
)
from git_py_cli.core.repository import RepositoryManager

# ----- stash roundtrips -----------------------------------------------------


def test_stash_push_and_pop_roundtrip(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("uncommitted\n", encoding="utf-8")
    oid = stash_push(committed_repo, "wip")
    assert oid is not None
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("wip")
    assert committed_repo.get_status() == []
    stash_pop(committed_repo)
    assert any(c.path == "hello.txt" for c in committed_repo.get_status())
    assert committed_repo.stash_list == []


def test_stash_push_returns_none_when_clean(committed_repo: RepositoryManager) -> None:
    assert stash_push(committed_repo) is None


def test_stash_push_include_untracked(committed_repo: RepositoryManager) -> None:
    root = Path(committed_repo.path)
    (root / "brand_new.txt").write_text("fresh\n", encoding="utf-8")
    oid = stash_push(committed_repo, "with untracked", include_untracked=True)
    assert oid is not None
    assert not (root / "brand_new.txt").exists()
    stash_pop(committed_repo)
    assert (root / "brand_new.txt").read_text(encoding="utf-8") == "fresh\n"


def test_stash_apply_keeps_entry_in_list(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("apply test\n", encoding="utf-8")
    stash_push(committed_repo, "apply me")
    assert len(committed_repo.stash_list) == 1
    stash_apply(committed_repo, 0)
    assert len(committed_repo.stash_list) == 1
    assert (Path(committed_repo.path) / "hello.txt").read_text(encoding="utf-8") == "apply test\n"


def test_stash_drop_and_restore(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("restore me\n", encoding="utf-8")
    stash_push(committed_repo, "restore-target")
    oid = stash_oid_at(committed_repo, 0)
    assert oid is not None
    assert len(oid) == 40
    assert find_stash_index_by_oid(committed_repo, oid) == 0
    stash_drop(committed_repo, 0)
    assert committed_repo.stash_list == []
    assert find_stash_index_by_oid(committed_repo, oid) is None
    restore_stash(committed_repo, oid, "restore-target")
    assert len(committed_repo.stash_list) == 1
    assert committed_repo.stash_list[0].message.endswith("restore-target")


def test_stash_drop_invalid_index_and_oid_out_of_range(
    committed_repo: RepositoryManager,
) -> None:
    assert stash_oid_at(committed_repo, 0) is None
    assert stash_oid_at(committed_repo, 99) is None
    with pytest.raises(GitError, match="Stash drop"):
        stash_drop(committed_repo, 99)


def test_stash_push_staged_only_stashes_staged_and_refreshes_index(
    committed_repo: RepositoryManager,
) -> None:
    root = Path(committed_repo.path)
    repo = committed_repo.repo
    (root / "hello.txt").write_text("dirty worktree\n", encoding="utf-8")
    (root / "new_staged.txt").write_text("staged content\n", encoding="utf-8")
    repo.index.add("new_staged.txt")
    repo.index.write()

    oid = stash_push_staged(committed_repo, "staged only")
    assert oid is not None
    assert (root / "hello.txt").read_text(encoding="utf-8") == "dirty worktree\n"
    flags_after = repo.status().get("new_staged.txt", 0)
    assert not (flags_after & pygit2.GIT_STATUS_INDEX_NEW)


def test_stash_push_staged_returns_none_with_no_staged(
    committed_repo: RepositoryManager,
) -> None:
    assert stash_push_staged(committed_repo) is None
    (Path(committed_repo.path) / "hello.txt").write_text("just worktree\n", encoding="utf-8")
    assert stash_push_staged(committed_repo) is None
    assert committed_repo.stash_list == []


def test_stash_push_with_paths(committed_repo: RepositoryManager) -> None:
    (Path(committed_repo.path) / "hello.txt").write_text("path-only\n", encoding="utf-8")
    oid = stash_push(
        committed_repo, "paths test",
        include_untracked=False,
        paths=["hello.txt"],
    )
    assert oid is not None
    assert len(committed_repo.stash_list) == 1


def test_snapshot_and_restore_stash_apply_state(committed_repo: RepositoryManager) -> None:
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("stashed edit\n", encoding="utf-8")
    (root / "extra.txt").write_text("stashed untracked\n", encoding="utf-8")
    stash_push(committed_repo, "snapshot test", include_untracked=True)

    # Create an unrelated dirty file that must survive snapshot restore.
    (root / "unrelated.txt").write_text("keep me\n", encoding="utf-8")
    contents, missing, index_entries = snapshot_stash_apply_state(committed_repo, 0)
    stash_apply(committed_repo, 0)
    assert (root / "hello.txt").read_text(encoding="utf-8") == "stashed edit\n"
    assert (root / "extra.txt").read_text(encoding="utf-8") == "stashed untracked\n"

    restore_stash_apply_state(committed_repo, contents, missing, index_entries)
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert not (root / "extra.txt").exists()
    assert (root / "unrelated.txt").read_text(encoding="utf-8") == "keep me\n"


def test_apply_file_from_stash(committed_repo: RepositoryManager) -> None:
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("from stash\n", encoding="utf-8")
    oid = stash_push(committed_repo, "single file")
    assert oid is not None
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    apply_file_from_stash(committed_repo, oid, "hello.txt")
    assert (root / "hello.txt").read_text(encoding="utf-8") == "from stash\n"
    assert committed_repo.repo.status()["hello.txt"] & pygit2.GIT_STATUS_INDEX_MODIFIED


def test_stash_push_staged_refreshes_index_after_cli(tmp_git_repo: Path) -> None:
    manager = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "a.txt").write_text("a\n", encoding="utf-8")
        manager.repo.index.add("a.txt")
        manager.repo.index.write()
        commit_changes(manager, "initial")

        (tmp_git_repo / "b.txt").write_text("b\n", encoding="utf-8")
        manager.repo.index.add("b.txt")
        manager.repo.index.write()
        assert manager.repo.status().get("b.txt", 0) & pygit2.GIT_STATUS_INDEX_NEW

        stash_push_staged(manager)
        flags_after = manager.repo.status().get("b.txt", 0)
        assert not (flags_after & pygit2.GIT_STATUS_INDEX_NEW)
    finally:
        manager.close()


# ----- failure boundaries and Windows file-lock diagnostics ----------------


@pytest.mark.parametrize("reason", [
    "The process cannot access the file because it is being used by another process.",
    "The process cannot access the file because another process has locked a portion of the file.",
    "Процесс не может получить доступ к файлу, так как этот файл занят другим процессом.",
])
def test_lock_diagnostic_keeps_directory_and_apostrophe_in_path(reason: str) -> None:
    path = "C:/O'Brien/проект/scripts/"
    assert _file_lock_details(f"could not rmdir '{path}': {reason}") == (path, True, True)


@pytest.mark.parametrize("reason", ["Access is denied.", "Permission denied", "Disk full"])
def test_permission_and_io_errors_are_not_described_as_file_locks(reason: str) -> None:
    assert _file_lock_details(f"could not remove 'file.txt': {reason}") == (
        "file.txt", False, False,
    )


def test_existing_stash_is_not_reported_as_created_on_failure(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("older change\n", encoding="utf-8")
    older = stash_push(committed_repo, "older")
    (root / "hello.txt").write_text("new change\n", encoding="utf-8")

    def fail(*args, **kwargs):
        raise pygit2.GitError("could not open 'hello.txt': Access is denied.")

    monkeypatch.setattr(pygit2.Repository, "stash", fail)
    with pytest.raises(StashSaveError) as raised:
        stash_push(committed_repo)
    error = raised.value
    assert error.saved_oid is None
    assert not error.is_locked
    assert "сохранён" not in str(error)
    assert error.__cause__ is not None
    assert [entry.sha for entry in committed_repo.stash_list] == [older]
    assert (root / "hello.txt").read_text(encoding="utf-8") == "new change\n"


def test_saved_stash_is_reported_even_for_non_lock_cleanup_error(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("saved change\n", encoding="utf-8")
    original_stash = pygit2.Repository.stash

    def fail_after_save(repo, signature, message, **kwargs):
        original_stash(repo, signature, message, keep_all=True, **kwargs)
        raise pygit2.GitError("could not remove 'hello.txt': Permission denied")

    monkeypatch.setattr(pygit2.Repository, "stash", fail_after_save)
    with pytest.raises(StashSaveError) as raised:
        stash_push(committed_repo)
    error = raised.value
    assert error.saved_oid == committed_repo.stash_list[0].sha
    assert error.saved_oid[:12] in str(error)
    assert not error.is_locked
    assert "Permission denied" in str(error)
    assert "очистка рабочей папки не завершена" in str(error)


@pytest.mark.skipif(os.name != "nt", reason="Real Windows sharing violations")
@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_real_windows_lock_after_stash_save(
    committed_repo: RepositoryManager,
    directory: bool,
) -> None:
    import ctypes

    root = Path(committed_repo.path)
    tracked = root / "hello.txt"
    tracked.write_bytes(b"keep my changes\n")
    locked_path = root / "locked"
    if directory:
        locked_path.mkdir()
        (locked_path / "untracked.txt").write_bytes(b"new file\n")
    else:
        locked_path.write_bytes(b"new file\n")
    repo = committed_repo.repo
    old_head = repo.head.target
    old_index = (Path(repo.path) / "index").read_bytes()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(locked_path), 0x80000000, 3, None, 3, 0x02000000, None)
    assert handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
    try:
        with pytest.raises(StashSaveError) as raised:
            stash_push(committed_repo)
        error = raised.value
        assert error.is_locked
        assert Path(error.blocked_path) == locked_path
        assert ("Папка занята" if directory else "Файл занят") in str(error)
        assert error.saved_oid == committed_repo.stash_list[0].sha
        assert "could not" not in str(error)
        assert "could not" in error.details
        assert repo.head.target == old_head
        assert (Path(repo.path) / "index").read_bytes() == old_index
        assert tracked.read_text(encoding="utf-8") == "keep my changes\n"
        saved = repo[pygit2.Oid(hex=error.saved_oid)]
        assert repo[saved.tree["hello.txt"].id].data == b"keep my changes\n"
        new_path = "locked/untracked.txt" if directory else "locked"
        assert repo[saved.parents[2].tree[new_path].id].data == b"new file\n"
    finally:
        kernel.CloseHandle(handle)
