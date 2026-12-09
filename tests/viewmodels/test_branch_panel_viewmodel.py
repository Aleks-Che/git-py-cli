"""Unit tests for :class:`git_py_cli.viewmodels.branch_panel_viewmodel.BranchPanelViewModel`."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.models import BranchInfo, RemoteInfo, StashInfo, TagInfo
from git_py_cli.core.operations import (
    add_remote,
    checkout_commit,
    create_branch,
    fetch,
    push,
    stash_push,
)
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.utils.task_runner import ThreadedTaskRunner
from git_py_cli.viewmodels.branch_panel_viewmodel import BranchPanelViewModel


def _sig() -> pygit2.Signature:
    return pygit2.Signature("tester", "t@example.com", int(time.time()), 0)


# ----- lifecycle / binding -------------------------------------------------


def test_set_repository_none_clears_state_and_emits() -> None:
    vm = BranchPanelViewModel()
    fired = 0

    def _on_changed() -> None:
        nonlocal fired
        fired += 1

    vm.references_changed.connect(_on_changed)
    vm.set_repository(None)

    assert fired == 1
    assert vm.repository_manager() is None
    assert vm.local_branches() == []
    assert vm.remote_branches() == []
    assert vm.tags() == []
    assert vm.stash_list() == []
    assert vm.remotes() == []
    assert vm.current_branch_name() is None


def test_refresh_without_repo_or_with_closed_manager_emits_empty() -> None:
    vm = BranchPanelViewModel()
    fired = 0
    vm.references_changed.connect(lambda: None)

    def _count() -> None:
        nonlocal fired
        fired += 1

    vm.references_changed.connect(_count)
    vm.refresh()
    assert fired == 1

    closed = RepositoryManager()
    closed.close()
    vm.set_repository(closed)
    assert fired == 2
    assert vm.local_branches() == []
    assert vm.remote_branches() == []
    assert vm.tags() == []
    assert vm.stash_list() == []
    assert vm.remotes() == []
    assert vm.current_branch_name() is None


def test_set_repository_refresh_false_defers_enumeration(
    committed_repo: RepositoryManager,
) -> None:
    vm = BranchPanelViewModel()
    fired = 0

    def _count() -> None:
        nonlocal fired
        fired += 1

    vm.references_changed.connect(_count)
    vm.set_repository(committed_repo, refresh=False)
    assert vm.repository_manager() is committed_repo
    assert fired == 0
    assert vm.local_branches() == []

    vm.refresh()
    assert fired == 1
    assert {b.name for b in vm.local_branches()} == {"main"}


# ----- branches & remote suppression ---------------------------------------


def test_local_branches_marks_head_and_returns_defensive_copies(
    committed_repo: RepositoryManager,
) -> None:
    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo)

    locals_first = vm.local_branches()
    head_entries = [b for b in locals_first if b.is_head]
    assert len(head_entries) == 1
    assert head_entries[0].name == "main"
    assert isinstance(head_entries[0], BranchInfo)
    assert vm.remote_branches() == []
    assert vm.current_branch_name() == "main"

    locals_first.clear()
    assert len(vm.local_branches()) == 1


def test_remote_branch_suppression_rules(committed_repo: RepositoryManager) -> None:
    """Same-tip remote duplicates and */HEAD are suppressed; diverged and remote-only stay."""
    repo = committed_repo.repo
    head_sha = committed_repo.head_commit.sha
    parent_sha = committed_repo.head_commit.parents[0]

    repo.create_reference("refs/heads/release", head_sha, force=True)
    repo.create_reference("refs/heads/diverged", head_sha, force=True)

    # Duplicates local tips -> suppressed
    repo.create_reference("refs/remotes/origin/main", head_sha, force=True)
    repo.create_reference("refs/remotes/origin/release", head_sha, force=True)
    # Synthetic remote HEAD -> suppressed
    repo.create_reference("refs/remotes/origin/HEAD", head_sha, force=True)
    repo.create_reference("refs/remotes/upstream/HEAD", head_sha, force=True)
    # Diverged from local tip -> kept
    repo.create_reference("refs/remotes/origin/diverged", parent_sha, force=True)
    # Remote-only branch (no local counterpart) -> kept
    repo.create_reference("refs/remotes/origin/feature", head_sha, force=True)

    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo)

    local_names = {b.name for b in vm.local_branches()}
    remote_names = {b.name for b in vm.remote_branches()}

    assert local_names == {"main", "release", "diverged"}
    assert "origin/main" not in remote_names
    assert "origin/release" not in remote_names
    assert "origin/HEAD" not in remote_names
    assert "upstream/HEAD" not in remote_names
    assert "origin/diverged" in remote_names
    assert "origin/feature" in remote_names


def test_remote_branches_end_to_end_with_bare_origin(tmp_path: Path) -> None:
    origin_path = tmp_path / "origin.git"
    clone_path = tmp_path / "clone"
    origin = pygit2.init_repository(str(origin_path), bare=True)
    origin.free()
    cloned = pygit2.clone_repository(str(origin_path), str(clone_path))
    try:
        sig = _sig()
        (clone_path / "f.txt").write_text("x\n", encoding="utf-8")
        cloned.index.add("f.txt")
        cloned.index.write()
        tree = cloned.index.write_tree()
        cloned.create_commit("HEAD", sig, sig, "init", tree, [])
        branch = cloned.head.shorthand
        push(cloned, "origin", f"refs/heads/{branch}:refs/heads/from-upstream")
    finally:
        cloned.free()

    mgr = RepositoryManager(str(clone_path))
    try:
        fetch(mgr, "origin")
        vm = BranchPanelViewModel()
        vm.set_repository(mgr)
        remote_names = {b.name for b in vm.remote_branches()}
        local_names = {b.name for b in vm.local_branches()}
        assert "origin/from-upstream" in remote_names
        assert not any(n.startswith("origin/") for n in local_names)
    finally:
        mgr.close()


# ----- tags, stashes, remotes, head states --------------------------------


def test_tags_stashes_and_remotes_populated(committed_repo: RepositoryManager) -> None:
    repo = committed_repo.repo
    sig = _sig()
    obj = repo.revparse_single("HEAD").peel(pygit2.Commit)
    repo.create_tag("v1.0", obj.id, pygit2.GIT_OBJECT_COMMIT, sig, "release 1.0")
    repo.create_reference("refs/tags/v1.0-light", obj.id, force=True)

    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("wip line\n", encoding="utf-8")
    stash_push(committed_repo, "WIP for test")
    add_remote(committed_repo, "origin", "https://example.com/origin.git")

    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo)

    tag_map = {t.name: t for t in vm.tags()}
    assert isinstance(tag_map["v1.0"], TagInfo)
    assert tag_map["v1.0"].is_annotated is True
    assert tag_map["v1.0-light"].is_annotated is False

    stashes = vm.stash_list()
    assert len(stashes) == 1
    assert isinstance(stashes[0], StashInfo)
    assert "WIP for test" in stashes[0].message

    remotes = vm.remotes()
    assert len(remotes) == 1
    assert isinstance(remotes[0], RemoteInfo)
    assert remotes[0].name == "origin"
    assert remotes[0].url == "https://example.com/origin.git"

    assert vm.get_remote_for_branch("main") is None
    assert vm.get_remote_for_branch("origin/main") == "origin"
    assert vm.get_remote_for_branch("fork/feature") == "fork"


def test_current_branch_name_is_none_on_unborn(tmp_git_repo: Path) -> None:
    unborn = RepositoryManager(str(tmp_git_repo))
    try:
        vm = BranchPanelViewModel()
        vm.set_repository(unborn)
        assert vm.current_branch_name() is None
    finally:
        unborn.close()


def test_current_branch_name_is_none_on_detached(
    committed_repo: RepositoryManager,
) -> None:
    parent_sha = committed_repo.head_commit.parents[0]
    checkout_commit(committed_repo, parent_sha)
    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo)
    assert vm.current_branch_name() is None
    assert not any(b.is_head for b in vm.local_branches())


def test_refresh_picks_up_newly_created_branch(
    committed_repo: RepositoryManager,
) -> None:
    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo)
    assert not any(b.name == "fresh" for b in vm.local_branches())

    create_branch(committed_repo, "fresh", target_sha=committed_repo.head_commit.sha)
    events = 0

    def _bump() -> None:
        nonlocal events
        events += 1

    vm.references_changed.connect(_bump)
    vm.refresh()
    assert events == 1
    assert any(b.name == "fresh" for b in vm.local_branches())


# ----- background worker compute + apply -----------------------------------


def test_compute_and_apply_branch_data_via_threaded_runner(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    repo_path = committed_repo.path
    create_branch(committed_repo, "topic", target_sha=committed_repo.head_commit.sha)
    add_remote(committed_repo, "upstream", "https://example.com/upstream.git")

    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo, refresh=False)

    done = threading.Event()
    vm.references_changed.connect(done.set)

    def _worker() -> dict:
        worker_repo = RepositoryManager(repo_path)
        try:
            return BranchPanelViewModel._compute_branch_data(worker_repo)
        finally:
            worker_repo.close()

    with ThreadedTaskRunner() as runner:
        runner.submit_read(_worker, on_success=vm.apply_branch_data)
        assert done.wait(timeout=5.0)

    assert {b.name for b in vm.local_branches()} == {"main", "topic"}
    assert {r.name for r in vm.remotes()} == {"upstream"}
    assert vm.current_branch_name() == "main"


# ----- error path ----------------------------------------------------------


def test_refresh_surfaces_git_error_and_clears_state(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = BranchPanelViewModel()
    vm.set_repository(committed_repo)
    assert vm.local_branches()

    errors: list[str] = []
    refreshed: list[bool] = []
    vm.error_occurred.connect(errors.append)
    vm.references_changed.connect(lambda: refreshed.append(True))

    def _boom(_self: RepositoryManager) -> list[BranchInfo]:
        raise GitError("simulated ref read error")

    monkeypatch.setattr(RepositoryManager, "branches", property(_boom))
    vm.refresh()

    assert errors == ["simulated ref read error"]
    assert refreshed == [True]
    assert vm.local_branches() == []
    assert vm.remote_branches() == []
    assert vm.current_branch_name() is None
