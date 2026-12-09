"""Headless Textual TUI tests for branches, tags, merge, rebase, cherry-pick, and revert."""
from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Button, Input, OptionList, Tree
from textual.widgets.tree import TreeNode

from git_py_cli.core.repository import RepositoryManager
from git_py_cli.tui.app import GitPyCliApp
from git_py_cli.tui.modals.action_menu import ActionMenuModal
from git_py_cli.tui.modals.confirm_modal import ConfirmModal
from git_py_cli.tui.modals.input_modal import InputModal
from git_py_cli.tui.widgets.graph_panel import GraphPanel
from git_py_cli.tui.widgets.references_panel import RefSelection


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


def _collect_ref_selections(app: GitPyCliApp) -> list[RefSelection]:
    tree = app.query_one("#references-tree", Tree)
    found: list[RefSelection] = []

    def _walk(node: TreeNode) -> None:
        if isinstance(node.data, RefSelection):
            found.append(node.data)
        for child in node.children:
            _walk(child)

    _walk(tree.root)
    return found


async def _select_ref(app: GitPyCliApp, pilot, kind: str, name: str) -> TreeNode:
    await pilot.press("1")
    await pilot.pause()
    tree = app.query_one("#references-tree", Tree)
    node = _find_ref_node(tree, kind, name)
    assert node is not None, f"Reference {kind}:{name!r} not found in ReferencesPanel"
    tree.move_cursor(node)
    await pilot.pause()
    return node


async def _pick_action(app: GitPyCliApp, pilot, action_id: str) -> None:
    assert isinstance(app.screen, ActionMenuModal), f"Expected ActionMenuModal, got {app.screen!r}"
    opt_list = app.screen.query_one("#action-menu-list", OptionList)
    idx = opt_list.get_option_index(action_id)
    opt_list.highlighted = idx
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


def _make_app(repo_path: Path, config_path: Path) -> GitPyCliApp:
    return GitPyCliApp(
        repo_path,
        config_path=config_path,
        sync_tasks=True,
        auto_discover=False,
    )


@pytest.mark.asyncio
async def test_references_panel_renders_sections_and_creates_branch(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    app = _make_app(repo_dir, tmp_path / "config.json")

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        tree = app.query_one("#references-tree", Tree)
        section_labels = [str(child.label) for child in tree.root.children]
        assert any(label.startswith("Local (") for label in section_labels)
        assert any(label.startswith("Tags (") for label in section_labels)
        assert any(label.startswith("Stashes (") for label in section_labels)
        assert any(label.startswith("Remotes (") for label in section_labels)
        assert _find_ref_node(tree, "local_branch", "main") is not None

        # Press 'b' -> InputModal -> create branch "feature"
        await pilot.press("b")
        await pilot.pause()
        assert isinstance(app.screen, InputModal)
        inp = app.screen.query_one("#input-field-0", Input)
        inp.value = "feature"
        await pilot.press("enter")
        await pilot.pause()

        assert not isinstance(app.screen, InputModal)
        assert app.vm.local_branch_exists("feature")
        assert _find_ref_node(tree, "local_branch", "feature") is not None
        local_labels = [
            str(child.label) for child in tree.root.children if "Local (" in str(child.label)
        ]
        assert local_labels == ["Local (2)"]


@pytest.mark.asyncio
async def test_checkout_commit_create_delete_tag_and_merge_no_ff(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    app = _make_app(repo_dir, tmp_path / "config.json")

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # Create branch "feature" via hotkey 'b'
        await pilot.press("b")
        await pilot.pause()
        assert isinstance(app.screen, InputModal)
        app.screen.query_one("#input-field-0", Input).value = "feature"
        await pilot.click("#submit-btn")
        await pilot.pause()

        # Checkout "feature" by activating it in ReferencesPanel
        await _select_ref(app, pilot, "local_branch", "feature")
        await pilot.press("enter")
        await pilot.pause()
        assert app.vm.branch_panel_view_model().current_branch_name() == "feature"

        # Commit a change on "feature"
        (repo_dir / "feature.txt").write_text("feature content\n", encoding="utf-8")
        app.vm.refresh_state()
        app.vm.stage_all_unstaged()
        app.vm.commit_changes("Add feature.txt")
        await pilot.pause()
        feat_sha = app.vm.repository_manager().head_commit.sha

        # Highlight HEAD commit in GraphPanel, press 't' -> InputModal -> create tag "v1.0.0"
        graph = app.query_one("#graph-panel", GraphPanel)
        await pilot.press("2")
        await pilot.pause()
        assert graph.scroll_to_sha(feat_sha)
        await pilot.pause()

        await pilot.press("t")
        await pilot.pause()
        assert isinstance(app.screen, InputModal)
        app.screen.query_one("#input-field-0", Input).value = "v1.0.0"
        await pilot.click("#submit-btn")
        await pilot.pause()

        assert not isinstance(app.screen, InputModal)
        tags = app.vm.branch_panel_view_model().tags()
        assert any(t.name == "v1.0.0" and t.target_sha == feat_sha for t in tags)
        tree = app.query_one("#references-tree", Tree)
        assert _find_ref_node(tree, "tag", "v1.0.0") is not None

        # Delete tag "v1.0.0" via tag context menu + ConfirmModal
        await _select_ref(app, pilot, "tag", "v1.0.0")
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "delete")

        assert isinstance(app.screen, ConfirmModal)
        assert app.focused is not None and app.focused.id == "cancel-btn"
        await pilot.click("#confirm-btn")
        await pilot.pause()
        assert not any(t.name == "v1.0.0" for t in app.vm.branch_panel_view_model().tags())
        assert _find_ref_node(tree, "tag", "v1.0.0") is None

        # Checkout "main" and trigger --no-ff merge of "feature" via local branch menu
        await _select_ref(app, pilot, "local_branch", "main")
        await pilot.press("enter")
        await pilot.pause()
        assert app.vm.branch_panel_view_model().current_branch_name() == "main"

        await _select_ref(app, pilot, "local_branch", "feature")
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "merge")

        head_commit = app.vm.repository_manager().head_commit
        assert len(head_commit.parents) == 2
        assert feat_sha in head_commit.parents
        graph_rows = app.vm.graph_view_model().rows()
        merge_row = next(r for r in graph_rows if r.get("sha") == head_commit.sha)
        commit_data = merge_row["commit"]
        row_parents = (
            commit_data["parents"] if isinstance(commit_data, dict) else commit_data.parents
        )
        assert len(row_parents) == 2


@pytest.mark.asyncio
async def test_rebase_cherry_pick_and_revert_via_menus(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    app = _make_app(repo_dir, tmp_path / "config.json")

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # Setup diverging non-conflicting commits on "topic" and "main"
        app.vm.create_branch("topic")
        app.vm.checkout_branch("topic")
        (repo_dir / "topic.txt").write_text("from topic\n", encoding="utf-8")
        app.vm.refresh_state()
        app.vm.stage_all_unstaged()
        app.vm.commit_changes("Topic commit")

        app.vm.checkout_branch("main")
        (repo_dir / "main_only.txt").write_text("from main\n", encoding="utf-8")
        app.vm.refresh_state()
        app.vm.stage_all_unstaged()
        app.vm.commit_changes("Main commit")
        main_tip_sha = app.vm.repository_manager().head_commit.sha

        # Rebase "topic" onto "main" via local branch menu on "main"
        app.vm.checkout_branch("topic")
        await pilot.pause()
        assert app.vm.branch_panel_view_model().current_branch_name() == "topic"

        await _select_ref(app, pilot, "local_branch", "main")
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "rebase")

        rebased_head = app.vm.repository_manager().head_commit
        assert rebased_head.parents == [main_tip_sha]
        assert (repo_dir / "main_only.txt").exists()
        assert (repo_dir / "topic.txt").exists()

        # Create a "side" branch with a commit to cherry-pick onto "main"
        app.vm.checkout_branch("main")
        app.vm.create_branch("side")
        app.vm.checkout_branch("side")
        (repo_dir / "cherry.txt").write_text("sweet cherry\n", encoding="utf-8")
        app.vm.refresh_state()
        app.vm.stage_all_unstaged()
        app.vm.commit_changes("Add cherry.txt")
        cherry_src_sha = app.vm.repository_manager().head_commit.sha

        app.vm.checkout_branch("main")
        await pilot.pause()
        assert not (repo_dir / "cherry.txt").exists()

        # Cherry-pick via GraphPanel commit context menu
        graph = app.query_one("#graph-panel", GraphPanel)
        await pilot.press("2")
        await pilot.pause()
        assert graph.scroll_to_sha(cherry_src_sha)
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "cherry_pick")

        assert (repo_dir / "cherry.txt").read_text(encoding="utf-8") == "sweet cherry\n"
        picked_sha = app.vm.repository_manager().head_commit.sha
        assert picked_sha != main_tip_sha

        # Revert the cherry-picked commit via GraphPanel commit context menu
        await pilot.press("2")
        await pilot.pause()
        assert graph.scroll_to_sha(picked_sha)
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "revert")

        assert not (repo_dir / "cherry.txt").exists()
        reverted_head = app.vm.repository_manager().head_commit
        assert reverted_head.sha != picked_sha
        assert "revert" in reverted_head.message.lower()


@pytest.mark.asyncio
async def test_branch_rename_and_delete_with_confirm_modal_safety(
    tmp_path: Path,
    committed_repo: RepositoryManager,
) -> None:
    repo_dir = Path(committed_repo.path)
    app = _make_app(repo_dir, tmp_path / "config.json")

    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()

        # Verify current branch menu disables checkout/merge/rebase/delete/force_delete
        await _select_ref(app, pilot, "local_branch", "main")
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ActionMenuModal)
        opt_list = app.screen.query_one("#action-menu-list", OptionList)
        for disabled_id in ("checkout", "merge", "rebase", "delete", "force_delete"):
            assert opt_list.get_option(disabled_id).disabled is True
        await pilot.press("escape")
        await pilot.pause()

        # Create branch "temp-branch" and rename it via local branch menu
        app.vm.create_branch("temp-branch")
        await pilot.pause()

        await _select_ref(app, pilot, "local_branch", "temp-branch")
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "rename")

        assert isinstance(app.screen, InputModal)
        name_input = app.screen.query_one("#input-field-0", Input)
        assert name_input.value == "temp-branch"
        name_input.value = "renamed-branch"
        await pilot.click("#submit-btn")
        await pilot.pause()

        assert not app.vm.local_branch_exists("temp-branch")
        assert app.vm.local_branch_exists("renamed-branch")
        tree = app.query_one("#references-tree", Tree)
        assert _find_ref_node(tree, "local_branch", "renamed-branch") is not None
        assert _find_ref_node(tree, "local_branch", "temp-branch") is None

        # Delete via menu: ConfirmModal defaults focus to #cancel-btn -> Enter cancels safely
        await _select_ref(app, pilot, "local_branch", "renamed-branch")
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "delete")

        assert isinstance(app.screen, ConfirmModal)
        cancel_btn = app.screen.query_one("#cancel-btn", Button)
        assert app.focused is cancel_btn
        await pilot.press("enter")
        await pilot.pause()

        assert not isinstance(app.screen, ConfirmModal)
        assert app.vm.local_branch_exists("renamed-branch")

        # Re-open menu -> Delete -> click #confirm-btn -> branch deleted
        await _select_ref(app, pilot, "local_branch", "renamed-branch")
        await pilot.press("m")
        await pilot.pause()
        await _pick_action(app, pilot, "delete")

        assert isinstance(app.screen, ConfirmModal)
        await pilot.click("#confirm-btn")
        await pilot.pause()

        assert not app.vm.local_branch_exists("renamed-branch")
        assert _find_ref_node(tree, "local_branch", "renamed-branch") is None
        assert all(s.name != "renamed-branch" for s in _collect_ref_selections(app))


@pytest.mark.asyncio
async def test_squash_local_parent_with_symbolic_remote_head(tmp_path, committed_repo):
    repo = committed_repo
    root = Path(repo.path)
    published = repo.head_commit.parents[0]
    repo.repo.create_reference("refs/remotes/origin/main", published)
    repo.repo.create_reference("refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    (root / "third.txt").write_bytes(b"third")
    app = _make_app(root, tmp_path / "config.json")
    async with app.run_test(size=(140, 40)) as pilot:
        app.vm.stage_file("third.txt")
        app.vm.commit_changes("third")
        tip = repo.head_commit.sha
        await pilot.press("2")
        assert app.query_one("#graph-panel", GraphPanel).scroll_to_sha(tip)
        await pilot.pause()
        await pilot.press("m")
        await _pick_action(app, pilot, "squash_parent")
        app.screen.query_one("#input-field-0", Input).value = "combined"
        await pilot.click("#submit-btn")
        await pilot.pause()
        assert repo.head_commit.message.strip() == "combined"
        assert repo.head_commit.parents == [published]
        assert repo.repo[repo.head_commit.sha].tree_id == repo.repo[tip].tree_id

        await pilot.press("2")
        assert app.query_one("#graph-panel", GraphPanel).scroll_to_sha(repo.head_commit.sha)
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        items = app.screen.query_one("#action-menu-list", OptionList)
        assert "squash_parent" not in {item.id for item in items.options}
