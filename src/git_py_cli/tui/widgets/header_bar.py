"""Top header bar displaying active repository, HEAD branch, tracking and busy state."""
from __future__ import annotations

from rich.text import Text
from textual.widgets import Static


class HeaderBar(Static):
    """Single-line status header at the top of the TUI."""

    def __init__(self, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._repo_name: str | None = None
        self._branch: str | None = None
        self._ahead: int | None = None
        self._behind: int | None = None
        self._busy: bool = False
        self._status_text: str = ""

    def on_mount(self) -> None:
        self._render_bar()

    def update_state(
        self,
        *,
        repo_name: str | None = None,
        branch: str | None = None,
        ahead: int | None = None,
        behind: int | None = None,
        busy: bool = False,
        status_text: str = "",
    ) -> None:
        self._repo_name = repo_name
        self._branch = branch
        self._ahead = ahead
        self._behind = behind
        self._busy = busy
        self._status_text = status_text
        self._render_bar()

    def _render_bar(self) -> None:
        text = Text()
        text.append(" git-py-cli ", style="bold reverse")
        text.append(" │ ", style="dim")
        if not self._repo_name:
            text.append("No repository open (press 'o' to open / init / clone)", style="dim")
        else:
            text.append(self._repo_name, style="bold cyan")
            text.append(" │ ", style="dim")
            if self._branch:
                text.append(self._branch, style="bold green")
            else:
                text.append("(unborn / detached)", style="yellow")
            if self._ahead or self._behind:
                text.append(" ")
                if self._ahead:
                    text.append(f"↑{self._ahead}", style="bold green")
                if self._ahead and self._behind:
                    text.append(" ")
                if self._behind:
                    text.append(f"↓{self._behind}", style="bold red")
        if self._busy:
            text.append(" │ ", style="dim")
            label = self._status_text or "Working..."
            text.append(f"⏳ {label}", style="bold yellow")
        elif self._status_text:
            text.append(" │ ", style="dim")
            text.append(self._status_text, style="dim")
        self.update(text)
