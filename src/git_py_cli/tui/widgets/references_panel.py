"""Left references panel (Local branches, Remote branches, Tags, Stashes, Remotes)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Label, Tree
from textual.widgets.tree import TreeNode

from git_py_cli.core.models import BranchInfo, RemoteInfo, StashInfo, TagInfo


@dataclass(frozen=True)
class RefSelection:
    """Identifies a selectable leaf in :class:`ReferencesPanel`."""

    kind: str  # "local_branch" | "remote_branch" | "tag" | "stash" | "remote"
    name: str
    payload: Any = None


class ReferencesPanel(Vertical):
    """Collapsible tree of local/remote branches, tags, stashes, and remotes."""

    BINDINGS = [
        ("j", "cursor_down", "Down"),
        ("k", "cursor_up", "Up"),
        ("m", "context_menu", "Menu"),
    ]

    class RefActivated(Message):
        """Emitted when the user presses Enter on a leaf reference."""

        def __init__(self, selection: RefSelection) -> None:
            super().__init__()
            self.selection = selection

    class RefMenuRequested(Message):
        """Emitted when the user opens the context action menu on a leaf reference."""

        def __init__(self, selection: RefSelection) -> None:
            super().__init__()
            self.selection = selection

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._local: list[BranchInfo] = []
        self._remote: list[BranchInfo] = []
        self._tags: list[TagInfo] = []
        self._stashes: list[StashInfo] = []
        self._remotes: list[RemoteInfo] = []
        self._branch_worktrees: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        yield Label("[1] References", classes="panel-header")
        tree: Tree[RefSelection | None] = Tree("Repository", id="references-tree")
        tree.show_root = False
        yield tree

    def focus_panel(self) -> None:
        self.query_one("#references-tree", Tree).focus()

    def current_selection(self) -> RefSelection | None:
        tree = self.query_one("#references-tree", Tree)
        node = tree.cursor_node
        if node is None or not isinstance(node.data, RefSelection):
            return None
        return node.data

    def update_references(
        self,
        *,
        local_branches: list[BranchInfo],
        remote_branches: list[BranchInfo],
        tags: list[TagInfo],
        stashes: list[StashInfo],
        remotes: list[RemoteInfo],
        branch_worktrees: dict[str, str] | None = None,
    ) -> None:
        self._local = list(local_branches)
        self._remote = list(remote_branches)
        self._tags = list(tags)
        self._stashes = list(stashes)
        self._remotes = list(remotes)
        self._branch_worktrees = dict(branch_worktrees or {})
        if not self.is_mounted:
            return
        self._rebuild_tree()

    def _rebuild_tree(self) -> None:
        tree = self.query_one("#references-tree", Tree)
        prev_sel = self.current_selection()
        tree.clear()

        local_node = tree.root.add(f"Local ({len(self._local)})", expand=True)
        for branch in self._local:
            label = self._format_local_branch(branch)
            sel = RefSelection("local_branch", branch.name, branch)
            local_node.add_leaf(label, data=sel)

        if self._remote:
            remote_node = tree.root.add(f"Remote ({len(self._remote)})", expand=True)
            for branch in self._remote:
                label = Text(f"  {branch.name}", style="cyan")
                sel = RefSelection("remote_branch", branch.name, branch)
                remote_node.add_leaf(label, data=sel)

        tags_node = tree.root.add(f"Tags ({len(self._tags)})", expand=bool(self._tags))
        for tag in self._tags:
            label = Text(f"  {tag.name}", style="yellow")
            sel = RefSelection("tag", tag.name, tag)
            tags_node.add_leaf(label, data=sel)

        stash_node = tree.root.add(
            f"Stashes ({len(self._stashes)})",
            expand=bool(self._stashes),
        )
        for stash in self._stashes:
            summary = stash.message.splitlines()[0] if stash.message else ""
            if len(summary) > 22:
                summary = summary[:21] + "…"
            label = Text()
            label.append(f"  stash@{{{stash.index}}}", style="magenta")
            if summary:
                label.append(f" {summary}", style="dim")
            sel = RefSelection("stash", f"stash@{{{stash.index}}}", stash)
            stash_node.add_leaf(label, data=sel)

        remotes_node = tree.root.add(
            f"Remotes ({len(self._remotes)})",
            expand=bool(self._remotes),
        )
        for remote in self._remotes:
            label = Text(f"  {remote.name}", style="blue")
            sel = RefSelection("remote", remote.name, remote)
            remotes_node.add_leaf(label, data=sel)

        tree.root.expand()
        if prev_sel is not None:
            self._restore_selection(tree, prev_sel)

    def _format_local_branch(self, branch: BranchInfo) -> Text:
        label = Text()
        if branch.is_head:
            label.append("* ", style="bold green")
            label.append(branch.name, style="bold green")
        else:
            label.append("  ")
            if branch.name in self._branch_worktrees:
                label.append("⎇ ", style="cyan")
            label.append(branch.name)
        if branch.ahead:
            label.append(f" ↑{branch.ahead}", style="green")
        if branch.behind:
            label.append(f" ↓{branch.behind}", style="red")
        return label

    def _restore_selection(self, tree: Tree, target: RefSelection) -> None:
        def _walk(node: TreeNode) -> TreeNode | None:
            if isinstance(node.data, RefSelection):
                if node.data.kind == target.kind and node.data.name == target.name:
                    return node
            for child in node.children:
                hit = _walk(child)
                if hit is not None:
                    return hit
            return None

        match = _walk(tree.root)
        if match is not None:
            # Use move_cursor after refresh rather than select_node: select_node
            # emits NodeSelected and would unintentionally trigger checkout on refresh.
            self.call_after_refresh(tree.move_cursor, match)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        if isinstance(event.node.data, RefSelection):
            self.post_message(self.RefActivated(event.node.data))

    def action_cursor_down(self) -> None:
        self.query_one("#references-tree", Tree).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#references-tree", Tree).action_cursor_up()

    def action_context_menu(self) -> None:
        sel = self.current_selection()
        if sel is not None:
            self.post_message(self.RefMenuRequested(sel))
