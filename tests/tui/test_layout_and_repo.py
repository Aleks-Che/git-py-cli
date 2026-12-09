"""Headless Textual integration tests for layout, modals, repo switching, and shutdown."""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pygit2
import pytest
from textual.widgets import ContentSwitcher, Input, OptionList, Static, Tree

from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.modals.help_modal import HelpModal
from git_py_cli.tui.modals.repo_modal import RepoModal
from git_py_cli.tui.widgets.header_bar import HeaderBar
from git_py_cli.tui.widgets.references_panel import ReferencesPanel
from git_py_cli.utils.config import load_config


def _create_standalone_packed_repo(repo_dir: Path) -> None:
    """Create a 2-commit packed repository and close all setup libgit2 handles."""
    repo = pygit2.init_repository(str(repo_dir), initial_head="main")
    try:
        repo.config["core.autocrlf"] = False
        sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
        (repo_dir / "file.txt").write_text("v1\n", encoding="utf-8")
        repo.index.add("file.txt")
        repo.index.write()
        t1 = repo.index.write_tree()
        c1 = repo.create_commit("refs/heads/main", sig, sig, "first commit", t1, [])

        (repo_dir / "file.txt").write_text("v2\n", encoding="utf-8")
        repo.index.add("file.txt")
        repo.index.write()
        t2 = repo.index.write_tree()
        repo.create_commit("refs/heads/main", sig, sig, "second commit", t2, [c1])
    finally:
        repo.free()

    subprocess.run(
        ["git", "-C", str(repo_dir), "repack", "-ad"],
        check=True,
        capture_output=True,
        timeout=15,
    )


async def _wait_until(pilot, predicate, *, timeout: float = 5.0) -> None:
    """Poll *predicate* while pumping Textual events until it becomes truthy."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("Timed out waiting for async UI condition")
        await pilot.pause(0.05)


@pytest.mark.asyncio
async def test_startup_wide_and_narrow_responsive_layout(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.json"

    app_wide = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app_wide.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert not app_wide.screen.has_class("narrow")
        assert not app_wide.query_one("#references-panel", ReferencesPanel).has_class("hidden")
        assert not app_wide.query_one("#right-pane", ContentSwitcher).has_class("hidden")

        header_text = str(app_wide.query_one("#header-bar", HeaderBar).content)
        assert Path(committed_repo.path).name in header_text
        assert "main" in header_text
        assert app_wide.focused is not None
        assert app_wide.focused.id == "graph-list"

        # Dynamically shrinking below breakpoint adds `.narrow`; widening removes it.
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert app_wide.screen.has_class("narrow")

        await pilot.resize_terminal(140, 40)
        await pilot.pause()
        assert not app_wide.screen.has_class("narrow")

    app_narrow = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app_narrow.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app_narrow.screen.has_class("narrow")
        assert app_narrow.query_one("#graph-list", OptionList).option_count == 2


@pytest.mark.asyncio
async def test_panel_switching_and_toggling(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    # Create an unstaged file so focusing panel 3 targets #unstaged-list (not an Input).
    (Path(committed_repo.path) / "dirty.txt").write_text("dirty\n", encoding="utf-8")

    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        refs_panel = app.query_one("#references-panel", ReferencesPanel)
        right_pane = app.query_one("#right-pane", ContentSwitcher)

        assert app.focused is not None and app.focused.id == "graph-list"

        await pilot.press("1")
        assert app.focused is not None and app.focused.id == "references-tree"

        await pilot.press("2")
        assert app.focused is not None and app.focused.id == "graph-list"

        await pilot.press("3")
        assert app.focused is not None and app.focused.id == "unstaged-list"

        await pilot.press("2")
        assert app.focused is not None and app.focused.id == "graph-list"

        # Toggle left panel with `[`
        await pilot.press("[")
        assert refs_panel.has_class("hidden")
        await pilot.press("[")
        assert not refs_panel.has_class("hidden")

        # Focusing a hidden left panel via `1` unhides it.
        await pilot.press("[")
        assert refs_panel.has_class("hidden")
        await pilot.press("1")
        assert not refs_panel.has_class("hidden")
        assert app.focused is not None and app.focused.id == "references-tree"

        # Toggle right panel with `]`
        await pilot.press("]")
        assert right_pane.has_class("hidden")
        await pilot.press("]")
        assert not right_pane.has_class("hidden")

        # Focusing a hidden right panel via `3` unhides it.
        await pilot.press("]")
        assert right_pane.has_class("hidden")
        await pilot.press("3")
        assert not right_pane.has_class("hidden")
        assert app.focused is not None and app.focused.id == "unstaged-list"


@pytest.mark.asyncio
async def test_help_modal_opens_and_closes(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert not isinstance(app.screen, HelpModal)

        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, HelpModal)

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, HelpModal)


@pytest.mark.asyncio
async def test_repo_modal_init_open_and_recent_repos(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.json"
    new_repo_dir = tmp_path / "new_repo"

    app = GitPyCliApp(
        repo_path=None,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        header = app.query_one("#header-bar", HeaderBar)
        assert "No repository open" in str(header.content)

        # Open RepoModal (`o`) and initialize a new repository at tmp_path / "new_repo"
        await pilot.press("o")
        await pilot.pause()
        assert isinstance(app.screen, RepoModal)

        path_input = app.screen.query_one("#repo-path-input", Input)
        path_input.value = str(new_repo_dir)
        await pilot.click("#repo-init-btn")
        await pilot.pause()

        assert not isinstance(app.screen, RepoModal)
        assert (new_repo_dir / ".git").exists()
        mgr = app.vm.repository_manager()
        assert mgr is not None and mgr.path is not None
        assert Path(mgr.path).resolve() == new_repo_dir.resolve()
        assert "new_repo" in str(header.content)

        cfg_after_init = load_config(cfg_path)
        resolved_new = str(new_repo_dir.resolve())
        assert resolved_new in cfg_after_init["recent_repos"]
        assert cfg_after_init["active_repo"] == resolved_new

        # Open RepoModal again; recent list should appear and we open committed_repo.
        await pilot.press("o")
        await pilot.pause()
        assert isinstance(app.screen, RepoModal)

        recent_list = app.screen.query_one("#recent-repos-list", OptionList)
        recent_prompts = [
            str(recent_list.get_option_at_index(i).prompt)
            for i in range(recent_list.option_count)
        ]
        assert resolved_new in recent_prompts

        app.screen.query_one("#repo-path-input", Input).value = committed_repo.path
        await pilot.click("#repo-open-btn")
        await pilot.pause()

        assert not isinstance(app.screen, RepoModal)
        mgr = app.vm.repository_manager()
        assert mgr is not None and mgr.path is not None
        resolved_existing = str(Path(committed_repo.path).resolve())
        assert Path(mgr.path).resolve() == Path(resolved_existing)
        assert app.query_one("#graph-list", OptionList).option_count == 2

        cfg_after_open = load_config(cfg_path)
        assert cfg_after_open["recent_repos"][:2] == [resolved_existing, resolved_new]
        assert cfg_after_open["active_repo"] == resolved_existing


def _rmtree_readonly_aware(path: Path) -> None:
    """Remove *path* clearing Git's read-only object bit; still fails on open Windows handles."""
    def _on_error(func, target_path, _exc) -> None:
        os.chmod(target_path, stat.S_IWRITE)
        func(target_path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:
        shutil.rmtree(path, onerror=_on_error)


def _verify_packs_unlocked(repo_dir: Path) -> None:
    """Assert every packfile can be renamed (fails on Windows if libgit2 still holds handles)."""
    packs = list((repo_dir / ".git" / "objects" / "pack").glob("*.pack"))
    assert packs, "Expected at least one packfile after git repack -ad"
    for pack in packs:
        moved = pack.with_suffix(".pack.renamed")
        pack.rename(moved)
        moved.rename(pack)


@pytest.mark.asyncio
async def test_clean_exit_releases_windows_libgit2_handles(tmp_path: Path) -> None:
    repo_dir = tmp_path / "disposable_packed_repo"
    _create_standalone_packed_repo(repo_dir)

    app = GitPyCliApp(
        repo_path=repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        assert app.query_one("#graph-list", OptionList).option_count == 2
        # Highlight a commit to exercise detail loading as well.
        await pilot.press("j")
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()

    assert app.vm.repository_manager() is None
    # On Windows, any unreleased libgit2 packfile handle would fail rename/unlink with WinError 32.
    _verify_packs_unlocked(repo_dir)
    _rmtree_readonly_aware(repo_dir)
    assert not repo_dir.exists()


@pytest.mark.asyncio
async def test_threaded_runner_populates_graph_references_and_commit_detail(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    """Verify default threaded TaskRunner dispatches results via app.call_from_thread."""
    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=tmp_path / "config.json",
        sync_tasks=False,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        graph_list = app.query_one("#graph-list", OptionList)
        refs_tree = app.query_one("#references-tree", Tree)

        await _wait_until(
            pilot,
            lambda: (
                graph_list.option_count == 2
                and len(app.vm.branch_panel_view_model().local_branches()) >= 1
                and len(refs_tree.root.children) >= 1
            ),
        )

        # Verify graph rows and references tree were populated through call_from_thread.
        row0 = str(graph_list.get_option_at_index(0).prompt)
        row1 = str(graph_list.get_option_at_index(1).prompt)
        assert "greet the world" in row0
        assert "init: hello" in row1

        local_group = refs_tree.root.children[0]
        local_labels = [str(child.label) for child in local_group.children]
        assert any("main" in lbl for lbl in local_labels)

        header_text = str(app.query_one("#header-bar", HeaderBar).content)
        assert "main" in header_text

        # Move to second commit to trigger threaded commit-detail read via call_from_thread.
        await pilot.press("j")
        detail_meta = app.query_one("#commit-detail-meta", Static)
        detail_files = app.query_one("#commit-detail-files", OptionList)
        await _wait_until(
            pilot,
            lambda: "init: hello" in str(detail_meta.content) and detail_files.option_count == 1,
        )

        assert app.query_one("#right-pane", ContentSwitcher).current == "commit-detail-panel"
        assert "hello.txt" in str(detail_files.get_option_at_index(0).prompt)

        await pilot.press("q")
        await asyncio.sleep(0)
