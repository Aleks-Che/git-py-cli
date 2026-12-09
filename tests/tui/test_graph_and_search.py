"""Headless Textual tests for commit graph, details (no diff), search, pagination, and perf."""
from __future__ import annotations

import time
from pathlib import Path

import pygit2
import pytest
from textual.containers import Horizontal
from textual.widgets import ContentSwitcher, Input, Label, OptionList, Static

from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.widgets.commit_detail_panel import CommitDetailPanel
from git_py_cli.tui.widgets.graph_panel import GraphPanel
from git_py_cli.utils.config import save_config

_UNICODE_GRAPH_CHARS = frozenset("◉●○◆│─╭╮╰╯├┤┴┼")


def _build_linear_repo(
    repo_dir: Path,
    messages: list[str],
    *,
    write_files: bool = False,
) -> list[str]:
    """Create a repo with sequential commits for *messages*; return SHAs oldest->newest."""
    repo = pygit2.init_repository(str(repo_dir), initial_head="main")
    shas: list[str] = []
    base_ts = int(time.time()) - len(messages) * 10
    try:
        repo.config["core.autocrlf"] = False
        parent: list[pygit2.Oid] = []
        for idx, msg in enumerate(messages):
            sig = pygit2.Signature("dev", "dev@example.com", base_ts + idx * 10, 0)
            if write_files:
                fname = f"file_{idx:03d}.txt"
                (repo_dir / fname).write_text(f"content {idx}\n", encoding="utf-8")
                repo.index.add(fname)
                repo.index.write()
                tree_oid = repo.index.write_tree()
            else:
                blob_oid = repo.create_blob(f"commit {idx}\n".encode())
                builder = repo.TreeBuilder()
                builder.insert("data.txt", blob_oid, pygit2.GIT_FILEMODE_BLOB)
                tree_oid = builder.write()
            oid = repo.create_commit("refs/heads/main", sig, sig, msg, tree_oid, parent)
            parent = [oid]
            shas.append(str(oid))
        # Ensure HEAD tree matches working tree if we skipped disk writes so worktree is clean.
        if not write_files and parent:
            repo.checkout_head(strategy=pygit2.GIT_CHECKOUT_FORCE)
    finally:
        repo.free()
    return shas


@pytest.mark.asyncio
async def test_graph_renders_unicode_and_ascii_modes(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.json"

    # Unicode mode (default)
    app_unicode = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        ascii_graph=False,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app_unicode.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        graph_list = app_unicode.query_one("#graph-list", OptionList)
        assert graph_list.option_count == 2

        row0 = str(graph_list.get_option_at_index(0).prompt)
        row1 = str(graph_list.get_option_at_index(1).prompt)
        assert "◉" in row0
        assert "[main]" in row0
        assert "greet the world" in row0
        assert "●" in row1
        assert "init: hello" in row1

    # ASCII fallback mode (--ascii)
    app_ascii = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        ascii_graph=True,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app_ascii.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        graph_list = app_ascii.query_one("#graph-list", OptionList)
        assert graph_list.option_count == 2

        row0 = str(graph_list.get_option_at_index(0).prompt)
        row1 = str(graph_list.get_option_at_index(1).prompt)
        assert "@" in row0
        assert "[main]" in row0
        assert "greet the world" in row0
        assert "*" in row1
        assert "init: hello" in row1

        for row_text in (row0, row1):
            assert not any(ch in _UNICODE_GRAPH_CHARS for ch in row_text)


@pytest.mark.asyncio
async def test_commit_detail_panel_shows_metadata_files_no_diff_and_back_to_wip(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    head_commit = committed_repo.get_commit("HEAD")
    parent_commit = committed_repo.get_commit(head_commit.parents[0])

    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        right_pane = app.query_one("#right-pane", ContentSwitcher)

        # Return to status-panel first (if initial graph load auto-highlighted HEAD),
        # then verify both activating (Enter) and highlighting (j) switch to commit-detail-panel.
        if right_pane.current == "commit-detail-panel":
            await pilot.click("#back-to-wip-btn")
            await pilot.pause()
        assert right_pane.current == "status-panel"

        # Focus graph and activate highlighted row 0 (HEAD) -> switches to CommitDetailPanel.
        await pilot.click("#graph-list")
        await pilot.pause()
        assert app.focused is not None and app.focused.id == "graph-list"
        await pilot.press("enter")
        await pilot.pause()
        assert right_pane.current == "commit-detail-panel"

        meta_text = str(app.query_one("#commit-detail-meta", Static).content)
        assert head_commit.short_sha in meta_text
        assert head_commit.sha[:12] in meta_text
        assert "tester <tester@example.com>" in meta_text
        assert "greet the world" in meta_text

        files_header = str(app.query_one("#commit-files-header", Label).content)
        assert files_header == "Changed Files (1)"
        files_list = app.query_one("#commit-detail-files", OptionList)
        assert files_list.option_count == 1
        assert "hello.txt" in str(files_list.get_option_at_index(0).prompt)

        # Return to status-panel and verify highlighting row 1 via `j` switches right pane again.
        await pilot.click("#back-to-wip-btn")
        await pilot.pause()
        assert right_pane.current == "status-panel"

        await pilot.click("#graph-list")
        await pilot.pause()
        await pilot.press("j")
        await pilot.pause()
        assert right_pane.current == "commit-detail-panel"

        meta_parent = str(app.query_one("#commit-detail-meta", Static).content)
        assert parent_commit.short_sha in meta_parent
        assert "tester <tester@example.com>" in meta_parent
        assert "init: hello" in meta_parent
        assert files_list.option_count == 1
        assert "hello.txt" in str(files_list.get_option_at_index(0).prompt)

        # Strictly verify there is NO diff widget or patch/hunk text anywhere in the DOM.
        for widget in app.screen.walk_children():
            cls_name = type(widget).__name__.lower()
            widget_id = (widget.id or "").lower()
            assert "diff" not in cls_name, f"Unexpected diff widget class: {cls_name}"
            assert "patch" not in cls_name, f"Unexpected patch widget class: {cls_name}"
            assert "diff" not in widget_id, f"Unexpected diff widget id: {widget_id}"
            assert "patch" not in widget_id, f"Unexpected patch widget id: {widget_id}"

        detail_panel = app.query_one("#commit-detail-panel", CommitDetailPanel)
        collected_texts: list[str] = []
        for widget in detail_panel.walk_children():
            if isinstance(widget, Static):
                collected_texts.append(str(widget.content))
            elif isinstance(widget, OptionList):
                for idx in range(widget.option_count):
                    collected_texts.append(str(widget.get_option_at_index(idx).prompt))
        full_detail_text = "\n".join(collected_texts)
        for forbidden in ("@@", "diff --git", "+++ ", "--- "):
            assert forbidden not in full_detail_text

        # Clicking #back-to-wip-btn returns #right-pane to status-panel.
        await pilot.click("#back-to-wip-btn")
        await pilot.pause()
        assert right_pane.current == "status-panel"


@pytest.mark.asyncio
async def test_graph_search_cycle_and_escape(tmp_path: Path) -> None:
    repo_dir = tmp_path / "search_repo"
    shas = _build_linear_repo(
        repo_dir,
        [
            "feat: alpha module",
            "fix: bug one",
            "feat: beta module",
            "docs: update readme",
        ],
    )
    alpha_sha, _fix_sha, beta_sha, _docs_sha = shas

    app = GitPyCliApp(
        repo_path=repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        graph_panel = app.query_one("#graph-panel", GraphPanel)
        search_bar = app.query_one("#graph-search-bar", Horizontal)
        search_input = app.query_one("#graph-search-input", Input)
        search_status = app.query_one("#graph-search-status", Static)

        assert search_bar.has_class("hidden")

        # Open search bar with `/`
        await pilot.press("/")
        await pilot.pause()
        assert not search_bar.has_class("hidden")
        assert app.focused is search_input

        # Submit search query matching 2 commits
        search_input.value = "feat:"
        await pilot.press("enter")
        await pilot.pause()

        assert str(search_status.content) == "1/2"
        assert graph_panel.current_sha() == beta_sha
        assert app.focused is not None and app.focused.id == "graph-list"

        # Cycle forward (`n`) -> 2/2 -> wraps to 1/2
        await pilot.press("n")
        await pilot.pause()
        assert str(search_status.content) == "2/2"
        assert graph_panel.current_sha() == alpha_sha

        await pilot.press("n")
        await pilot.pause()
        assert str(search_status.content) == "1/2"
        assert graph_panel.current_sha() == beta_sha

        # Cycle backward (`N`) -> wraps to 2/2
        await pilot.press("N")
        await pilot.pause()
        assert str(search_status.content) == "2/2"
        assert graph_panel.current_sha() == alpha_sha

        # Query with zero matches shows "0 matches"
        await pilot.press("/")
        await pilot.pause()
        search_input.value = "nonexistent-needle"
        await pilot.press("enter")
        await pilot.pause()
        assert str(search_status.content) == "0 matches"

        # Escape closes search bar, clears input and status
        await pilot.press("escape")
        await pilot.pause()
        assert search_bar.has_class("hidden")
        assert search_input.value == ""
        assert str(search_status.content) == ""


@pytest.mark.asyncio
async def test_graph_pagination_load_more_and_reveal_commit(tmp_path: Path) -> None:
    repo_dir = tmp_path / "paginated_repo"
    messages = [f"commit {i:02d}" for i in range(1, 13)]
    shas = _build_linear_repo(repo_dir, messages)
    oldest_sha = shas[0]  # "commit 01"

    cfg_path = tmp_path / "config.json"
    save_config(cfg_path, {"graph_history_limit": 5})

    app = GitPyCliApp(
        repo_path=repo_dir,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        graph_panel = app.query_one("#graph-panel", GraphPanel)
        graph_list = app.query_one("#graph-list", OptionList)
        footer = app.query_one("#graph-footer-status", Static)

        # Initial page has 5 of 12 commits; footer reports truncation.
        assert graph_list.option_count == 5
        assert app.vm.graph_view_model().truncated_count() == 7
        footer_text = str(footer.content)
        assert "Showing 5 of ~12 rows" in footer_text
        assert "press L to load more" in footer_text

        # Press `L` to load the next page (+5 -> 10 commits).
        await pilot.press("L")
        await pilot.pause()
        assert graph_list.option_count == 10
        assert app.vm.graph_view_model().truncated_count() == 2
        assert "Showing 10 of ~12 rows" in str(footer.content)

        # Search for oldest commit ("commit 01"), which is still outside the 10-commit window.
        await pilot.press("/")
        await pilot.pause()
        search_input = app.query_one("#graph-search-input", Input)
        search_input.value = "commit 01"
        await pilot.press("enter")
        await pilot.pause()

        # Reveal expanded history and jumped highlight to oldest_sha.
        assert graph_list.option_count == 12
        assert app.vm.graph_view_model().truncated_count() == 0
        assert graph_panel.current_sha() == oldest_sha
        highlighted_prompt = str(graph_list.get_option_at_index(graph_list.highlighted).prompt)
        assert "commit 01" in highlighted_prompt


@pytest.mark.asyncio
async def test_graph_performance_500_commits(tmp_path: Path) -> None:
    repo_dir = tmp_path / "perf_500_repo"
    messages = [f"perf commit #{i:03d}" for i in range(1, 501)]
    _build_linear_repo(repo_dir, messages)

    cfg_path = tmp_path / "config.json"

    t0 = time.perf_counter()
    app = GitPyCliApp(
        repo_path=repo_dir,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        open_elapsed = time.perf_counter() - t0

        graph_panel = app.query_one("#graph-panel", GraphPanel)
        graph_list = app.query_one("#graph-list", OptionList)
        assert graph_list.option_count == 500
        assert open_elapsed < 2.0, f"500-commit repo open+render took {open_elapsed:.3f}s (>= 2.0s)"

        gvm = app.vm.graph_view_model()
        rows = gvm.rows()
        t_render = time.perf_counter()
        graph_panel.update_graph(
            rows,
            head_sha=gvm.head_sha(),
            head_branch=gvm.head_branch(),
            truncated_count=gvm.truncated_count(),
        )
        render_elapsed = time.perf_counter() - t_render
        assert render_elapsed < 0.5, (
            f"GraphPanel.update_graph for 500 rows took {render_elapsed:.3f}s (>= 0.5s)"
        )
        # Drain queued OptionList.OptionHighlighted before teardown.
        await pilot.pause()
