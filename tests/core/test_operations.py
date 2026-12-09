"""Tests for core Git operation wrappers in :mod:`git_py_cli.core.operations`."""
from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core import operations
from git_py_cli.core.exceptions import (
    AuthError,
    DirtyWorkTreeError,
    GitError,
    GitNotInstalledError,
    InvalidRefError,
    MergeConflictError,
)
from git_py_cli.core.models import BranchAttribution, FileStatus
from git_py_cli.core.operations import (
    _CONFLICTING_STATUS_FLAGS,
    _dirty_paths,
    _url_needs_cli_fallback,
    add_remote,
    add_to_gitignore,
    branch_of_commit,
    checkout_branch,
    checkout_commit,
    checkout_fetched_branch,
    cherry_pick,
    commit_changes,
    create_branch,
    create_tag,
    delete_branch,
    delete_file_from_disk,
    delete_tag,
    discard_changes,
    discard_file,
    drop_commit,
    edit_commit_message,
    fetch,
    is_commit_pushed,
    list_remotes,
    merge_branch,
    pull,
    push,
    rebase_branch,
    remove_remote,
    rename_branch,
    reset,
    restore_index_entry,
    revert,
    snapshot_index_entry,
    squash_commits,
    stage_file,
    stage_files,
    unstage_changes,
    unstage_file,
    unstage_files,
)
from git_py_cli.core.repository import RepositoryManager

# ----- excluded API guard --------------------------------------------------


def test_excluded_diff_and_conflict_editor_operations_are_absent() -> None:
    for removed in (
        "commit_file_diff_text",
        "stage_diff_line",
        "unstage_diff_line",
        "complete_merge",
        "complete_rebase_continue",
        "complete_revert",
        "RebaseContinueResult",
    ):
        assert not hasattr(operations, removed)


# ----- stage_file / stage_files / unstage_file / unstage_files -------------


def test_stage_and_unstage_single_files_modified_new_and_deleted(
    committed_repo: RepositoryManager,
) -> None:
    root = Path(committed_repo.path)
    # 1. Stage modified tracked file.
    (root / "hello.txt").write_text("edited\n", encoding="utf-8")
    stage_file(committed_repo, "hello.txt")
    assert committed_repo.get_raw_status()["hello.txt"] == pygit2.GIT_STATUS_INDEX_MODIFIED

    # Unstage restores HEAD in index while keeping worktree edits.
    unstage_file(committed_repo, "hello.txt")
    assert committed_repo.get_raw_status()["hello.txt"] == pygit2.GIT_STATUS_WT_MODIFIED
    assert (root / "hello.txt").read_text(encoding="utf-8") == "edited\n"

    # 2. Stage new untracked file, then unstage -> back to untracked.
    (root / "new.txt").write_text("fresh\n", encoding="utf-8")
    stage_file(committed_repo, "new.txt")
    assert committed_repo.get_raw_status()["new.txt"] == pygit2.GIT_STATUS_INDEX_NEW
    unstage_file(committed_repo, "new.txt")
    assert committed_repo.get_raw_status()["new.txt"] == pygit2.GIT_STATUS_WT_NEW

    # 3. Stage worktree deletion -> INDEX_DELETED, then unstage -> WT_DELETED.
    (root / "hello.txt").unlink()
    stage_file(committed_repo, "hello.txt")
    assert committed_repo.get_raw_status()["hello.txt"] == pygit2.GIT_STATUS_INDEX_DELETED
    unstage_file(committed_repo, "hello.txt")
    assert committed_repo.get_raw_status()["hello.txt"] == pygit2.GIT_STATUS_WT_DELETED


def test_stage_and_unstage_batch_single_write_and_force_reread(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(committed_repo.path)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    (root / "ext.txt").write_text("external\n", encoding="utf-8")

    # External handle stages ext.txt while committed_repo holds an older cached index.
    _ = committed_repo.repo.index.write_tree()
    external = pygit2.Repository(str(root))
    try:
        external.index.add("ext.txt")
        external.index.write()
    finally:
        external.free()

    writes = 0
    original_write = pygit2.Index.write

    def counted_write(self):
        nonlocal writes
        writes += 1
        return original_write(self)

    monkeypatch.setattr(pygit2.Index, "write", counted_write)

    stage_files(committed_repo, ["a.txt", "b.txt", "a.txt"])
    assert writes == 1
    status = committed_repo.get_raw_status()
    assert status["a.txt"] == pygit2.GIT_STATUS_INDEX_NEW
    assert status["b.txt"] == pygit2.GIT_STATUS_INDEX_NEW
    # External staged file must survive because index.read(force=True) ran first.
    assert status["ext.txt"] == pygit2.GIT_STATUS_INDEX_NEW

    unstage_files(committed_repo, ["a.txt", "b.txt"])
    assert writes == 2
    status_after = committed_repo.get_raw_status()
    assert status_after["a.txt"] == pygit2.GIT_STATUS_WT_NEW
    assert status_after["b.txt"] == pygit2.GIT_STATUS_WT_NEW
    assert status_after["ext.txt"] == pygit2.GIT_STATUS_INDEX_NEW

    # Empty batch is a no-op with zero writes.
    stage_files(committed_repo, [])
    unstage_files(committed_repo, [])
    assert writes == 2


def test_unstage_file_on_unborn_head_and_noop_unknown(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "first.txt").write_text("1\n", encoding="utf-8")
        stage_file(mgr, "first.txt")
        assert mgr.get_raw_status()["first.txt"] == pygit2.GIT_STATUS_INDEX_NEW
        unstage_file(mgr, "first.txt")
        assert mgr.get_raw_status()["first.txt"] == pygit2.GIT_STATUS_WT_NEW
        # Unstaging a path not in HEAD or index is a safe no-op.
        unstage_file(mgr, "never-existed.txt")
    finally:
        mgr.close()


def test_stage_and_unstage_error_wrapping(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    with pytest.raises(GitError, match="Failed to stage"):
        stage_file(committed_repo, "does-not-exist.txt")

    bare_mgr = RepositoryManager()
    try:
        bare_mgr.init(str(tmp_path / "bare.git"), bare=True)
        with pytest.raises(GitError, match="bare"):
            stage_file(bare_mgr, "x.txt")
        with pytest.raises(GitError, match="bare"):
            unstage_file(bare_mgr, "x.txt")
    finally:
        bare_mgr.close()


def test_snapshot_and_restore_index_entry(committed_repo: RepositoryManager) -> None:
    before = snapshot_index_entry(committed_repo, "hello.txt")
    assert before is not None
    assert snapshot_index_entry(committed_repo, "missing.txt") is None

    (Path(committed_repo.path) / "hello.txt").write_text("changed\n", encoding="utf-8")
    stage_file(committed_repo, "hello.txt")
    assert snapshot_index_entry(committed_repo, "hello.txt") != before

    restore_index_entry(committed_repo, "hello.txt", before)
    assert snapshot_index_entry(committed_repo, "hello.txt") == before


def test_unstage_changes_refreshes_index_after_cli(tmp_git_repo: Path) -> None:
    manager = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        stage_file(manager, "tracked.txt")
        commit_changes(manager, "initial")

        (tmp_git_repo / "two.txt").write_text("two\n", encoding="utf-8")
        stage_file(manager, "two.txt")
        assert manager.repo.status().get("two.txt", 0) & pygit2.GIT_STATUS_INDEX_NEW

        unstage_changes(manager, "two.txt")
        assert not (manager.repo.status().get("two.txt", 0) & pygit2.GIT_STATUS_INDEX_NEW)
    finally:
        manager.close()


# ----- commit --------------------------------------------------------------


def test_commit_changes_creates_a_new_head(committed_repo: RepositoryManager) -> None:
    before = committed_repo.head_commit.sha
    (Path(committed_repo.path) / "hello.txt").write_text("updated\n", encoding="utf-8")
    info = commit_changes(committed_repo, "update hello")
    assert info.parents == [before]
    assert committed_repo.head_commit.sha == info.sha
    assert "update hello" in committed_repo.head_commit.message


def test_commit_changes_rejects_empty_message(committed_repo: RepositoryManager) -> None:
    with pytest.raises(GitError, match="must not be empty"):
        commit_changes(committed_repo, "   ")


@pytest.mark.parametrize("explicit_committer", [False, True])
def test_commit_signature_uses_author_unless_committer_is_explicit(
    committed_repo: RepositoryManager,
    explicit_committer: bool,
) -> None:
    author = pygit2.Signature("Actual User", "user@example.com", 1700000000, 300)
    committer = (
        pygit2.Signature("Integrator", "integrator@example.com", 1700000100, 60)
        if explicit_committer else None
    )
    info = commit_changes(
        committed_repo, "signature", author=author, committer=committer, stage_all=False,
    )
    commit = committed_repo.repo[pygit2.Oid(hex=info.sha)]
    expected = committer or author
    assert commit.author == author
    assert commit.committer == expected
    assert (info.committer_name, info.committer_email) == (expected.name, expected.email)


def test_commit_uses_disk_index_and_preserves_unstaged_edits(
    committed_repo: RepositoryManager,
) -> None:
    root = Path(committed_repo.path)
    old_tree = committed_repo.repo.index.write_tree()
    external = pygit2.Repository(str(root))
    try:
        (root / "hello.txt").write_bytes(b"staged version\n")
        (root / "added.txt").write_bytes(b"staged addition\n")
        external.index.add_all()
        external.index.write()
        staged_tree = external.index.write_tree()
    finally:
        external.free()
    assert staged_tree != old_tree
    (root / "hello.txt").write_bytes(b"later unstaged version\n")
    (root / "untracked.txt").write_bytes(b"do not commit\n")

    info = commit_changes(committed_repo, "only staged", stage_all=False)
    assert committed_repo.repo[pygit2.Oid(hex=info.sha)].tree_id == staged_tree
    assert (root / "hello.txt").read_bytes() == b"later unstaged version\n"
    fresh = pygit2.Repository(str(root))
    try:
        assert fresh.status() == {
            "hello.txt": pygit2.GIT_STATUS_WT_MODIFIED,
            "untracked.txt": pygit2.GIT_STATUS_WT_NEW,
        }
    finally:
        fresh.free()


def test_commit_index_read_failure_keeps_head_and_reports_domain_error(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = committed_repo.repo.head.target

    def _fail_read(*_args, **_kwargs):
        raise OSError("cannot read index")

    monkeypatch.setattr(pygit2.Index, "read", _fail_read)
    with pytest.raises(GitError, match="cannot read index"):
        commit_changes(committed_repo, "must fail", stage_all=False)
    assert committed_repo.repo.head.target == head


def test_commit_changes_does_not_stage_untracked_files(
    committed_repo: RepositoryManager,
) -> None:
    repo = committed_repo.repo
    tracked = Path(committed_repo.path) / "hello.txt"
    untracked = Path(committed_repo.path) / "untracked.txt"
    tracked.write_bytes(b"tracked edit\n")
    untracked.write_bytes(b"private build output\n")

    info = commit_changes(committed_repo, message="m", stage_all=True)
    commit = repo[pygit2.Oid(hex=info.sha)]
    assert repo[commit.tree["hello.txt"].id].data == b"tracked edit\n"
    assert "untracked.txt" not in commit.tree
    assert repo.status()["untracked.txt"] & pygit2.GIT_STATUS_WT_NEW


def test_commit_changes_first_commit_in_unborn_head(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "a.txt").write_bytes(b"first\n")
        stage_file(mgr, "a.txt")
        info = commit_changes(mgr, message="first")
        assert not mgr.repo.head_is_unborn
        assert info.parents == []
        commit = mgr.repo[mgr.repo.head.target]
        assert mgr.repo[commit.tree["a.txt"].id].data == b"first\n"
    finally:
        mgr.close()


# ----- branches ------------------------------------------------------------


def test_create_delete_rename_and_checkout_branch(committed_repo: RepositoryManager) -> None:
    parent_sha = committed_repo.head_commit.parents[0]
    create_branch(committed_repo, "feature", target_sha=parent_sha)
    assert any(b.name == "feature" and b.target_sha == parent_sha for b in committed_repo.branches)

    rename_branch(committed_repo, "feature", "renamed")
    names = {b.name for b in committed_repo.branches if not b.is_remote}
    assert "feature" not in names and "renamed" in names

    checkout_branch(committed_repo, "renamed")
    assert committed_repo.head_commit.parents == []
    with pytest.raises(GitError, match="current branch"):
        delete_branch(committed_repo, "renamed")

    checkout_branch(committed_repo, "main")
    delete_branch(committed_repo, "renamed")
    assert not any(b.name == "renamed" for b in committed_repo.branches)

    with pytest.raises(InvalidRefError):
        create_branch(committed_repo, "bad", target_sha="0" * 40)
    with pytest.raises(InvalidRefError):
        delete_branch(committed_repo, "does-not-exist")
    with pytest.raises(InvalidRefError):
        checkout_branch(committed_repo, "nope")
    with pytest.raises(InvalidRefError):
        rename_branch(committed_repo, "does-not-exist", "x")


def test_rename_branch_collision_without_and_with_force(committed_repo: RepositoryManager) -> None:
    create_branch(committed_repo, "a")
    create_branch(committed_repo, "b")
    with pytest.raises(GitError, match="already exists"):
        rename_branch(committed_repo, "a", "b")
    rename_branch(committed_repo, "a", "b", force=True)
    names = [b.name for b in committed_repo.branches if not b.is_remote]
    assert "a" not in names and names.count("b") == 1


def test_checkout_safe_untracked_ignored_dirty_and_rollback(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(committed_repo.path)
    create_branch(committed_repo, "branch_b", target_sha=committed_repo.head_commit.parents[0])

    # Untracked file does not block SAFE checkout.
    (root / "new.txt").write_text("untracked\n", encoding="utf-8")
    assert checkout_branch(committed_repo, "branch_b") is None
    assert committed_repo.repo.head.shorthand == "branch_b"
    assert (root / "new.txt").read_text(encoding="utf-8") == "untracked\n"

    checkout_branch(committed_repo, "main")
    assert not (_CONFLICTING_STATUS_FLAGS & pygit2.GIT_STATUS_WT_NEW)
    assert not (_CONFLICTING_STATUS_FLAGS & pygit2.GIT_STATUS_IGNORED)
    assert _dirty_paths(committed_repo.repo) == []

    # Tracked modification blocks SAFE checkout.
    (root / "hello.txt").write_text("local edit\n", encoding="utf-8")
    res = checkout_branch(committed_repo, "branch_b")
    assert res == {"dirty_files": ["hello.txt"]}
    assert committed_repo.repo.head.shorthand == "main"

    # A failed tree checkout must leave the original HEAD in place.
    discard_file(committed_repo, "hello.txt")
    main_text = (root / "hello.txt").read_text(encoding="utf-8")

    def _broken_checkout_tree(self, tree, strategy=0):
        raise pygit2.GitError("simulated checkout failure")

    monkeypatch.setattr(pygit2.Repository, "checkout_tree", _broken_checkout_tree)
    with pytest.raises(DirtyWorkTreeError, match="branch_b"):
        checkout_branch(committed_repo, "branch_b")
    assert committed_repo.repo.head.shorthand == "main"
    assert (root / "hello.txt").read_text(encoding="utf-8") == main_text


def test_checkout_restores_tree_if_head_cannot_be_updated(committed_repo, monkeypatch):
    repo = committed_repo
    original = repo.head_commit.sha
    create_branch(repo, "previous", repo.head_commit.parents[0])

    def fail_set_head(self, target):
        raise pygit2.GitError("HEAD is locked")

    monkeypatch.setattr(pygit2.Repository, "set_head", fail_set_head)
    with pytest.raises(DirtyWorkTreeError, match="HEAD is locked"):
        checkout_branch(repo, "previous")
    assert repo.head_commit.sha == original
    assert repo.repo.head.shorthand == "main"
    assert repo.get_raw_status() == {}


def test_checkout_commit_detached(committed_repo: RepositoryManager) -> None:
    parent = committed_repo.head_commit.parents[0]
    assert checkout_commit(committed_repo, parent) is None
    assert committed_repo.repo.head_is_detached
    assert committed_repo.head_commit.sha == parent


def test_checkout_fetched_branch_creates_and_handles_divergence(
    committed_repo: RepositoryManager,
) -> None:
    repo = committed_repo.repo
    repo.remotes.create("origin", "https://example.invalid/repo.git")
    head_oid = repo.head.target
    parent_oid = pygit2.Oid(hex=committed_repo.head_commit.parents[0])
    repo.references.create("refs/remotes/origin/topic", head_oid)

    assert checkout_fetched_branch(committed_repo, "origin/topic") is False
    assert repo.head.shorthand == "topic"
    assert repo.branches.local["topic"].upstream.shorthand == "origin/topic"

    # Diverge local topic from origin/topic.
    (Path(committed_repo.path) / "hello.txt").write_text("local diverged\n", encoding="utf-8")
    local_tip = commit_changes(committed_repo, "local diverged").sha
    repo.references.create("refs/remotes/origin/topic", parent_oid, force=True)

    assert checkout_fetched_branch(committed_repo, "origin/topic", force=False) is True
    assert committed_repo.head_commit.sha == local_tip

    assert checkout_fetched_branch(committed_repo, "origin/topic", force=True) is False
    assert committed_repo.head_commit.sha == str(parent_oid)


# ----- history rewrite & inspection ----------------------------------------


def test_cherry_pick_stage_commit_and_conflict(
    tmp_git_repo: Path,
    make_commit,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        base = make_commit("base", files={"a.txt": "A\n"})
        tip = make_commit("tip", files={"c.txt": "C\n"}, parents=[base])
        side = make_commit("adds b", files={"b.txt": "B\n"}, parents=[base], ref="refs/heads/side")

        info = cherry_pick(mgr, str(side), create_commit=True)
        assert info.message.strip() == "adds b"
        assert mgr.head_commit.sha == info.sha
        assert mgr.head_commit.parents == [str(tip)]

        # Conflict check: build two diverging branches editing a.txt cleanly.
        create_branch(mgr, "side2", target_sha=str(base))
        checkout_branch(mgr, "side2")
        (tmp_git_repo / "a.txt").write_text("S\n", encoding="utf-8")
        side_sha = commit_changes(mgr, "edit a side").sha
        checkout_branch(mgr, "main")
        (tmp_git_repo / "a.txt").write_text("M\n", encoding="utf-8")
        commit_changes(mgr, "edit a main")
        with pytest.raises(MergeConflictError) as exc_info:
            cherry_pick(mgr, side_sha)
        assert "a.txt" in exc_info.value.conflicting_paths
    finally:
        mgr.close()


def test_revert_clean_stages_inverse(committed_repo: RepositoryManager) -> None:
    target_sha = committed_repo.head_commit.sha
    info = revert(committed_repo, target_sha)
    assert info.sha == target_sha


def test_drop_commit_tip_middle_and_rejections(tmp_git_repo: Path, make_commit) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        c1 = make_commit("c1", files={"a.txt": "A\n"})
        c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
        make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])

        drop_commit(mgr, str(c2))
        history = [c.sha for c in mgr.get_all_history()]
        assert str(c2) not in history
        assert mgr.head_commit.parents == [str(c1)]
        assert (tmp_git_repo / "c.txt").exists()
        assert not (tmp_git_repo / "b.txt").exists()

        drop_commit(mgr, mgr.head_commit.sha)
        assert mgr.head_commit.sha == str(c1)

        with pytest.raises(GitError, match="root commit"):
            drop_commit(mgr, str(c1))

        side = make_commit("side", files={"s.txt": "S\n"}, parents=[c1], ref="refs/heads/side")
        with pytest.raises(GitError, match="not an ancestor of HEAD"):
            drop_commit(mgr, str(side))
        merge = make_commit("merge", parents=[c1, side])
        with pytest.raises(GitError, match="merge commit"):
            drop_commit(mgr, str(merge))
    finally:
        mgr.close()


def test_edit_commit_message_tip_and_middle(tmp_git_repo: Path, make_commit) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        c1 = make_commit("c1", files={"a.txt": "A\n"})
        c2 = make_commit("c2 old", files={"b.txt": "B\n"}, parents=[c1])
        make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])

        edit_commit_message(mgr, str(c2), "c2 new")
        assert mgr.head_commit.message.strip() == "c3"
        parent_of_tip = mgr.repo[mgr.repo.head.target].parents[0]
        assert parent_of_tip.message.strip() == "c2 new"

        new_tip = edit_commit_message(mgr, mgr.head_commit.sha, "c3 amended")
        assert new_tip.message.strip() == "c3 amended"
        assert mgr.head_commit.sha == new_tip.sha

        with pytest.raises(GitError, match="must not be empty"):
            edit_commit_message(mgr, mgr.head_commit.sha, "   ")
    finally:
        mgr.close()


def test_is_commit_pushed_and_branch_of_commit(tmp_git_repo: Path, make_commit) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        base = make_commit("base", files={"a.txt": "A\n"})
        tip = make_commit("tip", files={"b.txt": "B\n"}, parents=[base])
        assert not is_commit_pushed(mgr, str(base))
        mgr.repo.references.create("refs/remotes/origin/main", base)
        assert is_commit_pushed(mgr, str(base))
        assert not is_commit_pushed(mgr, str(tip))

        assert branch_of_commit(mgr, str(tip)) == BranchAttribution("main", True)
        mgr.repo.references.create("refs/heads/feature", base)
        feature_only = make_commit(
            "feature work", files={"f.txt": "F\n"}, parents=[base], ref="refs/heads/feature",
        )
        assert branch_of_commit(mgr, str(feature_only)) == BranchAttribution("feature", True)
        merge = make_commit("merge feature", parents=[tip, feature_only])
        assert branch_of_commit(mgr, str(merge)) == BranchAttribution("main", True)
        mgr.repo.references.delete("refs/heads/feature")
        assert branch_of_commit(mgr, str(feature_only)) == BranchAttribution("main", False)

        with pytest.raises(InvalidRefError):
            branch_of_commit(mgr, "f" * 40)
    finally:
        mgr.close()


def test_squash_commits_tip_middle_and_rejections(tmp_git_repo: Path, make_commit) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        c1 = make_commit("c1", files={"a.txt": "A\n"})
        c2 = make_commit("c2", files={"b.txt": "B\n"}, parents=[c1])
        c3 = make_commit("c3", files={"c.txt": "C\n"}, parents=[c2])
        make_commit("c4", files={"d.txt": "D\n"}, parents=[c3])

        # Middle squash via interactive rebase.
        mid = squash_commits(mgr, [str(c3), str(c2)], "c2+c3")
        assert mid.parents == [str(c1)]
        assert [c.message.strip() for c in mgr.get_all_history()] == ["c4", "c2+c3", "c1"]

        # Tip squash preserves worktree & index.
        tip = squash_commits(mgr, [mgr.head_commit.sha, mid.sha], "all squashed")
        assert tip.parents == [str(c1)]
        assert [c.message.strip() for c in mgr.get_all_history()] == ["all squashed", "c1"]

        with pytest.raises(GitError, match="at least two"):
            squash_commits(mgr, [tip.sha], "nope")
        with pytest.raises(GitError, match="root commit"):
            squash_commits(mgr, [tip.sha, str(c1)], "nope")
    finally:
        mgr.close()


def test_reset_modes_and_errors(committed_repo: RepositoryManager) -> None:
    target = committed_repo.head_commit.parents[0]
    reset(committed_repo, target, mode="mixed")
    assert committed_repo.head_commit.sha == target
    assert {c.path: c.status for c in committed_repo.get_status()} == {
        "hello.txt": FileStatus.MODIFIED,
    }
    with pytest.raises(GitError, match="Invalid reset mode"):
        reset(committed_repo, "HEAD", mode="gentle")
    with pytest.raises(InvalidRefError):
        reset(committed_repo, "0" * 40)


# ----- tags ----------------------------------------------------------------


@pytest.mark.parametrize("message", [None, "Release notes", ""])
def test_create_and_delete_tag(committed_repo: RepositoryManager, message: str | None) -> None:
    repo = committed_repo.repo
    target = committed_repo.head_commit.parents[0]
    tagger = pygit2.Signature("Tag author", "tag@example.com")

    oid = create_tag(committed_repo, "release/v1", target, message, tagger)
    ref = repo.lookup_reference("refs/tags/release/v1")
    assert str(ref.target) == oid
    tag = committed_repo.tags[0]
    assert tag.is_annotated is (message is not None)
    if message is not None:
        assert tag.message == message
        assert tag.tagger_name == "Tag author"

    with pytest.raises(GitError):
        create_tag(committed_repo, "release/v1", committed_repo.head_commit.sha, message)

    with pytest.raises(GitError, match="changed after creation"):
        delete_tag(committed_repo, "release/v1", expected_target="0" * 40)

    delete_tag(committed_repo, "release/v1", expected_target=oid)
    assert committed_repo.tags == []
    delete_tag(committed_repo, "release/v1", missing_ok=True)
    with pytest.raises(InvalidRefError):
        delete_tag(committed_repo, "release/v1")


@pytest.mark.parametrize("name", ["", "bad tag", "a..b", "../tag", "tag.lock", "-tag"])
def test_create_tag_rejects_invalid_name(committed_repo: RepositoryManager, name: str) -> None:
    with pytest.raises(InvalidRefError, match="Invalid tag name"):
        create_tag(committed_repo, name, committed_repo.head_commit.sha)


@pytest.mark.parametrize("target", ["missing", "0" * 40, "tree", "blob"])
def test_create_tag_requires_a_commit(committed_repo: RepositoryManager, target: str) -> None:
    if target == "tree":
        target = str(committed_repo.repo.head.peel(pygit2.Commit).tree_id)
    elif target == "blob":
        target = str(committed_repo.repo.create_blob(b"hello"))
    with pytest.raises(InvalidRefError):
        create_tag(committed_repo, "v1", target)


# ----- worktree utilities (discard, gitignore, delete) ---------------------


def test_discard_file_and_discard_changes(committed_repo: RepositoryManager) -> None:
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("dirty\n", encoding="utf-8")
    discard_file(committed_repo, "hello.txt")
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"

    (root / "hello.txt").write_text("dirty again\n", encoding="utf-8")
    stage_file(committed_repo, "hello.txt")
    discard_changes(committed_repo)
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert committed_repo.get_raw_status() == {}


@pytest.mark.parametrize("original", [None, b"", b"*.log", b"*.log\n", b"*.log\r\n"])
def test_add_to_gitignore_idempotent_and_refreshes_status(
    committed_repo: RepositoryManager,
    original: bytes | None,
) -> None:
    root = Path(committed_repo.path)
    gitignore = root / ".gitignore"
    if original is not None:
        gitignore.write_bytes(original)
    files = {"cache/first.txt", "cache/nested/second.txt", "cache-other/keep.txt"}
    for path in files:
        full_path = root / path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_bytes(b"untracked\n")
    assert files <= committed_repo.repo.status().keys()

    add_to_gitignore(committed_repo, "cache/")
    assert set(committed_repo.repo.status()) == {".gitignore", "cache-other/keep.txt"}
    assert gitignore.read_text(encoding="utf-8").splitlines() == (
        (["*.log"] if original else []) + ["cache/"]
    )
    written = gitignore.read_bytes()
    add_to_gitignore(committed_repo, "cache/")
    assert gitignore.read_bytes() == written


def test_delete_file_from_disk_file_dir_and_missing(committed_repo: RepositoryManager) -> None:
    root = Path(committed_repo.path)
    (root / "temp.txt").write_text("bye\n", encoding="utf-8")
    delete_file_from_disk(committed_repo, "temp.txt")
    assert not (root / "temp.txt").exists()

    (root / "dir" / "nested.txt").parent.mkdir()
    (root / "dir" / "nested.txt").write_text("bye\n", encoding="utf-8")
    delete_file_from_disk(committed_repo, "dir")
    assert not (root / "dir").exists()

    with pytest.raises(GitError, match="File not found"):
        delete_file_from_disk(committed_repo, "missing.txt")


# ----- remotes, push, fetch, pull, rebase, subprocess encoding -------------


@pytest.fixture
def origin_and_clone(
    tmp_path: Path,
) -> Iterator[tuple[RepositoryManager, RepositoryManager, Path]]:
    origin_path = tmp_path / "origin.git"
    clone_path = tmp_path / "clone"
    origin_raw = pygit2.init_repository(str(origin_path), bare=True)
    origin_raw.free()
    cloned_raw = pygit2.clone_repository(str(origin_path), str(clone_path))
    try:
        sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
        (clone_path / "f.txt").write_text("x\n", encoding="utf-8")
        cloned_raw.index.add("f.txt")
        cloned_raw.index.write()
        tree = cloned_raw.index.write_tree()
        cloned_raw.create_commit("HEAD", sig, sig, "init", tree, [])
        branch_name = cloned_raw.head.shorthand
        push(cloned_raw, "origin", f"refs/heads/{branch_name}")
    finally:
        cloned_raw.free()

    origin_mgr = RepositoryManager(str(origin_path))
    clone_mgr = RepositoryManager(str(clone_path))
    try:
        yield origin_mgr, clone_mgr, clone_path
    finally:
        clone_mgr.close()
        origin_mgr.close()


def test_push_fetch_and_pull_via_local_origin(origin_and_clone) -> None:
    _origin, clone, clone_root = origin_and_clone
    branch = next(b.name for b in clone.branches if b.is_head)

    (clone_root / "g.txt").write_text("g\n", encoding="utf-8")
    stage_file(clone, "g.txt")
    commit_changes(clone, "add g", stage_all=False)
    push(clone, "origin", f"refs/heads/{branch}")

    second = clone_root.parent / "second"
    second_raw = pygit2.clone_repository(str(clone_root.parent / "origin.git"), str(second))
    second_raw.free()
    second_mgr = RepositoryManager(str(second))
    try:
        fetch(second_mgr, "origin")
        second_mgr.repo.lookup_reference(f"refs/remotes/origin/{branch}").resolve()

        # Add another commit on first clone, push, and pull on second clone.
        (clone_root / "h.txt").write_text("h\n", encoding="utf-8")
        stage_file(clone, "h.txt")
        commit_changes(clone, "add h", stage_all=False)
        push(clone, "origin", f"refs/heads/{branch}")

        pull(second_mgr, "origin", f"refs/heads/{branch}")
        assert second_mgr.head_commit.message.strip() == "add h"
    finally:
        second_mgr.close()


def test_pull_without_upstream_raises_git_error(tmp_git_repo: Path) -> None:
    manager = RepositoryManager(str(tmp_git_repo))
    try:
        repo = manager.repo
        signature = pygit2.Signature("tester", "tester@example.com")
        tree = repo.TreeBuilder().write()
        repo.create_commit("refs/heads/local-only", signature, signature, "initial", tree, [])
        repo.set_head("refs/heads/local-only")
        repo.checkout_head()

        with pytest.raises(
            GitError, match=r"No upstream branch configured for local-only",
        ) as exc_info:
            pull(manager)
        assert "git branch --set-upstream-to" in str(exc_info.value)
    finally:
        manager.close()


def test_remote_crud_and_errors(committed_repo: RepositoryManager) -> None:
    assert list_remotes(committed_repo) == []
    assert add_remote(committed_repo, "upstream", "https://example.com/u.git") == "upstream"
    remotes = list_remotes(committed_repo)
    assert [r.name for r in remotes] == ["upstream"]
    assert remotes[0].url == "https://example.com/u.git"

    with pytest.raises(GitError, match="already exists"):
        add_remote(committed_repo, "upstream", "https://example.com/other.git")
    with pytest.raises(GitError, match="name"):
        add_remote(committed_repo, "", "https://x.git")
    with pytest.raises(GitError, match="URL"):
        add_remote(committed_repo, "origin", "   ")

    remove_remote(committed_repo, "upstream")
    assert list_remotes(committed_repo) == []
    with pytest.raises(InvalidRefError):
        remove_remote(committed_repo, "no-such-remote")
    with pytest.raises(InvalidRefError):
        push(committed_repo, "no-such-remote")
    with pytest.raises(InvalidRefError):
        fetch(committed_repo, "no-such-remote")


def test_push_auth_error_uses_domain_exception(
    monkeypatch: pytest.MonkeyPatch,
    committed_repo: RepositoryManager,
) -> None:
    class _FakeRemote:
        url = "https://example.com/repo.git"
        push_url = None

        def push(self, *args: object, **kwargs: object) -> None:
            raise pygit2.GitError("authentication failed for 'https://x@example.com/repo.git'")

    class _FakeRemotes:
        def __getitem__(self, name: str) -> _FakeRemote:
            return _FakeRemote()

    monkeypatch.setattr(committed_repo.repo, "remotes", _FakeRemotes())
    with pytest.raises(AuthError):
        push(committed_repo, "origin", "refs/heads/main")


def test_rebase_branch_detached_and_missing_git_cli(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout_commit(committed_repo, committed_repo.head_commit.sha)
    with pytest.raises(GitError, match="detached"):
        rebase_branch(committed_repo, "main")

    checkout_branch(committed_repo, "main")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(GitNotInstalledError):
        rebase_branch(committed_repo, "HEAD")


def test_merge_unknown_source_suggests_fetch(committed_repo: RepositoryManager) -> None:
    with pytest.raises(InvalidRefError) as exc_info:
        merge_branch(committed_repo, "renovate/nonexistent")
    assert "fetch" in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "url,expected",
    [
        ("git@github.com:user/repo.git", True),
        ("ssh://git@github.com/user/repo.git", True),
        ("git+ssh://git@github.com/user/repo.git", True),
        ("https://github.com/user/repo.git", False),
        ("file:///path/to/repo", False),
        ("", False),
    ],
)
def test_url_needs_cli_fallback(url: str, expected: bool) -> None:
    assert _url_needs_cli_fallback(url) is expected


def test_subprocess_runs_use_utf8_encoding_replace(
    tmp_git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = RepositoryManager(str(tmp_git_repo))
    try:
        captured_kwargs: dict[str, object] = {}

        def fake_run(*_args, **kwargs) -> subprocess.CompletedProcess[str]:
            captured_kwargs.update(kwargs)
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        monkeypatch.setattr(operations.shutil, "which", lambda _name: "git")
        monkeypatch.setattr(operations.subprocess, "run", fake_run)

        operations._run_git_in_workdir(manager.repo, ["status"])
        assert captured_kwargs["encoding"] == "utf-8"
        assert captured_kwargs["errors"] == "replace"
    finally:
        manager.close()
