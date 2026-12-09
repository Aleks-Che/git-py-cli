"""Fast-forward and no-ff merges must update files safely before advancing HEAD."""
from __future__ import annotations

from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.operations import (
    checkout_branch,
    checkout_commit,
    commit_changes,
    create_branch,
    is_merge_in_progress,
    merge_branch,
)
from git_py_cli.core.repository import RepositoryManager


@pytest.fixture
def fast_forward_repo(committed_repo: RepositoryManager) -> RepositoryManager:
    repo = committed_repo
    root = Path(repo.path)
    (root / "removed.txt").write_text("remove me\n", encoding="utf-8")
    (root / "notes.txt").write_text("unchanged notes\n", encoding="utf-8")
    repo.repo.index.add("removed.txt")
    repo.repo.index.add("notes.txt")
    repo.repo.index.write()
    commit_changes(repo, "prepare base")
    create_branch(repo, "feature")
    checkout_branch(repo, "feature")
    (root / "hello.txt").write_text("feature version\n", encoding="utf-8")
    (root / "removed.txt").unlink()
    (root / "added.txt").write_text("new file\n", encoding="utf-8")
    repo.repo.index.add("added.txt")
    repo.repo.index.write()
    commit_changes(repo, "modify, delete and add files")
    checkout_branch(repo, "main")
    assert repo.repo.status() == {}
    return repo


@pytest.mark.parametrize("other_branch", [False, True])
@pytest.mark.parametrize("no_ff", [False, True])
def test_fast_forward_updates_index_and_worktree(
    fast_forward_repo: RepositoryManager,
    other_branch: bool,
    no_ff: bool,
) -> None:
    repo = fast_forward_repo
    root = Path(repo.path)
    before = repo.repo.head.target
    source = repo.repo.revparse_single("feature")
    if other_branch:
        create_branch(repo, "elsewhere")
        checkout_branch(repo, "elsewhere")

    assert merge_branch(repo, "feature", target="main", no_ff=no_ff) is no_ff

    fresh = pygit2.Repository(repo.path)
    try:
        assert fresh.head.shorthand == "main"
        assert fresh.head.peel().tree.id == source.tree.id
        if no_ff:
            assert fresh.head.peel().parent_ids == [before, source.id]
        else:
            assert fresh.head.target == source.id
        assert fresh.index.write_tree() == source.tree.id
        assert fresh.status() == {}
    finally:
        fresh.free()
    assert (root / "hello.txt").read_text(encoding="utf-8") == "feature version\n"
    assert (root / "added.txt").read_text(encoding="utf-8") == "new file\n"
    assert not (root / "removed.txt").exists()
    assert not is_merge_in_progress(repo)


@pytest.mark.parametrize("local_change", ["staged", "unstaged", "untracked"])
def test_no_ff_refuses_overlapping_edits_before_creating_commit(
    fast_forward_repo: RepositoryManager,
    local_change: str,
) -> None:
    repo = fast_forward_repo
    root = Path(repo.path)
    path = "added.txt" if local_change == "untracked" else "hello.txt"
    (root / path).write_text("local work\n", encoding="utf-8")
    if local_change == "staged":
        repo.repo.index.add(path)
        repo.repo.index.write()
    before = repo.repo.head.target
    index_before = repo.repo.index.write_tree()
    status_before = repo.repo.status()

    with pytest.raises(GitError):
        merge_branch(repo, "feature", no_ff=True)

    fresh = pygit2.Repository(repo.path)
    try:
        assert fresh.head.target == before
        assert fresh.index.write_tree() == index_before
        assert fresh.status() == status_before
    finally:
        fresh.free()
    assert (root / path).read_text(encoding="utf-8") == "local work\n"
    assert (root / "removed.txt").read_text(encoding="utf-8") == "remove me\n"
    assert not is_merge_in_progress(repo)


@pytest.mark.parametrize("staged", [False, True])
def test_no_ff_preserves_unrelated_local_edits(
    fast_forward_repo: RepositoryManager,
    staged: bool,
) -> None:
    repo = fast_forward_repo
    root = Path(repo.path)
    (root / "notes.txt").write_text("local notes\n", encoding="utf-8")
    if staged:
        repo.repo.index.add("notes.txt")
        repo.repo.index.write()
    source = repo.repo.revparse_single("feature")

    assert merge_branch(repo, "feature", no_ff=True) is True

    fresh = pygit2.Repository(repo.path)
    try:
        assert fresh.head.peel().tree.id == source.tree.id
        expected_status = (
            pygit2.GIT_STATUS_INDEX_MODIFIED if staged else pygit2.GIT_STATUS_WT_MODIFIED
        )
        assert fresh.status() == {"notes.txt": expected_status}
    finally:
        fresh.free()
    assert (root / "notes.txt").read_text(encoding="utf-8") == "local notes\n"
    assert (root / "hello.txt").read_text(encoding="utf-8") == "feature version\n"


def test_ff_merge_rolls_back_target_on_checkout_failure(
    committed_repo: RepositoryManager,
) -> None:
    create_branch(committed_repo, "topic")
    checkout_branch(committed_repo, "topic")
    (Path(committed_repo.path) / "hello.txt").write_text("topic\n", encoding="utf-8")
    topic_tip = commit_changes(committed_repo, "topic change").sha
    checkout_branch(committed_repo, "main")
    main_before = committed_repo.head_commit.sha
    (Path(committed_repo.path) / "hello.txt").write_text("local edit\n", encoding="utf-8")

    with pytest.raises(GitError, match="Fast-forward merge failed"):
        merge_branch(committed_repo, "topic")

    assert str(committed_repo.repo.lookup_reference("refs/heads/main").target) == main_before
    assert str(committed_repo.repo.head.target) == main_before
    assert str(committed_repo.repo.lookup_reference("refs/heads/topic").target) == topic_tip


def test_merge_up_to_date_returns_false(committed_repo: RepositoryManager) -> None:
    head = committed_repo.head_commit.sha
    assert merge_branch(committed_repo, "main", target="main") is False
    assert committed_repo.head_commit.sha == head


def test_merge_in_detached_head_leaves_repo_untouched(
    committed_repo: RepositoryManager,
) -> None:
    base = committed_repo.head_commit.sha
    create_branch(committed_repo, "feature", target_sha=base)
    checkout_branch(committed_repo, "feature")
    (Path(committed_repo.path) / "feature.txt").write_text("feature change\n", encoding="utf-8")
    committed_repo.repo.index.add("feature.txt")
    committed_repo.repo.index.write()
    feature_tip = commit_changes(committed_repo, "feature change", stage_all=False).sha
    checkout_branch(committed_repo, "main")
    main_tip = committed_repo.head_commit.sha

    checkout_commit(committed_repo, main_tip)
    with pytest.raises(GitError, match="detached"):
        merge_branch(committed_repo, "feature", target="main")

    assert committed_repo.repo.head_is_detached
    assert str(committed_repo.repo.head.target) == main_tip
    assert str(committed_repo.repo.lookup_reference("refs/heads/main").target) == main_tip
    assert str(committed_repo.repo.lookup_reference("refs/heads/feature").target) == feature_tip
