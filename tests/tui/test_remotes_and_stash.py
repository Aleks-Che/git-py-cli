"""Headless Textual TUI tests for remotes, push/fetch, clone via RepoModal, and stash flows."""
from __future__ import annotations

from pathlib import Path

import pygit2
import pytest
from textual.widgets import Button, Input, OptionList, Tree
from textual.widgets.tree import TreeNode

from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.modals.action_menu import ActionMenuModal
from git_py_cli.tui.modals.confirm_modal import ConfirmModal
from git_py_cli.tui.modals.input_modal import InputModal
from git_py_cli.tui.modals.remote_modal import RemoteModal
from git_py_cli.tui.modals.repo_modal import RepoModal
from git_py_cli.tui.widgets.references_panel import RefSelection


def _create_bare_remote(path: Path) -> Path:
    repo = pygit2.init_repository(str(path), bare=True, initial_head="main")
    repo.free()
    return path


def _find_ref_node(tree: Tree, kind: str, name: str) -> TreeNode | None:
    def _walk(node: TreeNode) -> TreeNode | None:
        if isinstance(node.data, RefSelection):
            if node.data.kind == kind and node.data.name == name:
                return node
        for child in node.children:
            hit = _walk(child)
            if hit is not None:
                return hit
        return None

    return _walk(tree.root)


@pytest.mark.asyncio
async def test_add_remote_push_fetch_and_clone_repo(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    bare_dir = _create_bare_remote(tmp_path / "bare.git")
    clone_dir = tmp_path / "cloned"
    local_head_sha = committed_repo.head_commit.sha
    committed_repo.release_handles()

    app = GitPyCliApp(
        repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # Press 'R' -> RemoteModal -> add "origin" pointing to bare.git
        await pilot.press("R")
        await pilot.pause()
        assert isinstance(app.screen, RemoteModal)
        app.screen.query_one("#remote-name-input", Input).value = "origin"
        app.screen.query_one("#remote-url-input", Input).value = str(bare_dir)
        await pilot.click("#remote-add-btn")
        await pilot.pause()

        assert not isinstance(app.screen, RemoteModal)
        remotes = app.vm.list_remotes()
        assert any(r.name == "origin" and r.url == str(bare_dir) for r in remotes)
        tree = app.query_one("#references-tree", Tree)
        assert _find_ref_node(tree, "remote", "origin") is not None

        # Press 'P' (Push) and 'f' (Fetch) -> bare repo receives main branch
        await pilot.press("P")
        await pilot.pause()

        bare_repo = pygit2.Repository(str(bare_dir))
        try:
            assert "refs/heads/main" in bare_repo.references
            assert str(bare_repo.references["refs/heads/main"].target) == local_head_sha
        finally:
            bare_repo.free()

        await pilot.press("f")
        await pilot.pause()
        local_repo = pygit2.Repository(str(repo_dir))
        try:
            assert "refs/remotes/origin/main" in local_repo.references
            assert str(local_repo.references["refs/remotes/origin/main"].target) == local_head_sha
        finally:
            local_repo.free()

        # Press 'o' -> RepoModal -> Clone bare.git into tmp_path / "cloned"
        await pilot.press("o")
        await pilot.pause()
        assert isinstance(app.screen, RepoModal)
        app.screen.query_one("#clone-url-input", Input).value = str(bare_dir)
        app.screen.query_one("#clone-dest-input", Input).value = str(clone_dir)
        await pilot.click("#repo-clone-btn")
        await pilot.pause()

        assert not isinstance(app.screen, RepoModal)
        mgr = app.vm.repository_manager()
        assert mgr is not None and mgr.path is not None
        assert Path(mgr.path).resolve() == clone_dir.resolve()
        assert (clone_dir / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
        assert mgr.head_commit.sha == local_head_sha


@pytest.mark.asyncio
async def test_stash_push_and_pop_via_hotkeys(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    app = GitPyCliApp(
        repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # Modify tracked hello.txt
        hello = repo_dir / "hello.txt"
        hello.write_text("modified for stash\n", encoding="utf-8")
        app.vm.refresh_state()
        await pilot.pause()
        assert any(c.path == "hello.txt" for c in app.vm.commit_panel_view_model().unstaged_files())

        # Press 's' -> ActionMenuModal -> choose tracked stash -> InputModal -> submit message
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen, ActionMenuModal)
        menu = app.screen.query_one("#action-menu-list", OptionList)
        menu.highlighted = menu.get_option_index("stash_tracked")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, InputModal)
        app.screen.query_one("#input-field-0", Input).value = "wip stash msg"
        await pilot.click("#submit-btn")
        await pilot.pause()

        assert not isinstance(app.screen, InputModal)
        stashes = app.vm.branch_panel_view_model().stash_list()
        assert len(stashes) == 1
        assert "wip stash msg" in stashes[0].message
        tree = app.query_one("#references-tree", Tree)
        assert _find_ref_node(tree, "stash", "stash@{0}") is not None
        assert app.vm.commit_panel_view_model().unstaged_files() == []
        assert hello.read_text(encoding="utf-8") == "hello, world\n"

        # Press 'S' (Stash Pop) -> stash removed and modification restored
        await pilot.press("S")
        await pilot.pause()

        assert app.vm.branch_panel_view_model().stash_list() == []
        assert _find_ref_node(tree, "stash", "stash@{0}") is None
        assert hello.read_text(encoding="utf-8") == "modified for stash\n"
        assert any(c.path == "hello.txt" for c in app.vm.commit_panel_view_model().unstaged_files())


@pytest.mark.asyncio
async def test_remote_modal_remove_flow_with_confirm_modal(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    bare_dir = _create_bare_remote(tmp_path / "bare.git")
    app = GitPyCliApp(
        repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        app.vm.add_remote("origin", str(bare_dir))
        await pilot.pause()
        assert any(r.name == "origin" for r in app.vm.list_remotes())

        # Open RemoteModal -> click Remove Selected -> ConfirmModal defaults to Cancel
        await pilot.press("R")
        await pilot.pause()
        assert isinstance(app.screen, RemoteModal)
        remove_btn = app.screen.query_one("#remote-remove-btn", Button)
        assert not remove_btn.disabled
        await pilot.click("#remote-remove-btn")
        await pilot.pause()

        assert isinstance(app.screen, ConfirmModal)
        assert app.focused is app.screen.query_one("#cancel-btn", Button)
        await pilot.press("enter")
        await pilot.pause()

        # Cancelled safely -> remote still present
        assert not isinstance(app.screen, ConfirmModal)
        assert any(r.name == "origin" for r in app.vm.list_remotes())

        # Open RemoteModal again -> Remove Selected -> Confirm -> remote deleted
        await pilot.press("R")
        await pilot.pause()
        assert isinstance(app.screen, RemoteModal)
        await pilot.click("#remote-remove-btn")
        await pilot.pause()

        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-btn")
        await pilot.pause()

        assert app.vm.list_remotes() == []
        tree = app.query_one("#references-tree", Tree)
        assert _find_ref_node(tree, "remote", "origin") is None
