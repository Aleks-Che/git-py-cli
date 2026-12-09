"""Headless Textual integration tests for WIP status, staging, commit, undo/redo, and file menu."""
from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Button, Input, Label, OptionList, TextArea

from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.modals.action_menu import ActionMenuModal
from git_py_cli.tui.modals.confirm_modal import ConfirmModal
from git_py_cli.utils.config import save_config
from git_py_cli.viewmodels.graph_viewmodel import WIP_SHA


def _write_author_config(cfg_path: Path) -> None:
    save_config(
        cfg_path,
        {
            "use_default_git_credentials": False,
            "author_name": "Test Author",
            "author_email": "test@example.com",
        },
    )


def _option_prompts(opt_list: OptionList) -> list[str]:
    return [str(opt_list.get_option_at_index(i).prompt) for i in range(opt_list.option_count)]


def _highlight_option_containing(opt_list: OptionList, needle: str) -> int:
    for idx in range(opt_list.option_count):
        if needle in str(opt_list.get_option_at_index(idx).prompt):
            opt_list.highlighted = idx
            return idx
    raise AssertionError(f"Option containing {needle!r} not found in {_option_prompts(opt_list)}")


async def _pick_action_menu_item(pilot, app: GitPyCliApp, action_id: str) -> None:
    assert isinstance(app.screen, ActionMenuModal)
    menu = app.screen.query_one("#action-menu-list", OptionList)
    target_idx: int | None = None
    for idx in range(menu.option_count):
        if menu.get_option_at_index(idx).id == action_id:
            target_idx = idx
            break
    assert target_idx is not None, f"Action {action_id!r} not found in menu"
    menu.highlighted = target_idx
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


@pytest.mark.asyncio
async def test_wip_status_and_staging_shortcuts(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    repo_root = Path(committed_repo.path)
    (repo_root / "hello.txt").write_text("hello, modified\n", encoding="utf-8")
    (repo_root / "new_file.txt").write_text("brand new\n", encoding="utf-8")

    cfg_path = tmp_path / "config.json"
    _write_author_config(cfg_path)

    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # WIP node appears at the top of the commit graph.
        graph_rows = app.vm.graph_view_model().rows()
        assert graph_rows[0]["sha"] == WIP_SHA
        graph_list = app.query_one("#graph-list", OptionList)
        assert "WIP" in str(graph_list.get_option_at_index(0).prompt)

        # StatusPanel shows 2 Unstaged, 0 Staged.
        unstaged_header = app.query_one("#unstaged-header", Label)
        staged_header = app.query_one("#staged-header", Label)
        unstaged_list = app.query_one("#unstaged-list", OptionList)
        staged_list = app.query_one("#staged-list", OptionList)

        assert str(unstaged_header.content) == "Unstaged Files (2)"
        assert str(staged_header.content) == "Staged Files (0)"
        assert unstaged_list.option_count == 2
        assert staged_list.option_count == 0
        assert app.query_one("#commit-submit-btn", Button).disabled is True

        # Focus StatusPanel (`3`) -> targets #unstaged-list.
        await pilot.press("3")
        await pilot.pause()
        assert app.focused is unstaged_list

        # Stage single file with Space (`hello.txt` is first alphabetically).
        await pilot.press("space")
        await pilot.pause()
        assert str(unstaged_header.content) == "Unstaged Files (1)"
        assert str(staged_header.content) == "Staged Files (1)"
        assert app.vm.commit_panel_view_model().staged_files() == ["hello.txt"]
        assert app.query_one("#commit-submit-btn", Button).disabled is False

        # Stage remaining file with Enter on #unstaged-list.
        await pilot.press("enter")
        await pilot.pause()
        assert str(unstaged_header.content) == "Unstaged Files (0)"
        assert str(staged_header.content) == "Staged Files (2)"
        assert app.vm.commit_panel_view_model().staged_files() == ["hello.txt", "new_file.txt"]

        # Unstage All (`u`).
        await pilot.press("u")
        await pilot.pause()
        assert str(unstaged_header.content) == "Unstaged Files (2)"
        assert str(staged_header.content) == "Staged Files (0)"
        assert app.query_one("#commit-submit-btn", Button).disabled is True

        # Stage All (`a`).
        await pilot.press("a")
        await pilot.pause()
        assert str(unstaged_header.content) == "Unstaged Files (0)"
        assert str(staged_header.content) == "Staged Files (2)"

        # Unstage All (`u`) again to return to 2 unstaged / 0 staged.
        await pilot.press("u")
        await pilot.pause()
        assert str(unstaged_header.content) == "Unstaged Files (2)"
        assert str(staged_header.content) == "Staged Files (0)"


@pytest.mark.asyncio
async def test_commit_ctrl_z_guard_submit_and_undo_redo(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    repo_root = Path(committed_repo.path)
    (repo_root / "hello.txt").write_text("hello, modified\n", encoding="utf-8")
    (repo_root / "new_file.txt").write_text("new content\n", encoding="utf-8")

    cfg_path = tmp_path / "config.json"
    _write_author_config(cfg_path)

    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        initial_head = app.vm.graph_view_model().head_sha()
        assert initial_head is not None

        # Place a real Git command on the undo stack so the Ctrl+Z guard is non-vacuous.
        app.vm.create_branch("guard-branch")
        await pilot.pause()
        assert app.vm.can_undo() is True
        assert app.vm.local_branch_exists("guard-branch") is True
        undo_count_before = len(app.vm.command_processor().undo_entries())

        # Focus StatusPanel (`3`) and stage only `new_file.txt`.
        await pilot.press("3")
        await pilot.pause()
        unstaged_list = app.query_one("#unstaged-list", OptionList)
        _highlight_option_containing(unstaged_list, "new_file.txt")
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()

        assert app.vm.commit_panel_view_model().staged_files() == ["new_file.txt"]
        assert str(app.query_one("#staged-header", Label).content) == "Staged Files (1)"
        assert str(app.query_one("#unstaged-header", Label).content) == "Unstaged Files (1)"

        # Focus commit summary (`c`) and type Summary + press Ctrl+Z inside #commit-summary.
        await pilot.press("c")
        await pilot.pause()
        summary_input = app.query_one("#commit-summary", Input)
        desc_area = app.query_one("#commit-description", TextArea)
        assert app.focused is summary_input

        summary_input.value = "Add new_file"
        await pilot.pause()

        # Pressing Ctrl+Z while focused inside #commit-summary MUST NOT undo Git commands.
        await pilot.press("ctrl+z")
        await pilot.pause()
        assert app.vm.local_branch_exists("guard-branch") is True
        assert len(app.vm.command_processor().undo_entries()) == undo_count_before

        # Ensure summary & description contain the full target commit message.
        summary_input.value = "Add new_file"
        desc_area.load_text("Details here")
        await pilot.pause()

        # Submit commit via Commit button.
        await pilot.click("#commit-submit-btn")
        await pilot.pause()

        # Verify commit created with combined message, inputs cleared, graph updated.
        mgr = app.vm.repository_manager()
        assert mgr is not None
        new_head_commit = mgr.get_commit("HEAD")
        assert new_head_commit.sha != initial_head
        assert new_head_commit.message.strip() == "Add new_file\n\nDetails here"
        assert summary_input.value == ""
        assert desc_area.text == ""

        graph_list = app.query_one("#graph-list", OptionList)
        assert any("Add new_file" in p for p in _option_prompts(graph_list))
        # `hello.txt` remains unstaged; `new_file.txt` is now committed.
        assert app.vm.commit_panel_view_model().staged_files() == []
        assert [c.path for c in app.vm.commit_panel_view_model().unstaged_files()] == ["hello.txt"]

        # Focus graph (`2`) and press Ctrl+Z -> commit undone!
        await pilot.press("2")
        await pilot.pause()
        assert app.focused is graph_list

        await pilot.press("ctrl+z")
        await pilot.pause()
        assert mgr.get_commit("HEAD").sha == initial_head
        assert app.vm.can_redo() is True
        assert not any("Add new_file" in p for p in _option_prompts(graph_list))

        # Press Ctrl+Y -> commit redone!
        await pilot.press("ctrl+y")
        await pilot.pause()
        redone_commit = mgr.get_commit("HEAD")
        assert redone_commit.sha != initial_head
        assert redone_commit.message.strip() == "Add new_file\n\nDetails here"
        assert any("Add new_file" in p for p in _option_prompts(graph_list))
        assert app.vm.can_undo() is True
        assert app.vm.can_redo() is False

        # Also verify Ctrl+S submits a second commit while focused in StatusPanel inputs.
        await pilot.press("3")
        await pilot.pause()
        await pilot.press("space")  # stage remaining hello.txt
        await pilot.pause()
        assert app.vm.commit_panel_view_model().staged_files() == ["hello.txt"]

        await pilot.press("c")
        await pilot.pause()
        summary_input.value = "Update hello via shortcut"
        await pilot.press("ctrl+s")
        await pilot.pause()

        assert mgr.get_commit("HEAD").message.strip() == "Update hello via shortcut"
        assert summary_input.value == ""
        assert any("Update hello via shortcut" in p for p in _option_prompts(graph_list))


@pytest.mark.asyncio
async def test_file_context_menu_ignore_discard_and_delete_from_disk(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    repo_root = Path(committed_repo.path)
    (repo_root / "hello.txt").write_text("modified hello\n", encoding="utf-8")
    (repo_root / "ignored.log").write_text("noisy log\n", encoding="utf-8")
    (repo_root / "scratch.tmp").write_text("temporary\n", encoding="utf-8")

    cfg_path = tmp_path / "config.json"
    _write_author_config(cfg_path)

    app = GitPyCliApp(
        repo_path=committed_repo.path,
        config_path=cfg_path,
        sync_tasks=True,
        auto_discover=False,
    )
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        unstaged_list = app.query_one("#unstaged-list", OptionList)
        await pilot.press("3")
        await pilot.pause()
        assert app.focused is unstaged_list

        # 1) File context menu (`m`) -> Add to .gitignore
        _highlight_option_containing(unstaged_list, "ignored.log")
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await _pick_action_menu_item(pilot, app, "ignore_file")

        gitignore = repo_root / ".gitignore"
        assert gitignore.exists()
        assert "ignored.log" in gitignore.read_text(encoding="utf-8")
        assert not any("ignored.log" in p for p in _option_prompts(unstaged_list))

        # 2) File context menu (`m`) -> Discard File: verify Cancel is safe default first!
        _highlight_option_containing(unstaged_list, "hello.txt")
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await _pick_action_menu_item(pilot, app, "discard_file")

        assert isinstance(app.screen, ConfirmModal)
        assert app.focused is not None and app.focused.id == "cancel-btn"
        # Pressing Enter immediately triggers Cancel, leaving hello.txt untouched.
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmModal)
        assert (repo_root / "hello.txt").read_text(encoding="utf-8") == "modified hello\n"

        # Now open Discard File again and click Confirm.
        _highlight_option_containing(unstaged_list, "hello.txt")
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await _pick_action_menu_item(pilot, app, "discard_file")

        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-btn")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmModal)
        assert (repo_root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
        assert not any("hello.txt" in p for p in _option_prompts(unstaged_list))

        # 3) File context menu (`m`) -> Delete File from Disk (ConfirmModal, NOT on undo stack)
        undo_entries_before = list(app.vm.command_processor().undo_entries())
        _highlight_option_containing(unstaged_list, "scratch.tmp")
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await _pick_action_menu_item(pilot, app, "delete_disk")

        assert isinstance(app.screen, ConfirmModal)
        assert app.focused is not None and app.focused.id == "cancel-btn"
        await pilot.click("#confirm-btn")
        await pilot.pause()

        assert not isinstance(app.screen, ConfirmModal)
        assert not (repo_root / "scratch.tmp").exists()
        assert not any("scratch.tmp" in p for p in _option_prompts(unstaged_list))
        assert list(app.vm.command_processor().undo_entries()) == undo_entries_before
