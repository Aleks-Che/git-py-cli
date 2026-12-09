"""Unit tests for MainViewModel (both sync and ThreadedTaskRunner modes, zero TUI)."""
from __future__ import annotations

import threading
from pathlib import Path

import pygit2

from git_py_cli.core.repository import RepositoryManager
from git_py_cli.utils.config import load_config, save_config
from git_py_cli.utils.task_runner import ThreadedTaskRunner
from git_py_cli.viewmodels.main_viewmodel import MainViewModel


def _make_vm(tmp_path: Path, *, threaded: bool = False) -> MainViewModel:
    cfg = tmp_path / "config.json"
    runner = ThreadedTaskRunner() if threaded else None
    return MainViewModel(config_path=cfg, task_runner=runner)


def _create_bare_remote(tmp_path: Path) -> Path:
    bare_dir = tmp_path / "remote.git"
    repo = pygit2.init_repository(str(bare_dir), bare=True, initial_head="main")
    repo.free()
    return bare_dir


def test_open_init_close_and_discover(tmp_path: Path) -> None:
    vm = _make_vm(tmp_path)
    repo_events: list[str | None] = []
    vm.repository_changed.connect(repo_events.append)

    repo_dir = tmp_path / "proj"
    assert vm.init_repository(str(repo_dir))
    assert vm.repository_manager() is not None
    assert repo_events[-1] == str(repo_dir)

    cfg = load_config(vm.config_path)
    assert str(repo_dir.resolve()) in cfg["recent_repos"]

    sub = repo_dir / "nested" / "dir"
    sub.mkdir(parents=True)
    vm.close_repository()
    assert vm.repository_manager() is None
    assert repo_events[-1] is None
    assert vm.discover_and_open(sub)
    assert vm.repository_manager() is not None
    vm.shutdown()


def test_commit_undo_redo_and_detail_without_diff(tmp_path: Path, committed_repo) -> None:
    repo_dir = Path(committed_repo.path)
    vm = _make_vm(tmp_path)
    errors: list[str] = []
    details: list[tuple] = []
    vm.error_occurred.connect(errors.append)
    vm.commit_detail_ready.connect(lambda sha, c, files: details.append((sha, c, files)))

    assert vm.open_repository(str(repo_dir))
    f = repo_dir / "hello.txt"
    f.write_text("world\n", encoding="utf-8")
    vm.refresh_state()
    assert any(c.path == "hello.txt" for c in vm.commit_panel_view_model().unstaged_files())

    vm.stage_file("hello.txt")
    assert any(c.path == "hello.txt" for c in vm.commit_panel_view_model().staged_files_detailed())

    vm.commit_panel_view_model().set_commit_summary("Add hello.txt")
    vm.commit_changes()
    assert not errors
    assert vm.can_undo()

    head_sha = vm.repository_manager().head_commit.sha
    vm.select_commit(head_sha)
    assert details
    sha, info, files = details[-1]
    assert sha == head_sha
    assert info is not None and "Add hello.txt" in info.message
    assert any(fc.path == "hello.txt" for fc in files)

    vm.undo()
    assert vm.repository_manager().head_commit.sha != head_sha
    assert vm.can_redo()
    vm.redo()
    assert vm.repository_manager().head_commit.sha == head_sha
    assert not errors
    vm.shutdown()


def test_branches_tags_merge_no_ff_and_revert(tmp_path: Path, committed_repo) -> None:
    repo_dir = Path(committed_repo.path)
    vm = _make_vm(tmp_path)
    errors: list[str] = []
    vm.error_occurred.connect(errors.append)
    assert vm.open_repository(str(repo_dir))

    vm.create_branch("feature")
    assert vm.local_branch_exists("feature")
    vm.checkout_branch("feature")
    assert vm.branch_panel_view_model().current_branch_name() == "feature"

    (repo_dir / "feat.txt").write_text("feat\n", encoding="utf-8")
    vm.refresh_state()
    vm.stage_all_unstaged()
    vm.commit_changes("Feature commit")
    feat_sha = vm.repository_manager().head_commit.sha

    vm.create_tag("v0.1.0", target_sha=feat_sha)
    assert any(t.name == "v0.1.0" for t in vm.branch_panel_view_model().tags())
    vm.delete_tag("v0.1.0")
    assert not any(t.name == "v0.1.0" for t in vm.branch_panel_view_model().tags())
    vm.undo()
    assert any(t.name == "v0.1.0" for t in vm.branch_panel_view_model().tags())

    vm.checkout_branch("main")
    vm.merge_branch("feature", no_ff=True)
    merge_commit = vm.repository_manager().head_commit
    assert len(merge_commit.parents) == 2

    vm.revert_commit(feat_sha)
    assert not (repo_dir / "feat.txt").exists()
    assert not errors
    vm.shutdown()


def test_merge_conflict_detected_and_aborted(tmp_path: Path, committed_repo) -> None:
    repo_dir = Path(committed_repo.path)
    vm = _make_vm(tmp_path)
    conflicts: list[dict | None] = []
    errors: list[str] = []
    vm.conflict_state_changed.connect(conflicts.append)
    vm.error_occurred.connect(errors.append)

    assert vm.open_repository(str(repo_dir))
    target = repo_dir / "README.md"
    target.write_text("base\n", encoding="utf-8")
    vm.refresh_state()
    vm.stage_all_unstaged()
    vm.commit_changes("Base readme")

    vm.create_branch("side")
    vm.checkout_branch("side")
    target.write_text("side change\n", encoding="utf-8")
    vm.refresh_state()
    vm.stage_all_unstaged()
    vm.commit_changes("Side change")

    vm.checkout_branch("main")
    target.write_text("main change\n", encoding="utf-8")
    vm.refresh_state()
    vm.stage_all_unstaged()
    vm.commit_changes("Main change")

    vm.merge_branch("side", no_ff=True)
    assert vm.conflict_state() is not None
    assert vm.conflict_state()["operation"] == "merge"
    assert "README.md" in vm.conflict_state()["conflicting_paths"]
    assert errors

    vm.abort_active_operation()
    assert vm.conflict_state() is None
    assert target.read_text(encoding="utf-8") == "main change\n"
    vm.shutdown()


def test_remote_clone_push_fetch_reset_and_stash(tmp_path: Path, committed_repo) -> None:
    repo_dir = Path(committed_repo.path)
    bare = _create_bare_remote(tmp_path)
    vm = _make_vm(tmp_path)
    errors: list[str] = []
    vm.error_occurred.connect(errors.append)
    assert vm.open_repository(str(repo_dir))

    vm.add_remote("origin", str(bare))
    assert any(r.name == "origin" for r in vm.list_remotes())

    vm.push_changes("origin")
    # Push is a noop for Undo
    assert vm.command_processor().undo_name == "add remote origin"

    clone_dest = tmp_path / "cloned"
    vm.clone_repository(str(bare), str(clone_dest))
    assert Path(vm.repository_manager().path).resolve() == clone_dest.resolve()

    (clone_dest / "hello.txt").write_text("wip edit\n", encoding="utf-8")
    vm.refresh_state()
    vm.stash_push("temp wip")
    assert len(vm.branch_panel_view_model().stash_list()) == 1
    vm.stash_pop(0)
    assert len(vm.branch_panel_view_model().stash_list()) == 0
    assert (clone_dest / "hello.txt").read_text(encoding="utf-8") == "wip edit\n"

    (clone_dest / "hello.txt").write_text("local ahead\n", encoding="utf-8")
    vm.stage_all_unstaged()
    vm.commit_changes("Local ahead commit")
    ahead_sha = vm.repository_manager().head_commit.sha
    vm.reset_local_branch_to_remote("origin/main")
    assert vm.repository_manager().head_commit.sha != ahead_sha
    assert not errors
    vm.shutdown()


def test_delete_file_ignore_and_discard(tmp_path: Path, committed_repo) -> None:
    repo_dir = Path(committed_repo.path)
    vm = _make_vm(tmp_path)
    assert vm.open_repository(str(repo_dir))

    junk = repo_dir / "junk.tmp"
    junk.write_text("trash", encoding="utf-8")
    vm.delete_file_from_disk("junk.tmp")
    assert not junk.exists()
    assert not vm.can_undo()  # bypasses CommandProcessor

    ignored = repo_dir / "secret.log"
    ignored.write_text("log", encoding="utf-8")
    vm.ignore_pattern("secret.log")
    assert "secret.log" in (repo_dir / ".gitignore").read_text(encoding="utf-8")

    cfg = load_config(vm.config_path)
    cfg["use_default_git_credentials"] = False
    cfg["author_name"] = "CLI Tester"
    cfg["author_email"] = "cli@example.com"
    save_config(vm.config_path, cfg)
    vm.stage_all_unstaged()
    vm.commit_changes("Ignore secret.log")
    head = vm.repository_manager().head_commit
    assert head.author_name == "CLI Tester"
    assert head.committer_name == "CLI Tester"
    vm.shutdown()


def test_threaded_runner_and_busy_guard(tmp_path: Path, committed_repo) -> None:
    repo_dir = Path(committed_repo.path)
    done = threading.Event()
    vm = _make_vm(tmp_path, threaded=True)
    vm.busy_changed.connect(lambda busy: done.set() if not busy else None)

    assert vm.open_repository(str(repo_dir))
    done.clear()
    vm.create_branch("threaded-branch")
    assert done.wait(timeout=5.0)

    mgr = RepositoryManager(str(repo_dir))
    try:
        assert any(b.name == "threaded-branch" for b in mgr.branches)
    finally:
        mgr.close()
    vm.shutdown()
