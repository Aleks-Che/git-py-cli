"""Repository picker modal: Open existing, select Recent, Init new, or Clone."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from git_py_cli.tui.modals.ssh_key_modal import SshKeyModal
from git_py_cli.utils.config import default_ssh_key_path, save_ssh_key_paths
from git_py_cli.utils.ssh import SshKeyPair


@dataclass(frozen=True)
class RepoModalResult:
    """Result emitted by :class:`RepoModal`."""

    action: str  # "open" | "init" | "clone"
    path: str
    url: str = ""


class RepoModal(ModalScreen[RepoModalResult | None]):
    """Modal for opening, initializing, or cloning a repository."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self,
        recent_repos: list[str],
        *,
        config_path: Path | str | None = None,
        current_path: str | None = None,
    ) -> None:
        super().__init__()
        self._recent_repos = list(recent_repos)
        self._config_path = Path(config_path) if config_path is not None else None
        self._current_path = current_path or ""

    def compose(self) -> ComposeResult:
        recent_opts = [
            Option(path, id=f"recent-{idx}") for idx, path in enumerate(self._recent_repos)
        ]
        with Vertical(classes="modal-box repo-modal"):
            yield Label("Repository — Open / Init / Clone", classes="modal-title")

            if recent_opts:
                yield Label("Recent Repositories (Enter to open)", classes="field-label")
                yield OptionList(*recent_opts, id="recent-repos-list")

            yield Label("Open or Initialize Local Path", classes="field-label")
            with Horizontal(classes="inline-row"):
                yield Input(
                    value=self._current_path,
                    placeholder="/path/to/repository",
                    id="repo-path-input",
                )
                yield Button("Open", id="repo-open-btn", variant="primary")
                yield Button("Init", id="repo-init-btn", variant="default")

            yield Label("Clone Remote Repository", classes="field-label")
            yield Input(
                placeholder="URL (https://... or git@host:org/repo.git)",
                id="clone-url-input",
            )
            with Horizontal(classes="inline-row"):
                yield Input(placeholder="Local destination path", id="clone-dest-input")
                yield Button("Clone", id="repo-clone-btn", variant="primary")
                yield Button("SSH Key…", id="repo-ssh-btn", variant="default")

            yield Static("", id="repo-modal-error", classes="modal-error")
            with Horizontal(classes="modal-buttons"):
                yield Button("Cancel", id="repo-cancel-btn", variant="default")

    def on_mount(self) -> None:
        if self._recent_repos:
            opt = self.query_one("#recent-repos-list", OptionList)
            opt.highlighted = 0
            opt.focus()
        else:
            self.query_one("#repo-path-input", Input).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "recent-repos-list":
            idx = event.option_index
            if 0 <= idx < len(self._recent_repos):
                self.dismiss(RepoModalResult(action="open", path=self._recent_repos[idx]))

    def _on_ssh_key_generated(self, pair: SshKeyPair | None) -> None:
        if pair is None or self._config_path is None:
            return
        try:
            save_ssh_key_paths(self._config_path, pair.private_key, pair.public_key)
            self.query_one("#repo-modal-error", Static).update(
                f"[green]SSH key saved: {pair.private_key}[/green]",
            )
        except OSError as exc:
            self.query_one("#repo-modal-error", Static).update(f"Failed to save SSH key: {exc}")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        err = self.query_one("#repo-modal-error", Static)
        btn_id = event.button.id
        if btn_id == "repo-open-btn":
            path = self.query_one("#repo-path-input", Input).value.strip()
            if not path:
                err.update("Enter a repository path to open.")
                return
            self.dismiss(RepoModalResult(action="open", path=path))
        elif btn_id == "repo-init-btn":
            path = self.query_one("#repo-path-input", Input).value.strip()
            if not path:
                err.update("Enter a directory path to initialize.")
                return
            self.dismiss(RepoModalResult(action="init", path=path))
        elif btn_id == "repo-clone-btn":
            url = self.query_one("#clone-url-input", Input).value.strip()
            dest = self.query_one("#clone-dest-input", Input).value.strip()
            if not url:
                err.update("Enter a remote repository URL.")
                return
            if not dest:
                err.update("Enter a local destination path for clone.")
                return
            self.dismiss(RepoModalResult(action="clone", path=dest, url=url))
        elif btn_id == "repo-ssh-btn":
            self.app.push_screen(
                SshKeyModal(default_path=default_ssh_key_path()),
                self._on_ssh_key_generated,
            )
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)
