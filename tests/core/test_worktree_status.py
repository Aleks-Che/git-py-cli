"""Status reader and worktree snapshot tests (primary + linked checkouts)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import GitError, GitNotInstalledError
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.core.status import _parse_status
from git_py_cli.core.worktree_status import (
    find_branch_worktree,
    read_branch_worktrees,
    read_other_worktree_changes,
    read_worktree_status,
)

# ----- status.py parsing & non-blocking reader ------------------------------


@pytest.mark.parametrize("xy, expected", [
    ("??", pygit2.GIT_STATUS_WT_NEW),
    (" M", pygit2.GIT_STATUS_WT_MODIFIED),
    (" D", pygit2.GIT_STATUS_WT_DELETED),
    (" T", pygit2.GIT_STATUS_WT_TYPECHANGE),
    ("A ", pygit2.GIT_STATUS_INDEX_NEW),
    ("D ", pygit2.GIT_STATUS_INDEX_DELETED),
    ("T ", pygit2.GIT_STATUS_INDEX_TYPECHANGE),
    ("MM", pygit2.GIT_STATUS_INDEX_MODIFIED | pygit2.GIT_STATUS_WT_MODIFIED),
    *[(xy, pygit2.GIT_STATUS_CONFLICTED) for xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU")],
])
def test_status_codes_preserve_staging_and_conflicts(xy: str, expected: int) -> None:
    assert _parse_status(f"{xy} file\0".encode()) == {"file": expected}


def test_paths_are_not_split_on_whitespace_quotes_or_arrows() -> None:
    names = [" space.txt", "строка\nс табом\t.txt", 'quote".txt', "a -> b.txt"]
    data = b"".join(f"?? {name}\0".encode() for name in names)
    assert _parse_status(data) == dict.fromkeys(names, pygit2.GIT_STATUS_WT_NEW)


@pytest.mark.parametrize("data", [b"?? missing terminator", b"??\0", b"ZZ bad\0", b"??!bad\0"])
def test_invalid_output_is_not_presented_as_a_clean_checkout(data: bytes) -> None:
    with pytest.raises(GitError):
        _parse_status(data)


@pytest.mark.parametrize("state", ["clean", "partial", "rename", "conflict", "untracked"])
def test_reader_matches_pygit2_and_never_rewrites_index(
    committed_repo: RepositoryManager,
    state: str,
) -> None:
    repo = committed_repo.repo
    root = Path(repo.workdir)
    index = repo.index
    if state == "partial":
        (root / "hello.txt").write_bytes(b"staged\n")
        index.add("hello.txt")
        index.write()
        (root / "hello.txt").write_bytes(b"unstaged\n")
    elif state == "rename":
        (root / "hello.txt").rename(root / "renamed файл.txt")
        index.remove("hello.txt")
        index.add("renamed файл.txt")
        index.write()
        repo.config["status.renames"] = "copies"
    elif state == "conflict":
        entry = index["hello.txt"]
        index.add_conflict(entry, entry, entry)
        index.write()
    elif state == "untracked":
        (root / "nested").mkdir()
        (root / "nested" / "файл с пробелами.txt").write_bytes(b"new\n")
        (root / ".git" / "info" / "exclude").write_text("ignored.txt\n", encoding="utf-8")
        (root / "ignored.txt").write_bytes(b"ignored\n")
        repo.config["status.showUntrackedFiles"] = "no"
    before = (Path(repo.path) / "index").read_bytes()
    assert committed_repo.get_raw_status() == dict(repo.status())
    assert (Path(repo.path) / "index").read_bytes() == before


def test_reader_uses_linked_index_despite_inherited_git_environment(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (Path(linked_worktree.path) / "linked-only.txt").write_bytes(b"new\n")
    monkeypatch.setenv("GIT_DIR", committed_repo.repo.path)
    monkeypatch.setenv("GIT_WORK_TREE", committed_repo.path)
    monkeypatch.setenv("GIT_INDEX_FILE", str(Path(committed_repo.repo.path) / "index"))
    assert linked_worktree.get_raw_status() == {"linked-only.txt": pygit2.GIT_STATUS_WT_NEW}
    assert committed_repo.get_raw_status() == {}


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction regression")
def test_ignored_junction_does_not_create_false_wip(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    import _winapi

    target = tmp_path / "dependencies"
    target.mkdir()
    (target / "keep.txt").write_bytes(b"dependency\n")
    link = Path(committed_repo.path) / "node_modules"
    exclude = Path(committed_repo.repo.path) / "info" / "exclude"
    exclude.write_text("node_modules/\n", encoding="utf-8")
    _winapi.CreateJunction(str(target), str(link))
    try:
        assert committed_repo.get_raw_status() == {}
        assert (target / "keep.txt").read_bytes() == b"dependency\n"
    finally:
        link.rmdir()


def test_reader_disables_index_writes_and_console_windows(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = subprocess.run
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return original(args, **kwargs)

    monkeypatch.setattr("git_py_cli.core.status.subprocess.run", run)
    assert committed_repo.get_raw_status() == {}
    args, kwargs = calls[0]
    assert "--no-optional-locks" in args
    assert "--no-renames" in args
    assert "--untracked-files=all" in args
    assert kwargs["timeout"] > 0
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW


@pytest.mark.parametrize("failure, expected", [
    (FileNotFoundError("git missing"), GitNotInstalledError),
    (OSError("access denied"), GitError),
    (subprocess.TimeoutExpired("git", 30), GitError),
    (subprocess.CompletedProcess([], 128, b"", b"bad index"), GitError),
])
def test_failures_surface_without_falling_back_to_blocking_status(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
    failure,
    expected: type[Exception],
) -> None:
    def run(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr("git_py_cli.core.status.subprocess.run", run)
    with pytest.raises(expected):
        committed_repo.get_raw_status()


# ----- worktree_status.py snapshots ----------------------------------------


def test_worktree_snapshot_default_args_and_preserves_staged_content(
    committed_repo: RepositoryManager,
) -> None:
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"staged\n")
    index = committed_repo.repo.index
    index.add("hello.txt")
    index.write()
    before = (Path(committed_repo.repo.path) / "index").read_bytes()

    default_snap = read_worktree_status(committed_repo)
    assert default_snap.selected_version is None
    assert default_snap.raw_status["hello.txt"] == pygit2.GIT_STATUS_INDEX_MODIFIED

    first = read_worktree_status(committed_repo, "hello.txt", False)
    staged = read_worktree_status(committed_repo, "hello.txt", True)
    (root / "hello.txt").write_bytes(b"new save\n")
    second = read_worktree_status(committed_repo, "hello.txt", False)
    assert second.raw_status["hello.txt"] == (
        pygit2.GIT_STATUS_INDEX_MODIFIED | pygit2.GIT_STATUS_WT_MODIFIED
    )
    assert first.selected_version != second.selected_version
    assert staged.selected_version == read_worktree_status(
        committed_repo, "hello.txt", True,
    ).selected_version
    assert (Path(committed_repo.repo.path) / "index").read_bytes() == before
    (root / "hello.txt").unlink()
    deleted = read_worktree_status(committed_repo, "hello.txt", False)
    assert deleted.raw_status["hello.txt"] & pygit2.GIT_STATUS_WT_DELETED


def test_missing_index_reports_error_instead_of_an_empty_status(
    committed_repo: RepositoryManager,
) -> None:
    (Path(committed_repo.repo.path) / "index").unlink()
    with pytest.raises(GitError, match="index does not exist"):
        read_worktree_status(committed_repo)


# ----- sibling / linked worktrees ------------------------------------------


def _state(manager: RepositoryManager) -> tuple[bytes, bytes, bytes]:
    git_dir = Path(manager.repo.path)
    return (
        (git_dir / "HEAD").read_bytes(),
        (git_dir / "index").read_bytes(),
        (Path(manager.path) / "hello.txt").read_bytes(),
    )


def test_counts_staged_unstaged_untracked_and_preserves_both_checkouts(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    root = Path(linked_worktree.path)
    (root / "hello.txt").write_bytes(b"staged\n")
    linked_worktree.repo.index.add("hello.txt")
    linked_worktree.repo.index.write()
    (root / "hello.txt").write_bytes(b"unstaged after staging\n")
    (root / "new.txt").write_bytes(b"untracked\n")
    before = (_state(committed_repo), _state(linked_worktree))
    changes = read_other_worktree_changes(committed_repo)
    assert len(changes) == 1
    entry = changes[0]
    assert entry.path == root.as_posix()
    assert entry.branch == "agents-ide/run/test-worktree"
    assert entry.head_sha == str(linked_worktree.repo.head.target)
    assert entry.count == 2
    assert entry.node_id == f"WIP:{os.path.normcase(entry.path)}"
    assert (_state(committed_repo), _state(linked_worktree)) == before
    assert read_other_worktree_changes(linked_worktree) == []


def test_linked_checkout_includes_dirty_primary_and_excludes_itself(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    for manager in (committed_repo, linked_worktree):
        (Path(manager.path) / "hello.txt").unlink()
    changes = read_other_worktree_changes(linked_worktree)
    assert [(entry.path, entry.branch, entry.count) for entry in changes] == [
        (Path(committed_repo.path).as_posix(), "main", 1),
    ]


def test_clean_and_ignored_worktrees_do_not_create_markers(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    assert read_other_worktree_changes(committed_repo) == []
    info = Path(committed_repo.repo.path) / "info"
    info.mkdir(exist_ok=True)
    (info / "exclude").write_text("ignored.txt\n", encoding="utf-8")
    (Path(linked_worktree.path) / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    assert read_other_worktree_changes(committed_repo) == []


def test_missing_worktree_is_skipped_without_pruning_registration(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    path = Path(linked_worktree.path)
    linked_worktree.close()
    path.rename(path.with_name("temporarily moved"))
    assert read_other_worktree_changes(committed_repo) == []
    assert find_branch_worktree(committed_repo, "agents-ide/run/test-worktree") is None
    assert "linked" in committed_repo.repo.list_worktrees()


def test_unreadable_index_is_reported_without_breaking_active_graph(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    index_path = Path(linked_worktree.repo.path) / "index"
    linked_worktree.close()
    index_path.unlink()
    errors: list[str] = []
    assert read_other_worktree_changes(committed_repo, errors.append) == []
    assert len(errors) == 1 and "index does not exist" in errors[0]


def test_detached_and_unborn_worktree_heads(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    (Path(linked_worktree.path) / "new.txt").write_text("new\n", encoding="utf-8")
    linked_worktree.repo.set_head(linked_worktree.repo.head.target)
    changes = read_other_worktree_changes(committed_repo)
    assert changes[0].branch is None
    assert changes[0].head_sha == str(linked_worktree.repo.head.target)
    linked_worktree.repo.set_head("refs/heads/unborn-worktree")
    changes = read_other_worktree_changes(committed_repo)
    assert changes[0].branch == "unborn-worktree"
    assert changes[0].head_sha is None
    assert changes[0].count >= 1
    assert linked_worktree.repo.status()["new.txt"] & pygit2.GIT_STATUS_WT_NEW


def test_find_branch_worktree_reads_head_without_scanning_index(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_status(*args):
        raise AssertionError("Locating a branch must not scan worktree status")

    monkeypatch.setattr(type(committed_repo), "get_raw_status", no_status)
    (Path(linked_worktree.repo.path) / "index").unlink()
    assert read_branch_worktrees(committed_repo) == {
        "agents-ide/run/test-worktree": Path(linked_worktree.path).as_posix(),
    }
    assert find_branch_worktree(committed_repo, "agents-ide/run/test-worktree") == (
        Path(linked_worktree.path).as_posix()
    )
    assert find_branch_worktree(linked_worktree, "main") == Path(committed_repo.path).as_posix()
    assert find_branch_worktree(committed_repo, "main") is None


def test_find_branch_worktree_rereads_head_and_does_not_match_commit_oid(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    branch = linked_worktree.repo.head.shorthand
    linked_worktree.repo.set_head(linked_worktree.repo.head.target)
    assert find_branch_worktree(committed_repo, branch) is None
    linked_worktree.repo.create_branch("other/local", linked_worktree.repo.head.peel())
    linked_worktree.repo.set_head("refs/heads/other/local")
    assert find_branch_worktree(committed_repo, branch) is None
    assert find_branch_worktree(committed_repo, "other/local") == (
        Path(linked_worktree.path).as_posix()
    )
