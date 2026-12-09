"""SSH ed25519 key-pair generation modal."""
from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Static, TextArea

from git_py_cli.core.exceptions import GitError
from git_py_cli.utils.config import default_ssh_key_path
from git_py_cli.utils.ssh import SshKeyPair, generate_ssh_key_pair


class SshKeyModal(ModalScreen[SshKeyPair | None]):
    """Generates an ``ed25519`` SSH key pair via ``ssh-keygen`` and displays the public key."""

    BINDINGS = [
        ("escape", "close", "Close"),
    ]

    def __init__(self, default_path: str | Path | None = None) -> None:
        super().__init__()
        self._default_path = str(default_path or default_ssh_key_path())
        self._generated: SshKeyPair | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box ssh-key-modal"):
            yield Label("Generate SSH Key (ed25519)", classes="modal-title")
            yield Label("Private Key Path", classes="field-label")
            yield Input(value=self._default_path, id="ssh-key-path-input")
            yield Label("Comment (optional)", classes="field-label")
            yield Input(placeholder="user@host", id="ssh-key-comment-input")
            yield Checkbox("Overwrite if file exists", value=False, id="ssh-key-overwrite")
            yield Static("", id="ssh-key-status", classes="modal-error")
            yield Label("Public Key (add to GitHub / GitLab / Bitbucket)", classes="field-label")
            yield TextArea("", read_only=True, id="ssh-pubkey-preview")
            with Horizontal(classes="modal-buttons"):
                yield Button("Generate", id="ssh-generate-btn", variant="primary")
                yield Button("Close", id="ssh-close-btn", variant="default")

    def on_mount(self) -> None:
        self.query_one("#ssh-key-path-input", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ssh-generate-btn":
            self._generate()
        else:
            self.dismiss(self._generated)

    def _generate(self) -> None:
        key_path = self.query_one("#ssh-key-path-input", Input).value.strip()
        comment = self.query_one("#ssh-key-comment-input", Input).value.strip()
        overwrite = self.query_one("#ssh-key-overwrite", Checkbox).value
        status = self.query_one("#ssh-key-status", Static)
        preview = self.query_one("#ssh-pubkey-preview", TextArea)
        try:
            pair = generate_ssh_key_pair(key_path, comment=comment, overwrite=overwrite)
        except GitError as exc:
            status.update(str(exc))
            return
        self._generated = pair
        preview.load_text(pair.public_key_contents)
        status.update(f"[green]Generated: {pair.private_key} / {pair.public_key}[/green]")

    def action_close(self) -> None:
        self.dismiss(self._generated)
