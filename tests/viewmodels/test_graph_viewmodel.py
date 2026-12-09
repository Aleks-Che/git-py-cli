"""Unit tests for :class:`git_py_cli.viewmodels.graph_viewmodel.GraphViewModel`."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.graph_v2 import _pick_branch_color
from git_py_cli.core.operations import (
    checkout_branch,
    checkout_commit,
    commit_changes,
    create_branch,
    create_tag,
    stage_file,
    stash_push,
)
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.graph_renderer import render_graph_row
from git_py_cli.utils.config import save_config
from git_py_cli.utils.task_runner import ThreadedTaskRunner
from git_py_cli.viewmodels.graph_viewmodel import (
    DEFAULT_GRAPH_HISTORY_LIMIT,
    SEARCH_HISTORY_MAX_COUNT,
    WIP_MESSAGE,
    WIP_SHA,
    GraphViewModel,
)


def _make_linear_repo(path: Path, count: int) -> RepositoryManager:
    """Create a repository with *count* linear commits ``c0..c{count-1}`` on ``main``."""
    mgr = RepositoryManager(str(path))
    base_ts = int(time.time()) - count - 10
    parents: list[pygit2.Oid] = []
    for i in range(count):
        sig = pygit2.Signature("tester", "t@example.com", base_ts + i, 0)
        (path / "f.txt").write_text(f"{i}\n", encoding="utf-8")
        mgr.repo.index.add("f.txt")
        mgr.repo.index.write()
        tree = mgr.repo.index.write_tree()
        oid = mgr.repo.create_commit(
            "refs/heads/main", sig, sig, f"commit c{i}", tree, parents,
        )
        parents = [oid]
    return mgr


# ----- binding / refresh / row contract -----------------------------------


def test_refresh_without_repo_or_on_unborn_repo_emits_empty(tmp_git_repo: Path) -> None:
    vm = GraphViewModel()
    emitted: list[list[dict]] = []
    vm.graph_updated.connect(emitted.append)

    vm.refresh_graph()
    assert emitted == [[]]
    assert vm.rows() == []
    assert vm.head_sha() is None
    assert vm.head_branch() is None
    assert vm.truncated_count() == 0

    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        vm.set_repository(mgr)
        assert emitted[-1] == []
        assert vm.rows() == []
        assert vm.head_sha() is None
        assert vm.head_branch() is None
    finally:
        mgr.close()


def test_refresh_emits_rows_compatible_with_render_graph_row(
    committed_repo: RepositoryManager,
) -> None:
    head_sha = committed_repo.head_commit.sha
    create_tag(committed_repo, "v1.0", head_sha)

    vm = GraphViewModel(committed_repo)
    emitted: list[list[dict]] = []
    vm.graph_updated.connect(emitted.append)
    vm.refresh_graph()

    rows = emitted[-1]
    assert len(rows) == 2
    assert vm.rows() == rows
    assert vm.head_sha() == head_sha
    assert vm.head_branch() == "main"
    assert vm.can_revert_commit() is True

    required_keys = (
        "commit", "cells", "lane", "color_index", "branch_refs", "tags", "refs",
        "is_head", "kind", "sha", "short_sha", "subject", "author_name",
        "author_time", "parents", "row", "color",
    )
    for row in rows:
        for key in required_keys:
            assert key in row, f"missing key {key!r} in row"

    head_row = rows[0]
    assert head_row["is_head"] is True
    assert "HEAD" in head_row["refs"]
    assert "v1.0" in head_row["refs"]
    # On a checked-out branch, redundant "HEAD" is excluded from tags so badges show [main] [v1.0].
    assert head_row["tags"] == ["v1.0"]
    assert any(b["name"] == "main" and b["is_head"] for b in head_row["branch_refs"])
    assert rows[1]["sha"] in head_row["parents"]

    # Render through tui.graph_renderer in both Unicode and ASCII modes.
    for ascii_mode in (False, True):
        rendered_head = render_graph_row(
            head_row,
            head_sha=vm.head_sha(),
            head_branch=vm.head_branch(),
            ascii_mode=ascii_mode,
            graph_width_lanes=vm.max_lane() + 1,
        )
        assert "[main]" in rendered_head.plain
        assert "[v1.0]" in rendered_head.plain
        assert "[HEAD]" not in rendered_head.plain
        assert "greet the world" in rendered_head.plain
        if ascii_mode:
            assert rendered_head.plain.isascii()


def test_detached_head_metadata_and_renderer_badge(
    committed_repo: RepositoryManager,
) -> None:
    parent_sha = committed_repo.head_commit.parents[0]
    checkout_commit(committed_repo, parent_sha)

    vm = GraphViewModel()
    vm.set_repository(committed_repo)

    assert vm.head_sha() == parent_sha
    assert vm.head_branch() is None
    assert vm.can_revert_commit() is False

    detached_row = next(r for r in vm.rows() if r["sha"] == parent_sha)
    assert detached_row["is_head"] is True
    assert "HEAD" in detached_row["refs"]
    assert "HEAD" in detached_row["tags"]

    rendered = render_graph_row(
        detached_row,
        head_sha=vm.head_sha(),
        head_branch=vm.head_branch(),
    )
    assert "[HEAD]" in rendered.plain
    assert rendered.plain.startswith("◉ ")


def test_config_path_loads_graph_history_limit(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    save_config(cfg, {"graph_history_limit": 42})
    vm = GraphViewModel(config_path=cfg)
    assert vm.history_limit == 42

    missing_cfg = tmp_path / "does_not_exist.json"
    vm_default = GraphViewModel(config_path=missing_cfg)
    assert vm_default.history_limit == DEFAULT_GRAPH_HISTORY_LIMIT
    assert SEARCH_HISTORY_MAX_COUNT == 100_000


# ----- WIP, stash, and sibling worktree nodes ------------------------------


def test_wip_node_appears_when_dirty_and_absent_when_clean(
    committed_repo: RepositoryManager,
) -> None:
    vm = GraphViewModel()
    vm.set_repository(committed_repo)
    assert all(not r.get("is_uncommitted") for r in vm.rows())

    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("dirty\n", encoding="utf-8")
    vm.refresh_graph()
    rows = vm.rows()
    assert len(rows) == 3
    assert rows[0]["is_uncommitted"] is True
    assert rows[0]["sha"] == WIP_SHA
    assert rows[0]["subject"] == WIP_MESSAGE
    assert rows[0]["kind"] == "wip"
    assert rows[0]["parents"] == [rows[1]["sha"]]

    rendered_wip = render_graph_row(rows[0], head_sha=vm.head_sha(), head_branch=vm.head_branch())
    assert rendered_wip.plain.startswith("○ ")
    assert WIP_MESSAGE in rendered_wip.plain


def test_wip_node_on_unborn_head_with_untracked_file(tmp_git_repo: Path) -> None:
    (tmp_git_repo / "first.txt").write_text("hi\n", encoding="utf-8")
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        vm = GraphViewModel()
        vm.set_repository(mgr)
        rows = vm.rows()
        assert len(rows) == 1
        assert rows[0]["is_uncommitted"] is True
        assert rows[0]["sha"] == WIP_SHA
        assert rows[0]["parents"] == []
    finally:
        mgr.close()


def test_stash_and_wip_layout_order_and_lanes(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("first stash\n", encoding="utf-8")
    stash_push(committed_repo, "first stash")
    (root / "hello.txt").write_text("second stash\n", encoding="utf-8")
    stash_push(committed_repo, "second stash")
    (root / "hello.txt").write_text("live uncommitted\n", encoding="utf-8")

    vm = GraphViewModel()
    vm.set_repository(committed_repo)
    rows = vm.rows()

    wip_rows = [r for r in rows if r.get("is_uncommitted")]
    stash_rows = [r for r in rows if r.get("kind") == "stash"]
    assert len(wip_rows) == 1
    assert len(stash_rows) == 2
    assert "Stash @{0}" in stash_rows[0]["subject"]
    assert "Stash @{1}" in stash_rows[1]["subject"]

    wip = wip_rows[0]
    assert wip["lane"] == 0
    assert all(s["lane"] >= 1 for s in stash_rows)
    assert rows.index(wip) < rows.index(stash_rows[0])

    rendered_stash = render_graph_row(stash_rows[0], head_sha=vm.head_sha())
    assert "◆ " in rendered_stash.plain


def test_sibling_worktrees_exposed_and_dirty_sibling_synthesizes_wip(
    committed_repo: RepositoryManager,
    linked_worktree: RepositoryManager,
) -> None:
    vm = GraphViewModel()
    vm.set_repository(committed_repo)

    branch_wts = vm.branch_worktrees()
    assert "agents-ide/run/test-worktree" in branch_wts
    assert vm.other_worktrees() == []

    # Dirty the linked worktree and refresh the primary VM.
    assert linked_worktree.path is not None
    (Path(linked_worktree.path) / "sibling_change.txt").write_text("edit\n", encoding="utf-8")
    vm.refresh_graph()

    others = vm.other_worktrees()
    assert len(others) == 1
    assert others[0].branch == "agents-ide/run/test-worktree"
    assert others[0].count == 1
    assert vm.worktree_changes(others[0].node_id) == others[0]
    assert any(r["sha"] == others[0].node_id and r["kind"] == "wip" for r in vm.rows())


# ----- branch priority & branch color continuity workflow ------------------


def test_branch_priority_cache_classifies_head_ancestors_and_unrelated(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    root = Path(committed_repo.path)
    base_sha = committed_repo.head_commit.sha

    # Create an unrelated sibling branch from the parent commit.
    parent_sha = committed_repo.head_commit.parents[0]
    create_branch(committed_repo, "unrelated", target_sha=parent_sha)
    checkout_branch(committed_repo, "unrelated")
    (root / "u.txt").write_text("u\n", encoding="utf-8")
    stage_file(committed_repo, "u.txt")
    commit_changes(committed_repo, "unrelated commit", stage_all=False)

    # Create a topic branch ahead of main and check it out.
    checkout_branch(committed_repo, "main")
    create_branch(committed_repo, "topic", target_sha=base_sha)
    checkout_branch(committed_repo, "topic")
    (root / "t.txt").write_text("t\n", encoding="utf-8")
    stage_file(committed_repo, "t.txt")
    commit_changes(committed_repo, "topic commit", stage_all=False)

    # Add a remote-tracking ref at main's tip.
    committed_repo.repo.create_reference("refs/remotes/origin/main", base_sha, force=True)

    vm = GraphViewModel()
    vm.set_repository(committed_repo)

    assert vm.branch_priority_for("topic") == (0, "topic")
    assert vm.branch_priority_for("main") == (1, "main")
    assert vm.branch_priority_for("unrelated") == (3, "unrelated")
    assert vm.branch_priority_for("origin/main") == (3, "origin/main")
    assert vm.branch_priority_for("missing") == (3, "missing")
    assert vm.branch_priority_for("") == (3, "")


def test_branch_color_continuity_dev_redesign_workflow(tmp_git_repo: Path) -> None:
    """Full workflow: dev -> create redesign at dev tip -> new commits on dev keep dev's color."""
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "app.txt").write_text("v0\n", encoding="utf-8")
        stage_file(mgr, "app.txt")
        c_root = commit_changes(mgr, "root commit", stage_all=False)

        create_branch(mgr, "dev", target_sha=c_root.sha)
        checkout_branch(mgr, "dev")

        (tmp_git_repo / "app.txt").write_text("v1\n", encoding="utf-8")
        stage_file(mgr, "app.txt")
        c_base = commit_changes(mgr, "dev base", stage_all=False)

        # Branch redesign from dev tip, stay on dev, add new commits on dev.
        create_branch(mgr, "redesign", target_sha=c_base.sha)
        (tmp_git_repo / "app.txt").write_text("v2\n", encoding="utf-8")
        stage_file(mgr, "app.txt")
        c_prev = commit_changes(mgr, "dev previous", stage_all=False)

        (tmp_git_repo / "app.txt").write_text("v3\n", encoding="utf-8")
        stage_file(mgr, "app.txt")
        c_new = commit_changes(mgr, "dev newest", stage_all=False)

        vm = GraphViewModel()
        vm.set_repository(mgr)
        by_sha = {r["sha"]: r for r in vm.rows()}

        dev_color = _pick_branch_color("dev")
        # Both dev's newer commits and the shared ancestor labeled 'redesign' keep dev's color.
        for sha in (c_new.sha, c_prev.sha, c_base.sha):
            assert by_sha[sha]["color_index"] == dev_color

        # Switching HEAD to redesign must not recolor dev's continuing line either.
        checkout_branch(mgr, "redesign")
        vm.refresh_graph()
        by_sha_after = {r["sha"]: r for r in vm.rows()}
        for sha in (c_new.sha, c_prev.sha, c_base.sha):
            assert by_sha_after[sha]["color_index"] == dev_color
    finally:
        mgr.close()


# ----- selection, scroll, details, recently created ------------------------


def test_selection_scroll_details_and_recently_created(
    committed_repo: RepositoryManager,
) -> None:
    vm = GraphViewModel(committed_repo)
    selected: list[str] = []
    scrolled: list[str] = []
    recent: list[set[str]] = []
    vm.commit_selected.connect(selected.append)
    vm.scroll_to_commit_requested.connect(scrolled.append)
    vm.recently_created_changed.connect(recent.append)

    head_sha = committed_repo.head_commit.sha
    vm.select_commit(head_sha)
    vm.scroll_to_commit(head_sha)
    vm.scroll_to_commit("")  # ignored
    vm.update_recently_created({"feat/a"})

    assert selected == [head_sha]
    assert scrolled == [head_sha]
    assert recent == [{"feat/a"}]
    assert vm.recently_created() == {"feat/a"}

    info = vm.get_commit_details(head_sha)
    assert info is not None and info.sha == head_sha
    assert vm.get_commit_details("0" * 40) is None

    vm.set_repository(None)
    assert vm.get_commit_details(head_sha) is None


# ----- pagination (sync & ThreadedTaskRunner) ------------------------------


def test_load_more_commits_sync_pagination_and_reset(tmp_git_repo: Path) -> None:
    mgr = _make_linear_repo(tmp_git_repo, 25)
    try:
        vm = GraphViewModel(history_limit=10)
        vm.set_repository(mgr)
        assert len(vm.rows()) == 10
        assert vm.truncated_count() == 15

        loading: list[bool] = []
        vm.history_loading_changed.connect(loading.append)

        vm.load_more_commits()
        assert vm.history_limit == 20
        assert len(vm.rows()) == 20
        assert vm.truncated_count() == 5
        assert loading == [True, False]

        vm.load_more_commits()
        assert vm.history_limit == 30
        assert len(vm.rows()) == 25
        assert vm.truncated_count() == 0
        assert loading == [True, False, True, False]

        # Already drained -> no-op.
        vm.load_more_commits()
        assert vm.history_limit == 30
        assert loading == [True, False, True, False]

        # Rebinding resets window back to page size.
        vm.set_repository(mgr)
        assert vm.history_limit == 10
        assert vm.truncated_count() == 15
    finally:
        mgr.close()


def test_load_more_commits_threaded_reentrancy_and_completion(tmp_git_repo: Path) -> None:
    mgr = _make_linear_repo(tmp_git_repo, 40)
    try:
        with ThreadedTaskRunner() as runner:
            vm = GraphViewModel(history_limit=10, task_runner=runner)
            vm.set_repository(mgr)
            assert vm.truncated_count() == 30

            loading_done = threading.Event()
            loading_states: list[bool] = []

            def _on_loading(state: bool) -> None:
                loading_states.append(state)
                if not state:
                    loading_done.set()

            vm.history_loading_changed.connect(_on_loading)

            vm.load_more_commits()
            assert vm.history_limit == 20
            # Re-entrant call while in flight must be ignored.
            vm.load_more_commits()
            assert vm.history_limit == 20

            assert loading_done.wait(timeout=5.0)
            assert len(vm.rows()) == 20
            assert vm.truncated_count() == 20
            assert loading_states == [True, False]
    finally:
        mgr.close()


def test_stale_load_generation_drops_async_load_more_after_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a_path = tmp_path / "repo_a"
    repo_b_path = tmp_path / "repo_b"
    pygit2.init_repository(str(repo_a_path), initial_head="main").free()
    pygit2.init_repository(str(repo_b_path), initial_head="main").free()
    mgr_a = _make_linear_repo(repo_a_path, 25)
    mgr_b = _make_linear_repo(repo_b_path, 3)

    worker_started = threading.Event()
    release_worker = threading.Event()
    real_compute = GraphViewModel._compute_graph_data

    def _slow_compute(repo: RepositoryManager, *args, **kwargs):
        if repo.path and Path(repo.path).resolve() == repo_a_path.resolve() and (
            kwargs.get("history_limit", 0) > 10
        ):
            worker_started.set()
            release_worker.wait(timeout=5.0)
        return real_compute(repo, *args, **kwargs)

    try:
        with ThreadedTaskRunner() as runner:
            vm = GraphViewModel(history_limit=10, task_runner=runner)
            vm.set_repository(mgr_a)
            monkeypatch.setattr(GraphViewModel, "_compute_graph_data", staticmethod(_slow_compute))

            vm.load_more_commits()
            assert worker_started.wait(timeout=5.0)

            emissions: list[int] = []
            vm.graph_updated.connect(lambda rows: emissions.append(len(rows)))

            # Rebind while the page-load worker for repo_a is still blocked.
            vm.set_repository(mgr_b)
            assert emissions == [3]
            assert vm.truncated_count() == 0
            assert vm.history_limit == 10
            assert not vm._load_more_in_flight  # noqa: SLF001

            release_worker.set()
        # Runner shutdown waits for the stale worker to finish and deliver.
        assert emissions == [3]
        assert len(vm.rows()) == 3
        assert vm.truncated_count() == 0
    finally:
        release_worker.set()
        mgr_a.close()
        mgr_b.close()


# ----- search & reveal beyond history_limit --------------------------------


def test_search_and_reveal_commit_beyond_history_limit_sync_and_threaded(
    tmp_git_repo: Path,
) -> None:
    mgr = _make_linear_repo(tmp_git_repo, 25)
    try:
        oldest = mgr.get_all_history(max_count=100)[-1]

        # 1. Synchronous (default SyncTaskRunner)
        vm = GraphViewModel(history_limit=5)
        vm.set_repository(mgr)
        assert len(vm.rows()) == 5
        assert all(r["sha"] != oldest.sha for r in vm.rows())

        search_events: list[list[str]] = []
        vm.search_results_changed.connect(search_events.append)
        matches = vm.search_commits("commit c0")
        assert oldest.sha in matches
        assert search_events[-1] == matches

        # Case-insensitive SHA & author search, plus empty query reset.
        assert oldest.sha in vm.search_commits(oldest.sha[:8].upper())
        assert len(vm.search_commits("TESTER")) == 25
        assert vm.search_commits("") == []
        assert vm.search_commits("   ") == []

        revealed: list[str] = []
        scrolled: list[str] = []
        vm.commit_revealed.connect(revealed.append)
        vm.scroll_to_commit_requested.connect(scrolled.append)

        vm.reveal_commit(oldest.sha)
        assert revealed == [oldest.sha]
        assert scrolled == [oldest.sha]
        assert vm.navigation_tip == oldest.sha
        assert vm.history_limit >= 25
        assert any(r["sha"] == oldest.sha for r in vm.rows())

        # 2. ThreadedTaskRunner
        with ThreadedTaskRunner() as runner:
            vm_async = GraphViewModel(history_limit=5, task_runner=runner)
            vm_async.set_repository(mgr)
            assert all(r["sha"] != oldest.sha for r in vm_async.rows())

            reveal_done = threading.Event()
            async_revealed: list[str] = []

            def _on_revealed(sha: str) -> None:
                async_revealed.append(sha)
                reveal_done.set()

            vm_async.commit_revealed.connect(_on_revealed)
            vm_async.reveal_commit(oldest.sha[:10])
            assert reveal_done.wait(timeout=5.0)
            assert async_revealed == [oldest.sha]
            assert any(r["sha"] == oldest.sha for r in vm_async.rows())
    finally:
        mgr.close()


def test_reveal_unknown_commit_emits_error_and_clears_loading(
    committed_repo: RepositoryManager,
) -> None:
    vm = GraphViewModel()
    vm.set_repository(committed_repo)

    errors: list[str] = []
    loading: list[bool] = []
    vm.error_occurred.connect(errors.append)
    vm.history_loading_changed.connect(loading.append)

    vm.reveal_commit("0" * 40)
    assert len(errors) == 1
    assert loading == [True, False]
    assert not vm._reveal_in_flight  # noqa: SLF001


def test_reveal_pins_detached_unreachable_commit_across_refresh(
    committed_repo: RepositoryManager,
) -> None:
    """Revealing an unreachable commit pins it as ``navigation_tip`` so refresh keeps it visible."""
    sig = pygit2.Signature("tester", "t@example.com", int(time.time()), 0)
    tree = committed_repo.repo.head.peel(pygit2.Commit).tree.id
    orphan_oid = committed_repo.repo.create_commit(
        None, sig, sig, "orphaned commit", tree, [committed_repo.repo.head.target],
    )
    orphan_sha = str(orphan_oid)

    vm = GraphViewModel()
    vm.set_repository(committed_repo)
    assert all(r["sha"] != orphan_sha for r in vm.rows())

    vm.reveal_commit(orphan_sha)
    assert vm.navigation_tip == orphan_sha
    assert any(r["sha"] == orphan_sha for r in vm.rows())

    # Subsequent refresh retains the pinned navigation_tip until rebind.
    vm.refresh_graph()
    assert any(r["sha"] == orphan_sha for r in vm.rows())


def test_stale_load_generation_drops_async_reveal_after_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a_path = tmp_path / "rev_a"
    repo_b_path = tmp_path / "rev_b"
    pygit2.init_repository(str(repo_a_path), initial_head="main").free()
    pygit2.init_repository(str(repo_b_path), initial_head="main").free()
    mgr_a = _make_linear_repo(repo_a_path, 20)
    mgr_b = _make_linear_repo(repo_b_path, 2)
    oldest_a = mgr_a.get_all_history(max_count=100)[-1].sha

    worker_started = threading.Event()
    release_worker = threading.Event()
    real_compute = GraphViewModel._compute_graph_data

    def _slow_compute(repo: RepositoryManager, *args, **kwargs):
        if kwargs.get("navigation_tip") == oldest_a:
            worker_started.set()
            release_worker.wait(timeout=5.0)
        return real_compute(repo, *args, **kwargs)

    try:
        with ThreadedTaskRunner() as runner:
            vm = GraphViewModel(history_limit=5, task_runner=runner)
            vm.set_repository(mgr_a)
            monkeypatch.setattr(GraphViewModel, "_compute_graph_data", staticmethod(_slow_compute))

            revealed: list[str] = []
            vm.commit_revealed.connect(revealed.append)

            vm.reveal_commit(oldest_a)
            assert worker_started.wait(timeout=5.0)

            vm.set_repository(mgr_b)
            assert len(vm.rows()) == 2
            assert vm.navigation_tip is None
            assert not vm._reveal_in_flight  # noqa: SLF001

            release_worker.set()
        assert revealed == []
        assert len(vm.rows()) == 2
    finally:
        release_worker.set()
        mgr_a.close()
        mgr_b.close()


def test_apply_graph_data_handles_error_payload() -> None:
    vm = GraphViewModel()
    errors: list[str] = []
    updates: list[list[dict]] = []
    vm.error_occurred.connect(errors.append)
    vm.graph_updated.connect(updates.append)

    vm.apply_graph_data({"error": "worker exploded"})
    assert errors == ["worker exploded"]
    assert updates == []


# ----- error resilience ----------------------------------------------------


def test_refresh_handles_corrupt_history_and_stash_list_failure(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = GraphViewModel(committed_repo)
    errors: list[str] = []
    updates: list[list[dict]] = []
    vm.error_occurred.connect(errors.append)
    vm.graph_updated.connect(updates.append)

    # Stash failure emits warning but still builds the rest of the graph.
    def _stash_boom(_self: RepositoryManager) -> list:
        raise GitError("simulated stash failure")

    monkeypatch.setattr(RepositoryManager, "stash_list", property(_stash_boom))
    vm.refresh_graph()
    assert errors == ["Stash list failed: simulated stash failure"]
    assert len(updates) == 1
    assert len(updates[0]) == 2

    # Fatal history failure emits error without crashing.
    def _history_boom(*_args, **_kwargs):
        raise GitError("simulated history failure")

    monkeypatch.setattr(committed_repo, "get_all_history", _history_boom)
    vm.refresh_graph()
    assert "simulated history failure" in errors[-1]
