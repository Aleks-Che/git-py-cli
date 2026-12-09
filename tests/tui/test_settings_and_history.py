"""Headless Textual TUI tests for SettingsModal, SshKeyModal, and HistoryModal."""
from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.modals import ssh_key_modal as ssh_key_modal_mod
from git_py_cli.tui.modals.history_modal import HistoryModal
from git_py_cli.tui.modals.input_modal import InputModal
from git_py_cli.tui.modals.settings_modal import SettingsModal
from git_py_cli.tui.modals.ssh_key_modal import SshKeyModal
from git_py_cli.tui.widgets.graph_panel import GraphPanel
from git_py_cli.utils.config import load_config
from git_py_cli.utils.ssh import SshKeyPair, find_ssh_keygen


def _make_app(repo_path: Path, config_path: Path) -> GitPyCliApp:
    return GitPyCliApp(
        repo_path,
        config_path=config_path,
        sync_tasks=True,
        auto_discover=False,
    )


@pytest.mark.asyncio
async def test_settings_modal_persists_applies_live_and_sets_commit_author(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    config_path = tmp_path / "config.json"
    app = _make_app(repo_dir, config_path)

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        graph = app.query_one("#graph-panel", GraphPanel)
        assert app.theme == "textual-dark"
        assert graph._ascii_mode is False
        assert graph._light_theme is False

        # Press comma -> SettingsModal
        await pilot.press("comma")
        await pilot.pause()
        assert isinstance(app.screen, SettingsModal)

        app.screen.query_one("#cfg-use-git-creds", Checkbox).value = False
        app.screen.query_one("#cfg-author-name", Input).value = "TUI Author"
        app.screen.query_one("#cfg-author-email", Input).value = "tui@example.com"
        app.screen.query_one("#cfg-graph-charset", Select).value = "ascii"
        app.screen.query_one("#cfg-theme", Select).value = "textual-light"
        await pilot.pause()

        await pilot.click("#settings-save-btn")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsModal)

        # Verify JSON persisted on disk
        assert config_path.is_file()
        persisted = load_config(config_path)
        assert persisted["use_default_git_credentials"] is False
        assert persisted["author_name"] == "TUI Author"
        assert persisted["author_email"] == "tui@example.com"
        assert persisted["graph_charset"] == "ascii"
        assert persisted["theme"] == "textual-light"

        # Verify live app switched theme & ASCII graph mode
        assert app.theme == "textual-light"
        assert graph._ascii_mode is True
        assert graph._light_theme is True

        # Subsequent commit uses custom TUI Author identity
        (repo_dir / "hello.txt").write_text("authored via TUI settings\n", encoding="utf-8")
        app.vm.refresh_state()
        app.vm.stage_all_unstaged()
        app.vm.commit_changes("Commit with custom TUI author")
        await pilot.pause()

        head = app.vm.repository_manager().head_commit
        assert head.author_name == "TUI Author"
        assert head.author_email == "tui@example.com"
        assert head.committer_name == "TUI Author"
        assert head.committer_email == "tui@example.com"


@pytest.mark.asyncio
@pytest.mark.skipif(find_ssh_keygen() is None, reason="ssh-keygen not installed on this machine")
async def test_ssh_key_modal_real_keygen_persists_even_when_settings_cancelled(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    config_path = tmp_path / "config.json"
    key_path = tmp_path / "test_id_ed25519"
    pub_path = Path(f"{key_path}.pub")
    app = _make_app(repo_dir, config_path)

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        await pilot.press("comma")
        await pilot.pause()
        assert isinstance(app.screen, SettingsModal)

        gen_btn = app.screen.query_one("#cfg-ssh-gen-btn", Button)
        gen_btn.scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#cfg-ssh-gen-btn")
        await pilot.pause()
        assert isinstance(app.screen, SshKeyModal)

        # Always point to tmp_path — never touch user's ~/.ssh
        app.screen.query_one("#ssh-key-path-input", Input).value = str(key_path)
        app.screen.query_one("#ssh-key-comment-input", Input).value = "tui-test@example.com"
        await pilot.click("#ssh-generate-btn")
        await pilot.pause()

        assert key_path.is_file()
        assert pub_path.is_file()
        modal_preview = app.screen.query_one("#ssh-pubkey-preview", TextArea).text
        assert modal_preview.startswith("ssh-ed25519 ")

        await pilot.click("#ssh-close-btn")
        await pilot.pause()
        assert isinstance(app.screen, SettingsModal)

        assert app.screen.query_one("#cfg-ssh-priv", Input).value == str(key_path.absolute())
        assert app.screen.query_one("#cfg-ssh-pub", Input).value == str(pub_path.absolute())
        settings_preview = app.screen.query_one("#ssh-pubkey-preview", TextArea).text
        assert settings_preview.startswith("ssh-ed25519 ")

        # Cancel SettingsModal — generated SSH key paths must STILL be persisted on disk
        await pilot.click("#settings-cancel-btn")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsModal)

        persisted = load_config(config_path)
        assert persisted["ssh_private_key"] == str(key_path.absolute())
        assert persisted["ssh_public_key"] == str(pub_path.absolute())


@pytest.mark.asyncio
async def test_ssh_key_modal_mocked_wiring_success_and_error(
    tmp_path: Path,
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = Path(committed_repo.path)
    config_path = tmp_path / "config.json"
    mock_key = tmp_path / "mock_id_ed25519"
    mock_pub = Path(f"{mock_key}.pub")
    fake_pub_text = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMOCKKEY tui-mock@example.com"

    def _fake_generate(
        private_key_path: Path | str,
        *,
        comment: str = "",
        overwrite: bool = False,
    ) -> SshKeyPair:
        if "fail" in str(private_key_path):
            raise GitError("simulated ssh-keygen failure")
        priv = Path(private_key_path).absolute()
        pub = Path(f"{priv}.pub")
        priv.write_text("FAKE-PRIVATE-KEY\n", encoding="utf-8")
        pub.write_text(fake_pub_text + "\n", encoding="utf-8")
        return SshKeyPair(private_key=priv, public_key=pub, public_key_contents=fake_pub_text)

    monkeypatch.setattr(ssh_key_modal_mod, "generate_ssh_key_pair", _fake_generate)

    app = _make_app(repo_dir, config_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        await pilot.press("comma")
        await pilot.pause()
        assert isinstance(app.screen, SettingsModal)

        app.screen.query_one("#cfg-ssh-gen-btn", Button).scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#cfg-ssh-gen-btn")
        await pilot.pause()
        assert isinstance(app.screen, SshKeyModal)

        # Error path displays GitError in #ssh-key-status without persisting
        app.screen.query_one("#ssh-key-path-input", Input).value = str(tmp_path / "fail_key")
        await pilot.click("#ssh-generate-btn")
        await pilot.pause()
        status_text = str(app.screen.query_one("#ssh-key-status", Static).render())
        assert "simulated ssh-keygen failure" in status_text

        # Success path populates preview and persists immediately upon close even if cancelled
        app.screen.query_one("#ssh-key-path-input", Input).value = str(mock_key)
        await pilot.pause(0.25)
        await pilot.click("#ssh-generate-btn")
        await pilot.pause()
        assert app.screen.query_one("#ssh-pubkey-preview", TextArea).text == fake_pub_text

        await pilot.click("#ssh-close-btn")
        await pilot.pause()
        assert isinstance(app.screen, SettingsModal)
        assert app.screen.query_one("#ssh-pubkey-preview", TextArea).text == fake_pub_text

        await pilot.click("#settings-cancel-btn")
        await pilot.pause()
        persisted = load_config(config_path)
        assert persisted["ssh_private_key"] == str(mock_key.absolute())
        assert persisted["ssh_public_key"] == str(mock_pub.absolute())


@pytest.mark.asyncio
async def test_history_modal_displays_commands_and_executes_undo_redo(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    initial_head = committed_repo.head_commit.sha
    committed_repo.release_handles()

    app = _make_app(repo_dir, tmp_path / "config.json")

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # Command 1: Create branch via hotkey 'b'
        await pilot.press("b")
        await pilot.pause()
        assert isinstance(app.screen, InputModal)
        app.screen.query_one("#input-field-0", Input).value = "history-branch"
        await pilot.click("#submit-btn")
        await pilot.pause()

        # Command 2: Modify, stage, and commit a file
        (repo_dir / "hello.txt").write_text("history commit content\n", encoding="utf-8")
        app.vm.refresh_state()
        app.vm.stage_all_unstaged()
        app.vm.commit_changes("History test commit")
        await pilot.pause()

        commit_head = app.vm.repository_manager().head_commit.sha
        assert commit_head != initial_head
        undo_entries = app.vm.command_processor().undo_entries()
        assert len(undo_entries) == 2

        # Press 'H' -> HistoryModal -> verify both entries displayed
        await pilot.press("H")
        await pilot.pause()
        assert isinstance(app.screen, HistoryModal)

        history_list = app.screen.query_one("#history-list", OptionList)
        assert history_list.option_count == 2
        rendered_entries = [
            str(history_list.get_option_at_index(i).prompt)
            for i in range(history_list.option_count)
        ]
        for cmd_name, _ts in undo_entries:
            assert any(cmd_name in entry for entry in rendered_entries)

        undo_btn = app.screen.query_one("#history-undo-btn", Button)
        redo_btn = app.screen.query_one("#history-redo-btn", Button)
        assert not undo_btn.disabled
        assert redo_btn.disabled

        # Click Undo -> last command (commit) undone, branch still exists
        await pilot.click("#history-undo-btn")
        await pilot.pause()
        assert not isinstance(app.screen, HistoryModal)
        assert app.vm.repository_manager().head_commit.sha == initial_head
        assert app.vm.local_branch_exists("history-branch")
        assert app.vm.can_redo()

        # Press 'H' again -> Redo button enabled -> click Redo restores commit
        await pilot.press("H")
        await pilot.pause()
        assert isinstance(app.screen, HistoryModal)
        assert not app.screen.query_one("#history-redo-btn", Button).disabled
        await pilot.click("#history-redo-btn")
        await pilot.pause()

        assert not isinstance(app.screen, HistoryModal)
        redone = app.vm.repository_manager().head_commit
        assert redone.sha != initial_head
        assert redone.parents == [initial_head]
        assert "History test commit" in redone.message
        assert not app.vm.can_redo()
