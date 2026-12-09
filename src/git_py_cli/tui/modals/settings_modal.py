"""Application settings modal (Author, SSH keys, and TUI options — zero AI/diff)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, Static, TextArea

from git_py_cli.core.exceptions import GitError
from git_py_cli.tui.modals.ssh_key_modal import SshKeyModal
from git_py_cli.utils.config import (
    MAX_PUSH_TIMEOUT_SECONDS,
    default_ssh_key_path,
    load_config,
    load_graph_charset,
    load_push_timeout,
    load_theme,
    normalize_config,
    save_config,
    save_ssh_key_paths,
)
from git_py_cli.utils.ssh import SshKeyPair, read_public_key


class SettingsModal(ModalScreen[dict[str, Any] | None]):
    """Edits and persists JSON settings; generated SSH keys activate immediately."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(self, config_path: Path | str) -> None:
        super().__init__()
        self._config_path = Path(config_path)
        self._config = load_config(self._config_path)

    def compose(self) -> ComposeResult:
        cfg = self._config
        with Vertical(classes="modal-box settings-modal"):
            yield Label("Settings", classes="modal-title")
            with VerticalScroll(id="settings-scroll"):
                yield Label("Author Identity", classes="section-header")
                yield Checkbox(
                    "Use global git config (user.name / user.email)",
                    value=bool(cfg.get("use_default_git_credentials", True)),
                    id="cfg-use-git-creds",
                )
                yield Label("Author Name", classes="field-label")
                yield Input(value=str(cfg.get("author_name", "")), id="cfg-author-name")
                yield Label("Author Email", classes="field-label")
                yield Input(value=str(cfg.get("author_email", "")), id="cfg-author-email")

                yield Label("SSH & Network", classes="section-header")
                yield Label("SSH Private Key Path", classes="field-label")
                with Horizontal(classes="inline-row"):
                    yield Input(
                        value=str(cfg.get("ssh_private_key", "")),
                        placeholder=str(default_ssh_key_path()),
                        id="cfg-ssh-priv",
                    )
                    yield Button("Generate SSH Key…", id="cfg-ssh-gen-btn", variant="default")
                yield Label("SSH Public Key Path", classes="field-label")
                yield Input(value=str(cfg.get("ssh_public_key", "")), id="cfg-ssh-pub")
                yield TextArea("", read_only=True, id="ssh-pubkey-preview")
                yield Label("Push Timeout (SSH, seconds: 1–86400)", classes="field-label")
                yield Input(
                    value=str(load_push_timeout(cfg)),
                    id="cfg-push-timeout",
                )

                yield Label("TUI & Automation", classes="section-header")
                yield Label("Graph History Limit", classes="field-label")
                yield Input(
                    value=str(cfg.get("graph_history_limit", 500)),
                    id="cfg-graph-limit",
                )
                yield Label("Graph Charset", classes="field-label")
                yield Select(
                    [("Unicode box-drawing", "unicode"), ("ASCII fallback", "ascii")],
                    value=load_graph_charset(cfg),
                    allow_blank=False,
                    id="cfg-graph-charset",
                )
                yield Label("Theme", classes="field-label")
                yield Select(
                    [
                        ("Dark (textual-dark)", "textual-dark"),
                        ("Light (textual-light)", "textual-light"),
                    ],
                    value=load_theme(cfg),
                    allow_blank=False,
                    id="cfg-theme",
                )
                yield Checkbox(
                    "Enable background Auto-Fetch",
                    value=bool(cfg.get("auto_fetch_enabled", False)),
                    id="cfg-autofetch-enabled",
                )
                yield Label("Auto-Fetch Interval (ms)", classes="field-label")
                yield Input(
                    value=str(cfg.get("auto_fetch_interval_ms", 60_000)),
                    id="cfg-autofetch-ms",
                )
                yield Label("Worktree Refresh Interval (ms, 100–60000)", classes="field-label")
                yield Input(
                    value=str(cfg.get("worktree_refresh_interval_ms", 1000)),
                    id="cfg-refresh-ms",
                )

            yield Static("", id="settings-error", classes="modal-error")
            with Horizontal(classes="modal-buttons"):
                yield Button("Cancel", id="settings-cancel-btn", variant="default")
                yield Button("Save", id="settings-save-btn", variant="primary")

    def on_mount(self) -> None:
        self._refresh_pubkey_preview()
        self.query_one("#cfg-author-name", Input).focus()

    def _refresh_pubkey_preview(self) -> None:
        pub_path = self.query_one("#cfg-ssh-pub", Input).value.strip()
        preview = self.query_one("#ssh-pubkey-preview", TextArea)
        if not pub_path:
            preview.load_text("")
            return
        try:
            preview.load_text(read_public_key(pub_path))
        except GitError:
            preview.load_text("")

    def _on_ssh_key_generated(self, pair: SshKeyPair | None) -> None:
        if pair is None:
            return
        priv_str = str(pair.private_key)
        pub_str = str(pair.public_key)
        self.query_one("#cfg-ssh-priv", Input).value = priv_str
        self.query_one("#cfg-ssh-pub", Input).value = pub_str
        self.query_one("#ssh-pubkey-preview", TextArea).load_text(pair.public_key_contents)
        # Generating a key immediately persists key paths, even if Settings is later cancelled.
        try:
            save_ssh_key_paths(self._config_path, priv_str, pub_str)
            self._config["ssh_private_key"] = priv_str
            self._config["ssh_public_key"] = pub_str
        except OSError as exc:
            self.query_one("#settings-error", Static).update(f"Could not save SSH key paths: {exc}")

    def _save(self) -> None:
        err = self.query_one("#settings-error", Static)
        try:
            push_timeout = int(self.query_one("#cfg-push-timeout", Input).value.strip())
            if not 1 <= push_timeout <= MAX_PUSH_TIMEOUT_SECONDS:
                raise ValueError(f"Push timeout must be between 1 and {MAX_PUSH_TIMEOUT_SECONDS}.")
            graph_limit = int(self.query_one("#cfg-graph-limit", Input).value.strip())
            if graph_limit < 1:
                raise ValueError("Graph history limit must be >= 1.")
            autofetch_ms = int(self.query_one("#cfg-autofetch-ms", Input).value.strip())
            refresh_ms = int(self.query_one("#cfg-refresh-ms", Input).value.strip())
            if not 100 <= refresh_ms <= 60_000:
                raise ValueError("Worktree refresh interval must be between 100 and 60000 ms.")
        except ValueError as exc:
            err.update(str(exc))
            return

        # Re-read on disk so unknown keys or newly saved SSH keys are preserved.
        updated = load_config(self._config_path)
        updated["use_default_git_credentials"] = self.query_one(
            "#cfg-use-git-creds", Checkbox,
        ).value
        updated["author_name"] = self.query_one("#cfg-author-name", Input).value.strip()
        updated["author_email"] = self.query_one("#cfg-author-email", Input).value.strip()
        updated["ssh_private_key"] = self.query_one("#cfg-ssh-priv", Input).value.strip()
        updated["ssh_public_key"] = self.query_one("#cfg-ssh-pub", Input).value.strip()
        updated["push_timeout_seconds"] = push_timeout
        updated["graph_history_limit"] = graph_limit
        charset_val = self.query_one("#cfg-graph-charset", Select).value
        theme_val = self.query_one("#cfg-theme", Select).value
        if isinstance(charset_val, str):
            updated["graph_charset"] = charset_val
        if isinstance(theme_val, str):
            updated["theme"] = theme_val
        updated["auto_fetch_enabled"] = self.query_one("#cfg-autofetch-enabled", Checkbox).value
        updated["auto_fetch_interval_ms"] = autofetch_ms
        updated["worktree_refresh_interval_ms"] = refresh_ms

        normalized = normalize_config(updated)
        try:
            save_config(self._config_path, normalized)
        except OSError as exc:
            err.update(f"Failed to save settings: {exc}")
            return
        self.dismiss(normalized)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "cfg-ssh-pub":
            self._refresh_pubkey_preview()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cfg-ssh-gen-btn":
            default = self.query_one("#cfg-ssh-priv", Input).value.strip() or default_ssh_key_path()
            self.app.push_screen(SshKeyModal(default_path=default), self._on_ssh_key_generated)
        elif event.button.id == "settings-save-btn":
            self._save()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)
