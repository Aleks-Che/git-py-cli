"""Conflict detection, read_conflict_state (internal & external), and Abort flows."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import (
    GitError,
    GitNotInstalledError,
    MergeConflictError,
    RebaseConflictError,
)
from git_py_cli.core.operations import (
    abort_merge,
    abort_rebase,
    abort_revert,
    checkout_branch,
    commit_changes,
    conflicting_paths,
    create_branch,
    is_merge_in_progress,
    is_rebase_in_progress,
    merge_branch,
    merge_head_oid,
    rebase_branch,
    revert_commit,
    revert_head_oid,
)
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.core.worktree_status import read_conflict_state


def _create_conflict_setup(repo: RepositoryManager) -> tuple[str, str]:
    """Create diverging ``feature`` and ``main`` branches editing ``hello.txt``."""
    create_branch(repo, "feature")
    checkout_branch(repo, "feature")
    (Path(repo.path) / "hello.txt").write_text("feature says hi\n", encoding="utf-8")
    feat_sha = commit_changes(repo, "feature hello").sha
    checkout_branch(repo, "main")
    (Path(repo.path) / "hello.txt").write_text("main says hi\n", encoding="utf-8")
    main_sha = commit_changes(repo, "main hello").sha
    return main_sha, feat_sha


def test_clean_repo_has_no_conflict_state(committed_repo: RepositoryManager) -> None:
    assert is_merge_in_progress(committed_repo) is False
    assert merge_head_oid(committed_repo) is None
    assert is_rebase_in_progress(committed_repo) is False
    assert revert_head_oid(committed_repo) is None
    assert conflicting_paths(committed_repo) == []
    assert read_conflict_state(committed_repo) is None


def test_merge_conflict_context_detection_and_abort(committed_repo: RepositoryManager) -> None:
    main_sha, feat_sha = _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError) as exc_info:
        merge_branch(committed_repo, "feature")

    err = exc_info.value
    assert err.conflicting_paths == ["hello.txt"]
    assert err.source_oid == feat_sha
    assert err.target_branch == "main"
    assert err.target_oid == main_sha

    assert is_merge_in_progress(committed_repo) is True
    assert merge_head_oid(committed_repo) == feat_sha
    assert conflicting_paths(committed_repo) == ["hello.txt"]

    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "merge"
    assert state["in_progress"] is True
    assert state["conflicting_paths"] == ["hello.txt"]
    assert state["source"] == feat_sha
    assert state["target"] == "main"

    abort_merge(committed_repo)
    assert is_merge_in_progress(committed_repo) is False
    assert merge_head_oid(committed_repo) is None
    assert conflicting_paths(committed_repo) == []
    assert read_conflict_state(committed_repo) is None
    assert (Path(committed_repo.path) / "hello.txt").read_text(encoding="utf-8") == "main says hi\n"


def test_merge_conflict_from_other_branch_keeps_head_on_target(
    committed_repo: RepositoryManager,
) -> None:
    main_sha, feat_sha = _create_conflict_setup(committed_repo)
    create_branch(committed_repo, "dev", target_sha=committed_repo.head_commit.parents[0])
    checkout_branch(committed_repo, "dev")

    with pytest.raises(MergeConflictError) as exc_info:
        merge_branch(committed_repo, "feature", target="main")

    assert exc_info.value.conflicting_paths == ["hello.txt"]
    assert exc_info.value.source_oid == feat_sha
    assert exc_info.value.target_branch == "main"
    assert exc_info.value.target_oid == main_sha
    assert committed_repo.repo.head.shorthand == "main"
    assert is_merge_in_progress(committed_repo) is True

    abort_merge(committed_repo)
    assert is_merge_in_progress(committed_repo) is False
    assert committed_repo.head_commit.sha == main_sha


def test_external_git_merge_conflict_detected_and_aborted(
    committed_repo: RepositoryManager,
) -> None:
    _main_sha, feat_sha = _create_conflict_setup(committed_repo)
    result = subprocess.run(
        ["git", "-C", committed_repo.path, "merge", "feature"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0

    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "merge"
    assert state["source"] == feat_sha
    assert state["conflicting_paths"] == ["hello.txt"]

    abort_merge(committed_repo)
    assert read_conflict_state(committed_repo) is None


def test_abort_merge_errors(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(GitError, match="No merge in progress"):
        abort_merge(committed_repo)

    _create_conflict_setup(committed_repo)
    with pytest.raises(MergeConflictError):
        merge_branch(committed_repo, "feature")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(GitNotInstalledError):
        abort_merge(committed_repo)


def test_rebase_conflict_detection_and_abort(committed_repo: RepositoryManager) -> None:
    _main_sha, feat_sha = _create_conflict_setup(committed_repo)
    checkout_branch(committed_repo, "feature")

    with pytest.raises(RebaseConflictError):
        rebase_branch(committed_repo, "main")

    assert is_rebase_in_progress(committed_repo) is True
    assert conflicting_paths(committed_repo) == ["hello.txt"]
    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "rebase"
    assert state["conflicting_paths"] == ["hello.txt"]

    abort_rebase(committed_repo)
    assert is_rebase_in_progress(committed_repo) is False
    assert read_conflict_state(committed_repo) is None
    assert str(committed_repo.repo.lookup_reference("refs/heads/feature").target) == feat_sha


def test_external_git_rebase_conflict_detected_and_aborted(
    committed_repo: RepositoryManager,
) -> None:
    _main_sha, feat_sha = _create_conflict_setup(committed_repo)
    checkout_branch(committed_repo, "feature")
    result = subprocess.run(
        ["git", "-C", committed_repo.path, "rebase", "main"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0

    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "rebase"
    assert state["conflicting_paths"] == ["hello.txt"]

    abort_rebase(committed_repo)
    assert read_conflict_state(committed_repo) is None
    assert str(committed_repo.repo.lookup_reference("refs/heads/feature").target) == feat_sha


def test_abort_rebase_without_in_progress_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="No rebase in progress"):
        abort_rebase(committed_repo)


def test_revert_conflict_detection_and_abort(committed_repo: RepositoryManager) -> None:
    target = committed_repo.head_commit.sha
    (Path(committed_repo.path) / "hello.txt").write_text("later greeting\n", encoding="utf-8")
    tip = commit_changes(committed_repo, "later greeting").sha

    with pytest.raises(MergeConflictError) as exc_info:
        revert_commit(committed_repo, target)
    assert exc_info.value.conflicting_paths == ["hello.txt"]
    assert revert_head_oid(committed_repo) == target

    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "revert"
    assert state["sha"] == target
    assert state["conflicting_paths"] == ["hello.txt"]

    abort_revert(committed_repo)
    assert revert_head_oid(committed_repo) is None
    assert read_conflict_state(committed_repo) is None
    assert committed_repo.head_commit.sha == tip
    hello_text = (Path(committed_repo.path) / "hello.txt").read_text(encoding="utf-8")
    assert hello_text == "later greeting\n"


def test_abort_revert_without_in_progress_raises(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="No revert in progress"):
        abort_revert(committed_repo)


def test_read_conflict_state_detects_cherry_pick_and_raw_index_conflict(
    committed_repo: RepositoryManager,
) -> None:
    # CHERRY_PICK_HEAD marker detection.
    git_dir = Path(committed_repo.repo.path)
    (git_dir / "CHERRY_PICK_HEAD").write_text(
        committed_repo.head_commit.sha + "\n", encoding="utf-8",
    )
    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "cherry-pick"
    (git_dir / "CHERRY_PICK_HEAD").unlink()

    # Raw index conflict without operation marker.
    index = committed_repo.repo.index
    entry = index["hello.txt"]
    index.add_conflict(entry, entry, entry)
    index.write()
    state = read_conflict_state(committed_repo)
    assert state is not None
    assert state["operation"] == "conflict"
    assert state["conflicting_paths"] == ["hello.txt"]
    # Ensure bare repo reports False for is_rebase_in_progress.
    assert is_rebase_in_progress(committed_repo) is False
    assert isinstance(pygit2.GIT_STATUS_CONFLICTED, int)


def test_ordinary_commit_preserves_resolved_merge_for_git_continue(committed_repo):
    repo = committed_repo
    main, feature = _create_conflict_setup(repo)
    with pytest.raises(MergeConflictError):
        merge_branch(repo, "feature")
    (Path(repo.path) / "hello.txt").write_bytes(b"resolved")
    subprocess.run(["git", "add", "hello.txt"], cwd=repo.path, check=True)
    with pytest.raises(GitError, match="git merge --continue"):
        commit_changes(repo, "ordinary commit", stage_all=False)
    assert repo.head_commit.sha == main
    assert merge_head_oid(repo) == feature
    repo.repo.index.read(force=True)
    assert repo.repo[repo.repo.index["hello.txt"].id].data == b"resolved"
