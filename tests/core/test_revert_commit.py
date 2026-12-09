"""Revert commits on real repositories, including conflicts, mainline, and worktrees."""
from __future__ import annotations

from pathlib import Path

import pygit2
import pytest

from git_py_cli.core import operations
from git_py_cli.core.exceptions import DirtyWorkTreeError, GitError, MergeConflictError
from git_py_cli.core.operations import (
    abort_revert,
    checkout_branch,
    commit_changes,
    create_branch,
    ensure_safe_tree_update,
    merge_branch,
    reset,
    revert_commit,
    revert_head_oid,
)
from git_py_cli.core.repository import RepositoryManager


def test_revert_older_commit_preserves_later_changes_and_branch(
    committed_repo: RepositoryManager,
) -> None:
    mgr = committed_repo
    target = mgr.head_commit.sha
    create_branch(mgr, "mine")
    checkout_branch(mgr, "mine")
    (Path(mgr.path) / "later.txt").write_text("keep me\n", encoding="utf-8")
    mgr.repo.index.add("later.txt")
    mgr.repo.index.write()
    tip = commit_changes(mgr, "later", stage_all=False).sha
    author = pygit2.Signature("Reverter", "reverter@example.com")

    result = revert_commit(mgr, target, author=author)

    assert result.parents == [tip]
    assert result.message == f'Revert "greet the world"\n\nThis reverts commit {target}.\n'
    assert result.author_name == result.committer_name == "Reverter"
    assert (Path(mgr.path) / "hello.txt").read_text(encoding="utf-8") == "hello\n"
    assert (Path(mgr.path) / "later.txt").read_text(encoding="utf-8") == "keep me\n"
    assert mgr.repo.head.shorthand == "mine"
    assert str(mgr.repo.branches["main"].target) == target
    assert not mgr.repo.status()
    assert mgr.repo.state() == operations._REPO_STATE_NONE


def test_revert_root_commit(tmp_git_repo: Path, make_commit) -> None:
    root = make_commit("root", {"root.txt": "one\n"})
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        result = revert_commit(mgr, str(root))
        assert result.parents == [str(root)]
        assert not (tmp_git_repo / "root.txt").exists()
        assert not mgr.repo.status()
    finally:
        mgr.close()


@pytest.mark.parametrize("staged", [False, True])
def test_revert_rejects_local_changes_without_touching_them(
    committed_repo: RepositoryManager,
    staged: bool,
) -> None:
    mgr = committed_repo
    target = mgr.head_commit.sha
    path = Path(mgr.path) / "hello.txt"
    path.write_text("local work\n", encoding="utf-8")
    if staged:
        mgr.repo.index.add("hello.txt")
        mgr.repo.index.write()
    index = mgr.repo.index.write_tree()
    with pytest.raises(DirtyWorkTreeError):
        revert_commit(mgr, target)
    assert mgr.head_commit.sha == target
    assert path.read_text(encoding="utf-8") == "local work\n"
    assert mgr.repo.index.write_tree() == index
    assert not revert_head_oid(mgr)


def test_revert_preserves_unrelated_untracked_file(committed_repo: RepositoryManager) -> None:
    path = Path(committed_repo.path) / "untracked.txt"
    path.write_text("local\n", encoding="utf-8")
    revert_commit(committed_repo, committed_repo.head_commit.sha)
    assert path.read_text(encoding="utf-8") == "local\n"
    assert "untracked.txt" not in committed_repo.repo.head.peel().tree


def test_revert_preserves_unrelated_ignored_file(committed_repo: RepositoryManager) -> None:
    mgr = committed_repo
    (Path(mgr.repo.path) / "info" / "exclude").write_text("local.txt\n", encoding="utf-8")
    path = Path(mgr.path) / "local.txt"
    path.write_text("local\n", encoding="utf-8")
    revert_commit(mgr, mgr.head_commit.sha)
    assert path.read_text(encoding="utf-8") == "local\n"
    assert not mgr.repo.status()


@pytest.mark.parametrize("case", ["detached", "invalid", "pending", "empty"])
def test_revert_rejects_invalid_context(committed_repo: RepositoryManager, case: str) -> None:
    mgr = committed_repo
    target = mgr.head_commit.sha
    if case == "detached":
        mgr.repo.set_head(mgr.repo.head.target)
    elif case == "invalid":
        target = "missing-revision"
    elif case == "pending":
        (Path(mgr.repo.path) / "MERGE_HEAD").write_text(target + "\n", encoding="utf-8")
    elif case == "empty":
        revert_commit(mgr, target)
    before = mgr.head_commit.sha
    with pytest.raises(GitError):
        revert_commit(mgr, target)
    assert mgr.head_commit.sha == before
    assert not mgr.repo.status()
    assert not revert_head_oid(mgr)


def _conflicting_revert(mgr: RepositoryManager) -> tuple[str, str]:
    target = mgr.head_commit.sha
    (Path(mgr.path) / "hello.txt").write_text("later greeting\n", encoding="utf-8")
    tip = commit_changes(mgr, "later greeting").sha
    with pytest.raises(MergeConflictError) as error:
        revert_commit(mgr, target)
    assert error.value.conflicting_paths == ["hello.txt"]
    assert revert_head_oid(mgr) == target
    assert mgr.head_commit.sha == tip
    return target, tip


def test_revert_conflict_abort(committed_repo: RepositoryManager) -> None:
    mgr = committed_repo
    _, tip = _conflicting_revert(mgr)
    abort_revert(mgr)
    assert mgr.head_commit.sha == tip
    assert (Path(mgr.path) / "hello.txt").read_text(encoding="utf-8") == "later greeting\n"
    assert not mgr.repo.status()
    assert not revert_head_oid(mgr)


@pytest.mark.parametrize("mainline", [1, 2])
def test_revert_merge_keeps_selected_parent(
    committed_repo: RepositoryManager,
    mainline: int,
) -> None:
    mgr = committed_repo
    create_branch(mgr, "feature")
    checkout_branch(mgr, "feature")
    (Path(mgr.path) / "hello.txt").write_text("feature\n", encoding="utf-8")
    commit_changes(mgr, "feature")
    checkout_branch(mgr, "main")
    (Path(mgr.path) / "main.txt").write_text("main only\n", encoding="utf-8")
    mgr.repo.index.add("main.txt")
    mgr.repo.index.write()
    commit_changes(mgr, "main", stage_all=False)
    merge_branch(mgr, "feature", no_ff=True)
    merge = mgr.repo.head.peel()
    with pytest.raises(GitError, match="mainline"):
        revert_commit(mgr, str(merge.id))
    revert_commit(mgr, str(merge.id), mainline=mainline)
    assert mgr.repo.head.peel().tree_id == merge.parents[mainline - 1].tree_id
    assert not mgr.repo.status()
    assert not revert_head_oid(mgr)


def test_revert_in_linked_worktree_does_not_move_main_checkout(
    linked_worktree: RepositoryManager,
    committed_repo: RepositoryManager,
) -> None:
    original = committed_repo.head_commit.sha
    revert_commit(linked_worktree, original)
    assert committed_repo.head_commit.sha == original
    assert (Path(committed_repo.path) / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert (Path(linked_worktree.path) / "hello.txt").read_text(encoding="utf-8") == "hello\n"


def _merge_commit(mgr: RepositoryManager) -> str:
    create_branch(mgr, "feature")
    checkout_branch(mgr, "feature")
    (Path(mgr.path) / "hello.txt").write_text("feature\n", encoding="utf-8")
    commit_changes(mgr, "feature")
    checkout_branch(mgr, "main")
    merge_branch(mgr, "feature", no_ff=True)
    return mgr.head_commit.sha


def test_merge_revert_conflict_can_be_aborted(committed_repo: RepositoryManager) -> None:
    mgr = committed_repo
    target = _merge_commit(mgr)
    (Path(mgr.path) / "hello.txt").write_text("later\n", encoding="utf-8")
    tip = commit_changes(mgr, "later").sha
    with pytest.raises(MergeConflictError):
        revert_commit(mgr, target, mainline=1)
    assert revert_head_oid(mgr) == target
    abort_revert(mgr)
    assert mgr.head_commit.sha == tip
    assert (Path(mgr.path) / "hello.txt").read_text(encoding="utf-8") == "later\n"
    assert not mgr.repo.status()
    assert not revert_head_oid(mgr)


@pytest.mark.parametrize("merge", [False, True])
def test_failed_revert_commit_leaves_revert_head_for_abort(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
    merge: bool,
) -> None:
    mgr = committed_repo
    target = _merge_commit(mgr) if merge else mgr.head_commit.sha
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise GitError("Cannot write commit")

        patch.setattr(operations, "commit_changes", fail)
        with pytest.raises(GitError, match="Cannot write commit"):
            revert_commit(mgr, target, mainline=1 if merge else 0)
    assert revert_head_oid(mgr) == target
    abort_revert(mgr)
    assert not revert_head_oid(mgr)
    assert not mgr.repo.status()


@pytest.mark.parametrize("ignored", [False, True])
def test_revert_does_not_overwrite_untracked_collision(
    committed_repo: RepositoryManager,
    ignored: bool,
) -> None:
    mgr = committed_repo
    path = Path(mgr.path) / "hello.txt"
    path.unlink()
    target = commit_changes(mgr, "delete hello").sha
    if ignored:
        (Path(mgr.repo.path) / "info" / "exclude").write_text("hello.txt\n", encoding="utf-8")
    path.write_text("untracked work\n", encoding="utf-8")
    with pytest.raises(GitError):
        revert_commit(mgr, target)
    assert mgr.head_commit.sha == target
    assert path.read_text(encoding="utf-8") == "untracked work\n"


@pytest.mark.parametrize("collision", [None, "file", "directory", "ancestor_file"])
def test_revert_checks_files_inside_collapsed_ignored_directory(
    committed_repo: RepositoryManager,
    collision: str | None,
) -> None:
    """A cached sibling is safe; the exact restored path or a file above it is not."""
    mgr = committed_repo
    root = Path(mgr.path)
    relative = "scripts/__pycache__/nested/restore.pyc"
    restored = root / relative
    restored.parent.mkdir(parents=True)
    restored.write_bytes(b"tracked cache")
    mgr.repo.index.add(relative)
    mgr.repo.index.write()
    commit_changes(mgr, "track cache", stage_all=False)
    restored.unlink()
    restored.parent.rmdir()
    (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    mgr.repo.index.add(".gitignore")
    mgr.repo.index.write()
    target = commit_changes(mgr, "ignore and remove tracked cache").sha
    sibling = root / "scripts/__pycache__/different.pyc"
    sibling.write_bytes(b"local cache")
    if collision == "file":
        restored.parent.mkdir()
        restored.write_bytes(b"local version")
    elif collision == "directory":
        restored.mkdir(parents=True)
        (restored / "keep.txt").write_bytes(b"local version")
    elif collision == "ancestor_file":
        restored.parent.write_bytes(b"local version")
    assert "scripts/__pycache__/" in mgr.repo.status(ignored=True, untracked_files="all")

    if collision:
        with pytest.raises(DirtyWorkTreeError) as error:
            revert_commit(mgr, target)
        assert "nested" in str(error.value)
        assert mgr.head_commit.sha == target
        local = (
            restored / "keep.txt" if collision == "directory" else
            restored.parent if collision == "ancestor_file" else restored
        )
        assert local.read_bytes() == b"local version"
    else:
        revert_commit(mgr, target)
        assert restored.read_bytes() == b"tracked cache"
        result = mgr.head_commit.sha
        (Path(mgr.repo.path) / "info" / "exclude").write_text("__pycache__/\n", encoding="utf-8")
        ensure_safe_tree_update(mgr, target, "undo revert")
        reset(mgr, target, mode="hard")
        ensure_safe_tree_update(mgr, result, "redo revert")
        reset(mgr, result, mode="hard")
        assert restored.read_bytes() == b"tracked cache"
    assert sibling.read_bytes() == b"local cache"
