"""Headless Textual TUI tests for ConflictBanner and safe Abort flows (no conflict editor)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from textual.widgets import Button, OptionList, Static, Tree
from textual.widgets.tree import TreeNode

from git_py_cli.core.operations import checkout_branch, commit_changes, create_branch
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.modals.action_menu import ActionMenuModal
from git_py_cli.tui.modals.confirm_modal import ConfirmModal
from git_py_cli.tui.widgets.conflict_banner import ConflictBanner
from git_py_cli.tui.widgets.references_panel import RefSelection


def _setup_conflicting_branches(repo: RepositoryManager) -> None:
    """Create diverging ``feature`` and ``main`` commits both editing ``hello.txt``."""
    repo_dir = Path(repo.path)
    create_branch(repo, "feature")
    checkout_branch(repo, "feature")
    (repo_dir / "hello.txt").write_text("feature version\n", encoding="utf-8")
    commit_changes(repo, "Feature edit to hello.txt")

    checkout_branch(repo, "main")
    (repo_dir / "hello.txt").write_text("main version\n", encoding="utf-8")
    commit_changes(repo, "Main edit to hello.txt")
    repo.release_handles()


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


def _banner_text(app: GitPyCliApp) -> str:
    return str(app.query_one("#conflict-banner-text", Static).render())


def _assert_no_conflict_editor_widgets(app: GitPyCliApp) -> None:
    forbidden_tokens = (
        "conflicteditor",
        "conflict_editor",
        "conflict-editor",
        "mergeeditor",
        "merge_editor",
        "merge-editor",
        "diffviewer",
        "diff_viewer",
        "diff-viewer",
    )
    for widget in app.query("*"):
        cls_name = type(widget).__name__.lower()
        widget_id = (widget.id or "").lower()
        for token in forbidden_tokens:
            assert token not in cls_name, f"Forbidden editor widget found: {type(widget).__name__}"
            assert token not in widget_id, f"Forbidden editor widget id found: {widget.id}"


@pytest.mark.asyncio
async def test_in_app_merge_conflict_banner_and_safe_abort_hotkey(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    _setup_conflicting_branches(committed_repo)
    repo_dir = Path(committed_repo.path)
    app = GitPyCliApp(
        repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        banner = app.query_one("#conflict-banner", ConflictBanner)
        assert banner.has_class("hidden")
        assert not banner.active

        # Pressing 'A' with no conflict active must not open ConfirmModal
        await pilot.press("A")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmModal)

        # Trigger merge of "feature" into "main" via ReferencesPanel menu
        await pilot.press("1")
        await pilot.pause()
        tree = app.query_one("#references-tree", Tree)
        feature_node = _find_ref_node(tree, "local_branch", "feature")
        assert feature_node is not None
        tree.move_cursor(feature_node)
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ActionMenuModal)
        menu = app.screen.query_one("#action-menu-list", OptionList)
        menu.highlighted = menu.get_option_index("merge")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        # ConflictBanner becomes visible and lists operation + conflicting path
        assert not banner.has_class("hidden")
        assert banner.active
        text = _banner_text(app)
        assert "merge" in text.lower()
        assert "hello.txt" in text
        abort_btn = app.query_one("#conflict-abort-btn", Button)
        assert not abort_btn.disabled
        _assert_no_conflict_editor_widgets(app)

        # Press 'A' -> ConfirmModal defaults focus to #cancel-btn -> Enter cancels safely
        await pilot.press("A")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        cancel_btn = app.screen.query_one("#cancel-btn", Button)
        assert app.focused is cancel_btn

        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmModal)
        assert not banner.has_class("hidden")
        assert banner.active
        assert app.vm.conflict_state() is not None

        # Press 'A' again -> click #confirm-btn -> conflict aborted & working tree clean
        await pilot.press("A")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-btn")
        await pilot.pause()

        assert not isinstance(app.screen, ConfirmModal)
        assert banner.has_class("hidden")
        assert not banner.active
        assert app.vm.conflict_state() is None
        cvm = app.vm.commit_panel_view_model()
        assert cvm.unstaged_files() == []
        assert cvm.staged_files_detailed() == []
        assert (repo_dir / "hello.txt").read_text(encoding="utf-8") == "main version\n"


@pytest.mark.asyncio
async def test_external_git_merge_conflict_detected_on_startup_and_aborted_via_button(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    _setup_conflicting_branches(committed_repo)
    repo_dir = Path(committed_repo.path)

    completed = subprocess.run(
        ["git", "-C", str(repo_dir), "merge", "feature"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0

    app = GitPyCliApp(
        repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        banner = app.query_one("#conflict-banner", ConflictBanner)
        assert not banner.has_class("hidden")
        assert banner.active
        text = _banner_text(app)
        assert "merge" in text.lower()
        assert "hello.txt" in text
        _assert_no_conflict_editor_widgets(app)

        # Click the banner's Abort button -> ConfirmModal -> Confirm
        await pilot.click("#conflict-abort-btn")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        assert app.focused is app.screen.query_one("#cancel-btn", Button)

        await pilot.click("#confirm-btn")
        await pilot.pause()

        assert banner.has_class("hidden")
        assert not banner.active
        assert app.vm.conflict_state() is None
        assert app.vm.commit_panel_view_model().unstaged_files() == []
        assert app.vm.commit_panel_view_model().staged_files_detailed() == []
        assert (repo_dir / "hello.txt").read_text(encoding="utf-8") == "main version\n"


@pytest.mark.asyncio
async def test_external_git_merge_conflict_detected_via_refresh_worktree(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    _setup_conflicting_branches(committed_repo)
    repo_dir = Path(committed_repo.path)
    app = GitPyCliApp(
        repo_dir,
        config_path=tmp_path / "config.json",
        sync_tasks=True,
        auto_discover=False,
    )

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        banner = app.query_one("#conflict-banner", ConflictBanner)
        assert banner.has_class("hidden")

        # Trigger external git merge while the app is already open
        completed = subprocess.run(
            ["git", "-C", str(repo_dir), "merge", "feature"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode != 0

        app.vm.refresh_worktree()
        await pilot.pause()

        assert not banner.has_class("hidden")
        assert banner.active
        text = _banner_text(app)
        assert "merge" in text.lower()
        assert "hello.txt" in text

        # Abort via ConflictBanner button
        await pilot.click("#conflict-abort-btn")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-btn")
        await pilot.pause()

        assert banner.has_class("hidden")
        assert not banner.active
        assert app.vm.conflict_state() is None
        assert (repo_dir / "hello.txt").read_text(encoding="utf-8") == "main version\n"
