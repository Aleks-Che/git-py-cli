"""Unit tests for :class:`git_py_cli.viewmodels.commit_panel_viewmodel.CommitPanelViewModel`."""
from __future__ import annotations

import threading
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.models import FileChange, FileStatus
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.utils.task_runner import ThreadedTaskRunner
from git_py_cli.viewmodels import commit_panel_viewmodel as cpvm_mod
from git_py_cli.viewmodels.commit_panel_viewmodel import CommitPanelViewModel

# ----- lifecycle / binding -------------------------------------------------


def test_set_repository_clears_state_and_drafts(committed_repo: RepositoryManager) -> None:
    vm = CommitPanelViewModel()
    vm.set_commit_summary("old summary")
    vm.set_commit_description("old body")

    summaries: list[str] = []
    descriptions: list[str] = []
    messages: list[str] = []
    errors: list[str] = []
    vm.commit_summary_changed.connect(summaries.append)
    vm.commit_description_changed.connect(descriptions.append)
    vm.commit_message_changed.connect(messages.append)
    vm.error_occurred.connect(errors.append)

    vm.set_repository(committed_repo)

    assert vm.repository_manager() is committed_repo
    assert vm.file_changes() == []
    assert vm.staged_files() == []
    assert vm.unstaged_files() == []
    assert vm.staged_files_detailed() == []
    assert vm.raw_status() == {}
    assert vm.commit_summary() == ""
    assert vm.commit_description() == ""
    assert vm.combined_commit_message() == ""
    assert vm.has_commit_input() is False
    assert summaries == [""]
    assert descriptions == [""]
    assert messages == [""]
    assert errors == []


def test_set_repository_none_and_refresh_false(committed_repo: RepositoryManager) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "untracked.txt").write_text("hi\n", encoding="utf-8")

    vm = CommitPanelViewModel()
    changes_fired = 0

    def _count() -> None:
        nonlocal changes_fired
        changes_fired += 1

    vm.file_changes_changed.connect(_count)
    vm.set_repository(committed_repo, refresh=False)
    assert changes_fired == 0
    assert vm.file_changes() == []

    vm.refresh_status()
    assert changes_fired == 1
    assert [c.path for c in vm.file_changes()] == ["untracked.txt"]

    vm.set_repository(None)
    assert changes_fired == 2
    assert vm.file_changes() == []
    assert vm.staged_files() == []


# ----- status classification & partial staging -----------------------------


def test_status_distinguishes_untracked_unstaged_and_staged(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    root = Path(committed_repo.path)
    (root / "untracked.txt").write_text("new\n", encoding="utf-8")
    (root / "hello.txt").write_text("modified\n", encoding="utf-8")

    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo)

    assert {c.path: c.status for c in vm.unstaged_files()} == {
        "hello.txt": FileStatus.MODIFIED,
        "untracked.txt": FileStatus.UNTRACKED,
    }
    assert vm.unstaged_paths() == ["hello.txt", "untracked.txt"]
    assert vm.staged_files() == []
    assert vm.staged_paths_set() == set()
    assert vm.staged_files_detailed() == []

    vm.stage_file("untracked.txt")
    assert vm.staged_files() == ["untracked.txt"]
    assert vm.staged_paths_set() == {"untracked.txt"}
    assert vm.staged_files_detailed() == [FileChange("untracked.txt", FileStatus.NEW)]
    assert vm.unstaged_files() == [FileChange("hello.txt", FileStatus.MODIFIED)]


def test_partial_staged_file_appears_in_both_staged_and_unstaged_lists(
    committed_repo: RepositoryManager,
) -> None:
    """A file staged once and then modified again must appear in BOTH lists."""
    assert committed_repo.path is not None
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("staged version\n", encoding="utf-8")
    (root / "brand_new.txt").write_text("v1\n", encoding="utf-8")

    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo)
    vm.stage_file("hello.txt")
    vm.stage_file("brand_new.txt")

    # Edit both files again in the worktree without re-staging.
    (root / "hello.txt").write_text("worktree version\n", encoding="utf-8")
    (root / "brand_new.txt").write_text("v2\n", encoding="utf-8")
    vm.refresh_status()

    staged_map = {c.path: c.status for c in vm.staged_files_detailed()}
    unstaged_map = {c.path: c.status for c in vm.unstaged_files()}

    assert staged_map == {
        "brand_new.txt": FileStatus.NEW,
        "hello.txt": FileStatus.MODIFIED,
    }
    assert unstaged_map == {
        "brand_new.txt": FileStatus.MODIFIED,
        "hello.txt": FileStatus.MODIFIED,
    }
    assert vm.staged_files() == ["brand_new.txt", "hello.txt"]
    assert vm.unstaged_paths() == ["brand_new.txt", "hello.txt"]

    raw = vm.raw_status()
    assert raw["hello.txt"] & pygit2.GIT_STATUS_INDEX_MODIFIED
    assert raw["hello.txt"] & pygit2.GIT_STATUS_WT_MODIFIED
    assert raw["brand_new.txt"] & pygit2.GIT_STATUS_INDEX_NEW
    assert raw["brand_new.txt"] & pygit2.GIT_STATUS_WT_MODIFIED


# ----- stage_file / unstage_file / stage_all / unstage_all -----------------


def test_stage_and_unstage_file_round_trip_and_persistence(
    tmp_git_repo: Path,
) -> None:
    (tmp_git_repo / "new.txt").write_text("n\n", encoding="utf-8")
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        vm = CommitPanelViewModel()
        vm.set_repository(mgr)

        staged_events: list[list[str]] = []
        vm.staged_files_changed.connect(staged_events.append)

        vm.stage_file("new.txt")
        assert staged_events[-1] == ["new.txt"]
        assert vm.staged_files() == ["new.txt"]

        fresh = pygit2.Repository(str(tmp_git_repo))
        try:
            assert "new.txt" in fresh.index
        finally:
            fresh.free()

        vm.unstage_file("new.txt")
        assert staged_events[-1] == []
        assert vm.staged_files() == []

        fresh2 = pygit2.Repository(str(tmp_git_repo))
        try:
            assert "new.txt" not in fresh2.index
        finally:
            fresh2.free()
    finally:
        mgr.close()


def test_stage_and_unstage_deleted_tracked_file(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").unlink()

    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo)
    assert vm.unstaged_files() == [FileChange("hello.txt", FileStatus.DELETED)]

    vm.stage_file("hello.txt")
    assert vm.staged_files() == ["hello.txt"]
    assert vm.staged_files_detailed() == [FileChange("hello.txt", FileStatus.DELETED)]
    assert vm.unstaged_files() == []

    vm.unstage_file("hello.txt")
    assert vm.staged_files() == []
    assert vm.unstaged_files() == [FileChange("hello.txt", FileStatus.DELETED)]


def test_unstage_tracked_modified_restores_head_entry(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    (Path(committed_repo.path) / "hello.txt").write_text("changed\n", encoding="utf-8")
    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo)

    vm.stage_file("hello.txt")
    assert vm.staged_files() == ["hello.txt"]

    vm.unstage_file("hello.txt")
    assert vm.staged_files() == []
    assert vm.unstaged_files() == [FileChange("hello.txt", FileStatus.MODIFIED)]


def test_stage_all_and_unstage_all_delegate_to_batched_core_operations(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert committed_repo.path is not None
    root = Path(committed_repo.path)
    (root / "hello.txt").write_text("edited\n", encoding="utf-8")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "b.txt").write_text("b\n", encoding="utf-8")

    stage_batches: list[list[str]] = []
    unstage_batches: list[list[str]] = []
    real_stage_files = cpvm_mod.op_stage_files
    real_unstage_files = cpvm_mod.op_unstage_files

    def _spy_stage_files(repo: RepositoryManager, paths: list[str]) -> None:
        stage_batches.append(list(paths))
        real_stage_files(repo, paths)

    def _spy_unstage_files(repo: RepositoryManager, paths: list[str]) -> None:
        unstage_batches.append(list(paths))
        real_unstage_files(repo, paths)

    monkeypatch.setattr(cpvm_mod, "op_stage_files", _spy_stage_files)
    monkeypatch.setattr(cpvm_mod, "op_unstage_files", _spy_unstage_files)

    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo)

    vm.stage_all()
    assert stage_batches == [["a.txt", "b.txt", "hello.txt"]]
    assert vm.staged_files() == ["a.txt", "b.txt", "hello.txt"]
    assert vm.unstaged_paths() == []

    # Calling stage_all again when nothing is unstaged is a no-op.
    vm.stage_all()
    assert len(stage_batches) == 1

    vm.unstage_all()
    assert unstage_batches == [["a.txt", "b.txt", "hello.txt"]]
    assert vm.staged_files() == []
    assert vm.unstaged_paths() == ["a.txt", "b.txt", "hello.txt"]

    # Calling unstage_all again when nothing is staged is a no-op.
    vm.unstage_all()
    assert len(unstage_batches) == 1


# ----- commit drafts & preservation on refresh -----------------------------


def test_commit_summary_description_combined_and_clear() -> None:
    vm = CommitPanelViewModel()
    summaries: list[str] = []
    descriptions: list[str] = []
    combined: list[str] = []
    vm.commit_summary_changed.connect(summaries.append)
    vm.commit_description_changed.connect(descriptions.append)
    vm.commit_message_changed.connect(combined.append)

    assert vm.has_commit_input() is False
    vm.set_commit_summary("feat: add TUI")
    assert vm.commit_summary() == "feat: add TUI"
    assert vm.combined_commit_message() == "feat: add TUI"
    assert vm.has_commit_input() is True

    # Unchanged value must not emit again.
    vm.set_commit_summary("feat: add TUI")
    assert summaries == ["feat: add TUI"]

    # Whitespace-only description does not append blank lines.
    vm.set_commit_description("   \n  ")
    assert vm.combined_commit_message() == "feat: add TUI"

    vm.set_commit_description("Detailed body line.")
    assert vm.commit_description() == "Detailed body line."
    assert vm.combined_commit_message() == "feat: add TUI\n\nDetailed body line."
    assert descriptions == ["   \n  ", "Detailed body line."]
    assert combined[-1] == "feat: add TUI\n\nDetailed body line."

    vm.clear_commit_message()
    assert vm.commit_summary() == ""
    assert vm.commit_description() == ""
    assert vm.combined_commit_message() == ""
    assert vm.has_commit_input() is False


def test_apply_status_data_and_refresh_preserve_commit_drafts(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo)
    vm.set_commit_summary("WIP draft title")
    vm.set_commit_description("Keep this paragraph across refreshes.")

    # Direct apply_status_data must not touch drafts.
    vm.apply_status_data(
        [FileChange("hello.txt", FileStatus.MODIFIED)],
        set(),
        {"hello.txt": int(pygit2.GIT_STATUS_WT_MODIFIED)},
    )
    assert vm.commit_summary() == "WIP draft title"
    assert vm.commit_description() == "Keep this paragraph across refreshes."
    assert (
        vm.combined_commit_message()
        == "WIP draft title\n\nKeep this paragraph across refreshes."
    )

    # Full refresh_status must also preserve drafts.
    (Path(committed_repo.path) / "hello.txt").write_text("another edit\n", encoding="utf-8")
    vm.refresh_status()
    assert vm.commit_summary() == "WIP draft title"
    assert vm.commit_description() == "Keep this paragraph across refreshes."
    assert vm.unstaged_paths() == ["hello.txt"]


def test_background_status_compute_and_apply_preserves_drafts(
    committed_repo: RepositoryManager,
) -> None:
    assert committed_repo.path is not None
    repo_path = committed_repo.path
    (Path(repo_path) / "hello.txt").write_text("bg edit\n", encoding="utf-8")

    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo, refresh=False)
    vm.set_commit_summary("keep me")
    vm.set_commit_description("body too")

    done = threading.Event()
    vm.file_changes_changed.connect(done.set)

    def _worker() -> tuple[list[FileChange], set[str], dict[str, int]]:
        worker_repo = RepositoryManager(repo_path)
        try:
            return CommitPanelViewModel._compute_status_data(worker_repo)
        finally:
            worker_repo.close()

    with ThreadedTaskRunner() as runner:
        runner.submit_read(
            _worker,
            on_success=lambda data: vm.apply_status_data(*data),
        )
        assert done.wait(timeout=5.0)

    assert vm.unstaged_paths() == ["hello.txt"]
    assert vm.commit_summary() == "keep me"
    assert vm.commit_description() == "body too"


# ----- error paths ---------------------------------------------------------


@pytest.mark.parametrize("bad_path", ["", "does-not-exist.txt"])
def test_stage_unknown_file_emits_error(tmp_git_repo: Path, bad_path: str) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        vm = CommitPanelViewModel()
        vm.set_repository(mgr)
        errors: list[str] = []
        vm.error_occurred.connect(errors.append)

        vm.stage_file(bad_path)
        assert len(errors) == 1
        assert "Failed to stage" in errors[0]
    finally:
        mgr.close()


def test_unstage_unknown_file_is_quiet_noop(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        vm = CommitPanelViewModel()
        vm.set_repository(mgr)
        errors: list[str] = []
        vm.error_occurred.connect(errors.append)

        vm.unstage_file("never-added.txt")
        assert errors == []
        assert vm.staged_files() == []
    finally:
        mgr.close()


def test_deleted_index_surfaces_error_on_refresh(
    committed_repo: RepositoryManager,
) -> None:
    index_path = Path(committed_repo.repo.path) / "index"
    index_path.unlink()

    vm = CommitPanelViewModel()
    vm.set_repository(committed_repo, refresh=False)
    errors: list[str] = []
    vm.error_occurred.connect(errors.append)

    vm.refresh_status()
    assert len(errors) == 1
    assert "index" in errors[0].lower()
    assert vm.file_changes() == []
