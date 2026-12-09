"""Comprehensive unit tests for :mod:`git_py_cli.viewmodels.commands`."""
from __future__ import annotations

import time
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import (
    DirtyWorkTreeError,
    GitError,
    InvalidRefError,
    MergeConflictError,
    RebaseConflictError,
)
from git_py_cli.core.operations import (
    commit_changes,
    create_branch,
    create_tag,
    is_merge_in_progress,
    is_rebase_in_progress,
    list_remotes,
    revert_head_oid,
    stage_file,
    stash_oid_at,
    stash_push,
)
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.utils.config import save_config
from git_py_cli.viewmodels import commands as commands_module
from git_py_cli.viewmodels.commands import (
    AbortMergeCommand,
    AbortRebaseCommand,
    AbortRevertCommand,
    AddRemoteCommand,
    CheckoutCommand,
    CheckoutCommitCommand,
    CherryPickCommand,
    CommandProcessor,
    CommitCommand,
    CreateBranchCommand,
    CreateTagCommand,
    DeleteBranchCommand,
    DeleteTagCommand,
    DiscardChangesCommand,
    DiscardFileCommand,
    DropCommitCommand,
    EditCommitMessageCommand,
    FetchAndCheckoutCommand,
    FetchCommand,
    GitCommand,
    IgnoreCommand,
    MergeCommand,
    PullCommand,
    PushCommand,
    RebaseCommand,
    RemoveRemoteCommand,
    RenameBranchCommand,
    RepairFileStatusCommand,
    RevertCommand,
    RevertCommitCommand,
    SquashCommitsCommand,
    StashApplyCommand,
    StashDropCommand,
    StashPopCommand,
    StashPushCommand,
    StashPushStagedCommand,
    StashSingleFileCommand,
    StopTrackingCommand,
)

# ----- test helpers ----------------------------------------------------------


class _CounterCommand(GitCommand):
    def __init__(self, counter: list[int], label: str = "inc", *, noop: bool = False) -> None:
        self._counter = counter
        self._label = label
        self.is_noop = noop

    @property
    def name(self) -> str:
        return self._label

    def execute(self) -> None:
        self._counter[0] += 1

    def undo(self) -> None:
        self._counter[0] -= 1


class _FlakyCommand(GitCommand):
    def __init__(self) -> None:
        self.fail_undo = False
        self.fail_redo = False
        self.executions = 0
        self.undos = 0

    @property
    def name(self) -> str:
        return "flaky"

    def execute(self) -> None:
        if self.executions > 0 and self.fail_redo:
            raise GitError("redo blocked")
        self.executions += 1

    def undo(self) -> None:
        if self.fail_undo:
            raise GitError("undo blocked")
        self.undos += 1


class _ConflictedCommand(GitCommand):
    def __init__(self) -> None:
        self._had_conflict_in_execute = False
        self.undone = False

    @property
    def name(self) -> str:
        return "conflicted"

    def execute(self) -> None:
        self._had_conflict_in_execute = True
        raise MergeConflictError("merge conflict", conflicting_paths=["hello.txt"])

    def undo(self) -> None:
        self.undone = True


def _sig(name: str = "Tester", email: str = "tester@example.com") -> pygit2.Signature:
    return pygit2.Signature(name, email, int(time.time()), 0)


def _write_and_commit(
    repo: RepositoryManager,
    rel_path: str,
    content: str,
    message: str,
) -> str:
    root = Path(repo.repo.workdir)
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    stage_file(repo, rel_path)
    info = commit_changes(repo, message, author=_sig(), stage_all=False)
    return info.sha


def _custom_author_config(tmp_path: Path, name: str = "Alice Dev", email: str = "alice@dev.test"):
    cfg = tmp_path / "config.json"
    save_config(
        cfg,
        {
            "use_default_git_credentials": False,
            "author_name": name,
            "author_email": email,
            "command_processor_history_size": 7,
            "discard_file_max_backup_bytes": 16,
        },
    )
    return cfg


# ----- CommandProcessor tests ------------------------------------------------


def test_processor_starts_empty_and_has_isolated_events() -> None:
    p1 = CommandProcessor(max_undo=10)
    p2 = CommandProcessor(max_undo=10)

    assert not p1.can_undo
    assert not p1.can_redo
    assert p1.undo_name is None
    assert p1.redo_name is None
    assert p1.undo() is False
    assert p1.redo() is False

    seen_p1: list[int] = []
    seen_p2: list[int] = []
    p1.stack_changed.connect(lambda: seen_p1.append(1))
    p2.stack_changed.connect(lambda: seen_p2.append(1))

    counter = [0]
    p1.execute(_CounterCommand(counter))
    assert seen_p1 == [1]
    assert seen_p2 == []


def test_processor_execute_undo_redo_and_clear() -> None:
    counter = [0]
    proc = CommandProcessor(max_undo=10)
    stack_events: list[int] = []
    proc.stack_changed.connect(lambda: stack_events.append(1))

    cmd1 = _CounterCommand(counter, "first")
    cmd2 = _CounterCommand(counter, "second")
    proc.execute(cmd1)
    proc.execute(cmd2)
    assert counter[0] == 2
    assert cmd1.timestamp is not None
    assert cmd2.timestamp is not None
    assert proc.can_undo
    assert not proc.can_redo
    assert proc.undo_name == "second"
    assert proc.redo_name is None

    assert proc.undo() is True
    assert counter[0] == 1
    assert proc.undo_name == "first"
    assert proc.redo_name == "second"
    assert proc.can_redo

    assert proc.redo() is True
    assert counter[0] == 2
    assert proc.undo_name == "second"
    assert not proc.can_redo

    # A fresh execute after undo must clear redo stack.
    assert proc.undo() is True
    assert proc.can_redo
    proc.execute(_CounterCommand(counter, "third"))
    assert not proc.can_redo
    assert proc.undo_name == "third"

    proc.clear()
    assert not proc.can_undo
    assert not proc.can_redo
    assert len(stack_events) == 7


def test_processor_max_undo_bounds_and_config_path(tmp_path: Path) -> None:
    cfg = _custom_author_config(tmp_path)
    from_cfg = CommandProcessor(config_path=cfg)
    assert from_cfg.max_undo == 7

    with pytest.raises(TypeError):
        CommandProcessor(max_undo=True)  # type: ignore[arg-type]

    counter = [0]
    proc = CommandProcessor(max_undo=2)
    proc.execute(_CounterCommand(counter, "one"))
    proc.execute(_CounterCommand(counter, "two"))
    proc.execute(_CounterCommand(counter, "three"))

    assert [name for name, _ in proc.undo_entries()] == ["two", "three"]

    proc.undo()
    proc.undo()
    assert [name for name, _ in proc.redo_entries()] == ["three", "two"]

    proc.set_max_undo(1)
    assert proc.max_undo == 1
    assert [name for name, _ in proc.redo_entries()] == ["two"]

    with pytest.raises(TypeError):
        proc.set_max_undo(False)  # type: ignore[arg-type]


def test_processor_is_noop_excluded_from_undo_stack() -> None:
    counter = [0]
    proc = CommandProcessor(max_undo=10)
    proc.execute(_CounterCommand(counter, "real"))
    proc.undo()
    assert proc.can_redo

    proc.execute(_CounterCommand(counter, "noop", noop=True))
    assert counter[0] == 1
    assert not proc.can_undo
    assert not proc.can_redo


def test_processor_error_retention_on_failed_undo_and_redo() -> None:
    proc = CommandProcessor(max_undo=10)
    errors: list[str] = []
    proc.error_occurred.connect(errors.append)

    cmd = _FlakyCommand()
    proc.execute(cmd)
    assert cmd.executions == 1

    # Failed undo keeps the command on the undo stack.
    cmd.fail_undo = True
    assert proc.undo() is False
    assert errors == ["undo blocked"]
    assert proc.can_undo
    assert not proc.can_redo
    assert proc.peek_undo_command() is cmd

    # Retrying undo after clearing the fault succeeds.
    cmd.fail_undo = False
    assert proc.undo() is True
    assert cmd.undos == 1
    assert not proc.can_undo
    assert proc.can_redo

    # Failed redo keeps the command on the redo stack.
    cmd.fail_redo = True
    assert proc.redo() is False
    assert errors == ["undo blocked", "redo blocked"]
    assert not proc.can_undo
    assert proc.can_redo
    assert proc.peek_redo_command() is cmd

    # Retrying redo succeeds.
    cmd.fail_redo = False
    assert proc.redo() is True
    assert cmd.executions == 2
    assert proc.can_undo
    assert not proc.can_redo


def test_processor_snapshot_history_and_entries() -> None:
    counter = [0]
    proc = CommandProcessor(max_undo=10)
    proc.execute(_CounterCommand(counter, "a"))
    proc.execute(_CounterCommand(counter, "b"))
    proc.execute(_CounterCommand(counter, "c"))
    proc.undo()

    snap = proc.snapshot()
    assert snap["can_undo"] is True
    assert snap["can_redo"] is True
    assert snap["undo_name"] == "b"
    assert snap["redo_name"] == "c"
    assert [e["name"] for e in snap["undo"]] == ["a", "b"]
    assert [e["name"] for e in snap["redo"]] == ["c"]
    assert all(isinstance(e["timestamp"], float) for e in snap["undo"])
    assert proc.undo_history() == proc.undo_stack_snapshot() == snap["undo"]
    assert proc.redo_history() == proc.redo_stack_snapshot() == snap["redo"]
    assert [name for name, _ in proc.undo_entries()] == ["a", "b"]
    assert [name for name, _ in proc.redo_entries()] == ["c"]


def test_processor_async_hooks_prepare_and_record() -> None:
    counter = [0]
    proc = CommandProcessor(max_undo=10)

    cmd = _CounterCommand(counter, "async-op")
    cmd.execute()
    proc.record_success(cmd)
    assert proc.undo_name == "async-op"

    prepared_undo = proc.prepare_undo()
    assert prepared_undo is cmd
    prepared_undo.undo()
    proc.record_undo_success(prepared_undo)
    assert not proc.can_undo
    assert proc.redo_name == "async-op"

    prepared_redo = proc.prepare_redo()
    assert prepared_redo is cmd
    prepared_redo.execute()
    proc.record_redo_success(prepared_redo)
    assert proc.undo_name == "async-op"
    assert not proc.can_redo

    other = _CounterCommand(counter, "other")
    with pytest.raises(GitError, match="Undo history changed"):
        proc.record_undo_success(other)
    with pytest.raises(GitError, match="Redo history changed"):
        proc.record_redo_success(other)
    with pytest.raises(ValueError, match="Unknown CommandProcessor action"):
        proc.record_success(other, action="invalid")

    # record_failure pushes conflicted execute onto undo stack and clears redo.
    proc.undo()
    assert proc.can_redo
    conflicted = _ConflictedCommand()
    with pytest.raises(MergeConflictError):
        proc.execute(conflicted)
    assert proc.peek_undo_command() is conflicted
    assert not proc.can_redo

    # Non-conflict failures do not enter the stack.
    proc.clear()
    proc.record_failure(other, GitError("boom"))
    assert not proc.can_undo


# ----- CommitCommand ---------------------------------------------------------


def test_commit_command_execute_undo_redo_and_author_fallback(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg = _custom_author_config(tmp_path, name="Config Author", email="cfg@example.com")
    proc = CommandProcessor(max_undo=10)
    before_sha = committed_repo.head_commit.sha

    root = Path(committed_repo.repo.workdir)
    (root / "note.txt").write_text("hello config\n", encoding="utf-8")
    stage_file(committed_repo, "note.txt")

    with pytest.raises(GitError, match="empty"):
        proc.execute(CommitCommand(committed_repo, "   ", config_path=cfg))

    cmd = CommitCommand(committed_repo, "feat: add note\n\nbody", config_path=cfg)
    assert cmd.name == "commit: feat: add note"
    proc.execute(cmd)

    head = committed_repo.head_commit
    assert head.sha != before_sha
    assert head.author_name == "Config Author"
    assert head.author_email == "cfg@example.com"
    assert head.committer_name == "Config Author"
    assert head.committer_email == "cfg@example.com"
    assert head.committer_time == head.author_time

    assert proc.undo() is True
    assert committed_repo.head_commit.sha == before_sha
    # Soft reset keeps note.txt staged in index.
    assert "note.txt" in committed_repo.repo.index

    assert proc.redo() is True
    assert committed_repo.head_commit.sha != before_sha
    assert committed_repo.head_commit.message.startswith("feat: add note")


def test_commit_command_unborn_head_is_noop(tmp_git_repo: Path, tmp_path: Path) -> None:
    cfg = _custom_author_config(tmp_path)
    repo = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "first.txt").write_text("one\n", encoding="utf-8")
        stage_file(repo, "first.txt")
        proc = CommandProcessor(max_undo=10)
        proc.execute(CommitCommand(repo, "initial", config_path=cfg))
        assert repo.head_commit.message == "initial"
        assert not proc.can_undo
    finally:
        repo.close()


# ----- Branch & Checkout commands --------------------------------------------


def test_branch_create_rename_delete_and_checkout_commands(
    committed_repo: RepositoryManager,
) -> None:
    proc = CommandProcessor(max_undo=20)
    tip = committed_repo.head_commit.sha
    first_sha = committed_repo.get_history(max_count=10)[-1].sha

    # Create branch
    proc.execute(CreateBranchCommand(committed_repo, "feature"))
    assert any(b.name == "feature" and not b.is_remote for b in committed_repo.branches)
    assert proc.undo() is True
    assert not any(b.name == "feature" and not b.is_remote for b in committed_repo.branches)
    assert proc.redo() is True
    assert any(b.name == "feature" and not b.is_remote for b in committed_repo.branches)

    # Checkout branch (dirty tree rejected)
    root = Path(committed_repo.repo.workdir)
    (root / "hello.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(DirtyWorkTreeError):
        proc.execute(CheckoutCommand(committed_repo, "feature"))
    (root / "hello.txt").write_text("hello, world\n", encoding="utf-8")

    proc.execute(CheckoutCommand(committed_repo, "feature"))
    assert committed_repo.repo.head.shorthand == "feature"
    assert proc.undo() is True
    assert committed_repo.repo.head.shorthand == "main"

    # CheckoutCommitCommand (detached HEAD) & CheckoutCommand from detached HEAD
    proc.execute(CheckoutCommitCommand(committed_repo, first_sha))
    assert committed_repo.repo.head_is_detached
    assert committed_repo.head_commit.sha == first_sha

    proc.execute(CheckoutCommand(committed_repo, "feature"))
    assert not committed_repo.repo.head_is_detached
    assert committed_repo.repo.head.shorthand == "feature"
    assert proc.undo() is True
    assert committed_repo.repo.head_is_detached
    assert committed_repo.head_commit.sha == first_sha

    assert proc.undo() is True
    assert not committed_repo.repo.head_is_detached
    assert committed_repo.repo.head.shorthand == "main"

    # Rename branch
    proc.execute(RenameBranchCommand(committed_repo, "feature", "topic"))
    names = {b.name for b in committed_repo.branches if not b.is_remote}
    assert "topic" in names and "feature" not in names
    assert proc.undo() is True
    names = {b.name for b in committed_repo.branches if not b.is_remote}
    assert "feature" in names and "topic" not in names

    # Delete branch
    proc.execute(DeleteBranchCommand(committed_repo, "feature"))
    assert not any(b.name == "feature" and not b.is_remote for b in committed_repo.branches)
    assert proc.undo() is True
    recreated = next(b for b in committed_repo.branches if b.name == "feature" and not b.is_remote)
    assert recreated.target_sha == tip


# ----- Tag commands ----------------------------------------------------------


def test_create_tag_command_lightweight_and_annotated(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg = _custom_author_config(tmp_path, name="Tagger One", email="tagger@example.com")
    proc = CommandProcessor(max_undo=10)
    tip = committed_repo.head_commit.sha

    # Lightweight tag
    proc.execute(CreateTagCommand(committed_repo, "v0.1", tip))
    tags = {t.name: t for t in committed_repo.tags}
    assert "v0.1" in tags and not tags["v0.1"].is_annotated
    assert proc.undo() is True
    assert "v0.1" not in {t.name for t in committed_repo.tags}

    # Annotated tag with author fallback from config_path
    proc.execute(
        CreateTagCommand(committed_repo, "v1.0", tip, message="Release 1.0", config_path=cfg),
    )
    tags = {t.name: t for t in committed_repo.tags}
    assert tags["v1.0"].is_annotated
    assert tags["v1.0"].message.strip() == "Release 1.0"
    assert tags["v1.0"].tagger_name == "Tagger One"
    assert tags["v1.0"].tagger_email == "tagger@example.com"
    assert proc.undo() is True
    assert "v1.0" not in {t.name for t in committed_repo.tags}
    assert proc.redo() is True
    assert "v1.0" in {t.name for t in committed_repo.tags}


def test_delete_tag_command_restores_lightweight_and_annotated_tags(
    committed_repo: RepositoryManager,
) -> None:
    proc = CommandProcessor(max_undo=10)
    tip = committed_repo.head_commit.sha
    first_sha = committed_repo.get_history(max_count=10)[-1].sha

    # Lightweight tag
    create_tag(committed_repo, "lw-tag", first_sha)
    cmd_lw = DeleteTagCommand(committed_repo, "lw-tag")
    assert cmd_lw.name == "delete tag lw-tag"
    proc.execute(cmd_lw)
    assert "lw-tag" not in {t.name for t in committed_repo.tags}

    assert proc.undo() is True
    lw = next(t for t in committed_repo.tags if t.name == "lw-tag")
    assert not lw.is_annotated
    assert lw.target_sha == first_sha

    assert proc.redo() is True
    assert "lw-tag" not in {t.name for t in committed_repo.tags}

    # Annotated tag with explicit tagger timestamp & offset
    tagger = pygit2.Signature("Release Bot", "bot@example.com", 1700000123, 180)
    create_tag(committed_repo, "v2.0", tip, message="Version 2.0", tagger=tagger)
    proc.execute(DeleteTagCommand(committed_repo, "v2.0"))
    assert "v2.0" not in {t.name for t in committed_repo.tags}

    assert proc.undo() is True
    restored = next(t for t in committed_repo.tags if t.name == "v2.0")
    assert restored.is_annotated
    assert restored.target_sha == tip
    assert restored.message == "Version 2.0"
    assert restored.tagger_name == "Release Bot"
    assert restored.tagger_email == "bot@example.com"
    ref = committed_repo.repo.lookup_reference("refs/tags/v2.0")
    raw_tag = committed_repo.repo[ref.target]
    assert raw_tag.tagger.time == 1700000123
    assert raw_tag.tagger.offset == 180

    # Deleting missing tag raises InvalidRefError and does not enter undo stack.
    proc.clear()
    with pytest.raises(InvalidRefError):
        proc.execute(DeleteTagCommand(committed_repo, "no-such-tag"))
    assert not proc.can_undo


# ----- Merge, Rebase, Cherry-Pick, Revert, Drop, Edit, Squash ----------------


def test_merge_command_no_ff_up_to_date_and_conflict_undo(
    committed_repo: RepositoryManager,
) -> None:
    proc = CommandProcessor(max_undo=10)
    base_sha = committed_repo.head_commit.sha

    create_branch(committed_repo, "feat")
    proc.execute(CheckoutCommand(committed_repo, "feat"))
    feat_sha = _write_and_commit(committed_repo, "feat.txt", "feature\n", "add feat")
    proc.execute(CheckoutCommand(committed_repo, "main"))
    proc.clear()

    # no_ff merge of fast-forwardable branch produces a 2-parent merge commit.
    proc.execute(MergeCommand(committed_repo, "feat", no_ff=True))
    merged = committed_repo.head_commit
    assert len(merged.parents) == 2
    assert set(merged.parents) == {base_sha, feat_sha}
    assert proc.can_undo

    # Up-to-date merge is a noop and does not enter undo stack.
    proc.execute(MergeCommand(committed_repo, "feat", no_ff=True))
    assert proc.undo_name == "merge feat"

    # Undo rewinds main back to base_sha.
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == base_sha
    assert not (Path(committed_repo.repo.workdir) / "feat.txt").exists()

    # Conflicting merge stays on undo stack and undo aborts it cleanly.
    _write_and_commit(committed_repo, "hello.txt", "main change\n", "main edit")
    proc.execute(CheckoutCommand(committed_repo, "feat"))
    _write_and_commit(committed_repo, "hello.txt", "feat change\n", "feat edit")
    proc.execute(CheckoutCommand(committed_repo, "main"))
    proc.clear()

    with pytest.raises(MergeConflictError):
        proc.execute(MergeCommand(committed_repo, "feat"))
    assert is_merge_in_progress(committed_repo)
    assert proc.can_undo

    assert proc.undo() is True
    assert not is_merge_in_progress(committed_repo)


def test_rebase_command_execute_and_undo(committed_repo: RepositoryManager) -> None:
    proc = CommandProcessor(max_undo=10)
    create_branch(committed_repo, "topic")
    _write_and_commit(committed_repo, "main_only.txt", "m\n", "main commit")

    proc.execute(CheckoutCommand(committed_repo, "topic"))
    pre_rebase = _write_and_commit(committed_repo, "topic_only.txt", "t\n", "topic commit")
    proc.clear()

    proc.execute(RebaseCommand(committed_repo, "main"))
    assert committed_repo.head_commit.sha != pre_rebase
    assert (Path(committed_repo.repo.workdir) / "main_only.txt").exists()

    assert proc.undo() is True
    assert committed_repo.head_commit.sha == pre_rebase
    assert not (Path(committed_repo.repo.workdir) / "main_only.txt").exists()


def test_cherry_pick_command_auto_commit_and_staged_undo(
    committed_repo: RepositoryManager,
) -> None:
    proc = CommandProcessor(max_undo=10)
    create_branch(committed_repo, "side")
    proc.execute(CheckoutCommand(committed_repo, "side"))
    pick_sha = _write_and_commit(committed_repo, "picked.txt", "picked\n", "side work")
    proc.execute(CheckoutCommand(committed_repo, "main"))
    base_sha = committed_repo.head_commit.sha
    proc.clear()

    # auto_commit=True
    proc.execute(CherryPickCommand(committed_repo, pick_sha, auto_commit=True))
    assert committed_repo.head_commit.sha != base_sha
    assert committed_repo.head_commit.message.strip() == "side work"
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == base_sha

    # Clean worktree file left by mixed reset before testing auto_commit=False
    picked_file = Path(committed_repo.repo.workdir) / "picked.txt"
    if picked_file.exists():
        picked_file.unlink()

    proc.clear()
    proc.execute(CherryPickCommand(committed_repo, pick_sha, auto_commit=False))
    assert committed_repo.head_commit.sha == base_sha
    assert "picked.txt" in committed_repo.repo.index
    assert proc.undo() is True
    assert "picked.txt" not in committed_repo.repo.index


def test_revert_commit_and_revert_commands(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg = _custom_author_config(tmp_path, name="Reverter", email="rev@example.com")
    proc = CommandProcessor(max_undo=10)
    added_sha = _write_and_commit(committed_repo, "extra.txt", "to revert\n", "add extra")

    cmd = RevertCommitCommand(committed_repo, added_sha, config_path=cfg)
    proc.execute(cmd)
    revert_sha = committed_repo.head_commit.sha
    assert revert_sha != added_sha
    assert committed_repo.head_commit.author_name == "Reverter"
    assert not (Path(committed_repo.repo.workdir) / "extra.txt").exists()

    assert proc.undo() is True
    assert committed_repo.head_commit.sha == added_sha
    assert (Path(committed_repo.repo.workdir) / "extra.txt").exists()

    assert proc.redo() is True
    assert committed_repo.head_commit.sha == revert_sha

    # RevertCommand (index-only revert) + undo
    proc.clear()
    sha2 = _write_and_commit(committed_repo, "stage_rev.txt", "x\n", "add stage_rev")
    proc.execute(RevertCommand(committed_repo, sha2))
    assert "stage_rev.txt" not in committed_repo.repo.index
    assert proc.undo() is True
    assert "stage_rev.txt" in committed_repo.repo.index


def test_drop_edit_message_and_squash_commands(committed_repo: RepositoryManager) -> None:
    proc = CommandProcessor(max_undo=20)
    c_a = _write_and_commit(committed_repo, "a.txt", "a\n", "commit A")
    c_b = _write_and_commit(committed_repo, "b.txt", "b\n", "commit B")
    c_c = _write_and_commit(committed_repo, "c.txt", "c\n", "commit C")

    # EditCommitMessageCommand (tip and non-tip)
    proc.execute(EditCommitMessageCommand(committed_repo, c_c, "commit C edited"))
    assert committed_repo.head_commit.message == "commit C edited"
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == c_c

    proc.execute(EditCommitMessageCommand(committed_repo, c_b, "commit B edited"))
    msgs = [c.message for c in committed_repo.get_history(max_count=5)]
    assert "commit B edited" in msgs
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == c_c

    # DropCommitCommand (non-tip commit B)
    proc.execute(DropCommitCommand(committed_repo, c_b))
    assert not (Path(committed_repo.repo.workdir) / "b.txt").exists()
    assert (Path(committed_repo.repo.workdir) / "c.txt").exists()
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == c_c
    assert (Path(committed_repo.repo.workdir) / "b.txt").exists()

    # SquashCommitsCommand (tip range: C + B)
    proc.execute(SquashCommitsCommand(committed_repo, [c_c, c_b], "squashed B+C"))
    assert committed_repo.head_commit.message == "squashed B+C"
    assert committed_repo.head_commit.parents == [c_a]
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == c_c

    # SquashCommitsCommand (non-tip range: B + A)
    proc.execute(SquashCommitsCommand(committed_repo, [c_b, c_a], "squashed A+B"))
    history = committed_repo.get_history(max_count=5)
    assert history[0].message == "commit C"
    assert history[1].message.strip() == "squashed A+B"
    assert proc.undo() is True
    assert committed_repo.head_commit.sha == c_c


# ----- Stash commands --------------------------------------------------------


def test_stash_push_pop_apply_drop_staged_and_single_file(
    committed_repo: RepositoryManager,
) -> None:
    proc = CommandProcessor(max_undo=20)
    root = Path(committed_repo.repo.workdir)

    # StashPushCommand + undo
    (root / "hello.txt").write_text("modified\n", encoding="utf-8")
    (root / "untracked.txt").write_text("new\n", encoding="utf-8")
    proc.execute(StashPushCommand(committed_repo, "my stash"))
    assert len(committed_repo.stash_list) == 1
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert not (root / "untracked.txt").exists()

    assert proc.undo() is True
    assert committed_repo.stash_list == []
    assert (root / "hello.txt").read_text(encoding="utf-8") == "modified\n"
    assert (root / "untracked.txt").read_text(encoding="utf-8") == "new\n"

    # StashPushCommand undo when another stash was pushed later restores ours and keeps theirs.
    proc.clear()
    proc.execute(StashPushCommand(committed_repo, "ours"))
    ours_oid = stash_oid_at(committed_repo, 0)
    (root / "hello.txt").write_text("someone else edited this file\n", encoding="utf-8")
    other_oid = stash_push(committed_repo, "theirs")
    assert proc.undo() is True
    assert len(committed_repo.stash_list) == 1
    assert stash_oid_at(committed_repo, 0) == other_oid
    assert ours_oid != other_oid
    assert (root / "hello.txt").read_text(encoding="utf-8") == "modified\n"
    assert (root / "untracked.txt").read_text(encoding="utf-8") == "new\n"
    (root / "hello.txt").write_text("hello, world\n", encoding="utf-8")
    (root / "untracked.txt").unlink()

    # StashApplyCommand preserves unrelated files and undoes only applied paths.
    (root / "unrelated.txt").write_text("keep me\n", encoding="utf-8")
    proc.execute(StashApplyCommand(committed_repo, 0))
    assert (root / "hello.txt").read_text(encoding="utf-8") == "someone else edited this file\n"
    assert len(committed_repo.stash_list) == 1
    assert proc.undo() is True
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert (root / "unrelated.txt").read_text(encoding="utf-8") == "keep me\n"
    (root / "unrelated.txt").unlink()

    # StashPopCommand + undo restores both worktree and stash entry.
    proc.execute(StashPopCommand(committed_repo, 0))
    assert committed_repo.stash_list == []
    assert (root / "hello.txt").read_text(encoding="utf-8") == "someone else edited this file\n"
    assert proc.undo() is True
    assert len(committed_repo.stash_list) == 1
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"

    # StashDropCommand + undo restores dropped stash.
    proc.execute(StashDropCommand(committed_repo, 0))
    assert committed_repo.stash_list == []
    assert proc.undo() is True
    assert len(committed_repo.stash_list) == 1
    proc.execute(StashDropCommand(committed_repo, 0))
    proc.clear()

    # StashPushStagedCommand + undo
    (root / "hello.txt").write_text("staged change\n", encoding="utf-8")
    stage_file(committed_repo, "hello.txt")
    proc.execute(StashPushStagedCommand(committed_repo, "only staged"))
    assert len(committed_repo.stash_list) == 1
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert proc.undo() is True
    assert committed_repo.stash_list == []
    assert (root / "hello.txt").read_text(encoding="utf-8") == "staged change\n"
    (root / "hello.txt").write_text("hello, world\n", encoding="utf-8")
    stage_file(committed_repo, "hello.txt")

    # StashSingleFileCommand + undo
    _write_and_commit(committed_repo, "second.txt", "v1\n", "add second")
    (root / "second.txt").write_text("dirty second\n", encoding="utf-8")
    proc.execute(StashSingleFileCommand(committed_repo, "second.txt"))
    assert len(committed_repo.stash_list) == 1
    assert "second.txt" in committed_repo.stash_list[0].message
    assert (root / "second.txt").read_text(encoding="utf-8") == "v1\n"
    assert proc.undo() is True
    assert committed_repo.stash_list == []
    assert (root / "second.txt").read_text(encoding="utf-8") == "dirty second\n"


# ----- Discard, Ignore, StopTracking, RepairFileStatus -----------------------


def test_discard_file_and_discard_changes_commands(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg = _custom_author_config(tmp_path)  # discard_file_max_backup_bytes = 16
    proc = CommandProcessor(max_undo=10)
    root = Path(committed_repo.repo.workdir)

    # Tracked file discard
    (root / "hello.txt").write_text("temp edit\n", encoding="utf-8")
    proc.execute(DiscardFileCommand(committed_repo, "hello.txt", config_path=cfg))
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"

    # Untracked file within limit -> backup & restore on undo
    untracked = root / "draft.txt"
    untracked.write_bytes(b"small draft")
    proc.execute(DiscardFileCommand(committed_repo, "draft.txt", config_path=cfg))
    assert not untracked.exists()
    assert proc.undo() is True
    assert untracked.read_bytes() == b"small draft"

    # Untracked file exceeding backup limit -> GitError, file kept
    big = root / "big.bin"
    big.write_bytes(b"x" * 64)
    with pytest.raises(GitError, match="backup limit"):
        proc.execute(DiscardFileCommand(committed_repo, "big.bin", config_path=cfg))
    assert big.exists()
    big.unlink()
    untracked.unlink()

    # DiscardChangesCommand is_noop=True and resets tracked edits
    proc.clear()
    (root / "hello.txt").write_text("discard all\n", encoding="utf-8")
    proc.execute(DiscardChangesCommand(committed_repo))
    assert (root / "hello.txt").read_text(encoding="utf-8") == "hello, world\n"
    assert not proc.can_undo


def test_ignore_command_execute_undo_and_duplicate(committed_repo: RepositoryManager) -> None:
    proc = CommandProcessor(max_undo=10)
    root = Path(committed_repo.repo.workdir)
    gi = root / ".gitignore"

    proc.execute(IgnoreCommand(committed_repo, "*.log"))
    assert "*.log" in gi.read_text(encoding="utf-8").splitlines()
    assert proc.can_undo

    assert proc.undo() is True
    assert "*.log" not in gi.read_text(encoding="utf-8").splitlines()

    # Re-adding an already present pattern is a noop.
    proc.execute(IgnoreCommand(committed_repo, "*.tmp"))
    proc.clear()
    proc.execute(IgnoreCommand(committed_repo, "*.tmp"))
    assert not proc.can_undo
    assert "*.tmp" in gi.read_text(encoding="utf-8").splitlines()


def test_stop_tracking_command_execute_undo_redo(committed_repo: RepositoryManager) -> None:
    proc = CommandProcessor(max_undo=10)
    root = Path(committed_repo.repo.workdir)

    _write_and_commit(committed_repo, "secret.log", "keep disk copy\n", "track secret")
    _write_and_commit(committed_repo, ".gitignore", "*.log\n", "ignore logs")

    cmd = StopTrackingCommand(committed_repo, ["secret.log"])
    assert cmd.name == "stop tracking secret.log"
    proc.execute(cmd)

    committed_repo.repo.index.read(force=True)
    assert "secret.log" not in committed_repo.repo.index
    assert (root / "secret.log").read_text(encoding="utf-8") == "keep disk copy\n"

    assert proc.undo() is True
    committed_repo.repo.index.read(force=True)
    assert "secret.log" in committed_repo.repo.index

    assert proc.redo() is True
    committed_repo.repo.index.read(force=True)
    assert "secret.log" not in committed_repo.repo.index


def test_repair_file_status_command_is_noop(
    committed_repo: RepositoryManager,
    make_stale_index,
) -> None:
    paths = make_stale_index(committed_repo)
    proc = CommandProcessor(max_undo=10)

    cmd = RepairFileStatusCommand(committed_repo, paths)
    assert cmd.is_noop is True
    proc.execute(cmd)

    assert not proc.can_undo
    assert committed_repo.get_raw_status() == {}


# ----- Remotes, Push/Fetch noop, Pull, FetchAndCheckout ----------------------


def test_remote_commands_push_fetch_pull_and_fetch_checkout(tmp_path: Path) -> None:
    bare_path = tmp_path / "origin.git"
    bare = pygit2.init_repository(str(bare_path), bare=True, initial_head="main")
    bare.free()

    local1_path = tmp_path / "local1"
    local2_path = tmp_path / "local2"
    mgr1 = RepositoryManager()
    mgr1.init(str(local1_path), initial_head="main")
    mgr2: RepositoryManager | None = None
    try:
        proc = CommandProcessor(max_undo=20)

        # AddRemoteCommand & RemoveRemoteCommand
        proc.execute(AddRemoteCommand(mgr1, "origin", str(bare_path)))
        assert [r.name for r in list_remotes(mgr1)] == ["origin"]
        assert proc.undo() is True
        assert list_remotes(mgr1) == []
        assert proc.redo() is True
        assert [r.name for r in list_remotes(mgr1)] == ["origin"]

        proc.execute(RemoveRemoteCommand(mgr1, "origin"))
        assert list_remotes(mgr1) == []
        assert proc.undo() is True
        restored_remote = list_remotes(mgr1)[0]
        assert restored_remote.name == "origin"
        assert restored_remote.url == str(bare_path)

        # PushCommand is_noop=True
        _write_and_commit(mgr1, "a.txt", "v1\n", "init commit")
        proc.clear()
        proc.execute(PushCommand(mgr1, "origin", "refs/heads/main:refs/heads/main"))
        assert not proc.can_undo

        # Clone into mgr2 and test Fetch / Pull / FetchAndCheckout
        mgr2 = RepositoryManager()
        mgr2.clone(str(bare_path), str(local2_path))
        proc2 = CommandProcessor(max_undo=20)

        # Push a second commit from mgr1 and a feature branch
        c2_sha = _write_and_commit(mgr1, "b.txt", "v2\n", "second commit")
        proc.execute(PushCommand(mgr1, "origin", "refs/heads/main:refs/heads/main"))

        create_branch(mgr1, "remote-feat")
        proc.execute(CheckoutCommand(mgr1, "remote-feat"))
        feat_sha = _write_and_commit(mgr1, "rf.txt", "rf\n", "remote feature")
        proc.execute(
            PushCommand(mgr1, "origin", "refs/heads/remote-feat:refs/heads/remote-feat"),
        )

        # FetchCommand is_noop=True
        proc2.execute(FetchCommand(mgr2, "origin"))
        assert not proc2.can_undo

        # PullCommand + undo
        pre_pull = mgr2.head_commit.sha
        proc2.execute(PullCommand(mgr2, "origin"))
        assert mgr2.head_commit.sha == c2_sha
        assert proc2.undo() is True
        assert mgr2.head_commit.sha == pre_pull
        assert proc2.redo() is True
        assert mgr2.head_commit.sha == c2_sha

        # FetchAndCheckoutCommand + undo
        proc2.clear()
        proc2.execute(FetchAndCheckoutCommand(mgr2, "origin/remote-feat"))
        assert mgr2.repo.head.shorthand == "remote-feat"
        assert mgr2.head_commit.sha == feat_sha
        assert proc2.undo() is True
        assert mgr2.repo.head.shorthand == "main"
        assert not any(b.name == "remote-feat" and not b.is_remote for b in mgr2.branches)
    finally:
        mgr1.close()
        if mgr2 is not None:
            mgr2.close()


# ----- AbortMerge / AbortRebase / AbortRevert --------------------------------


def test_abort_merge_rebase_revert_commands_are_noop(
    committed_repo: RepositoryManager,
) -> None:
    proc = CommandProcessor(max_undo=10)

    # 1. Merge conflict -> AbortMergeCommand
    create_branch(committed_repo, "conflict-br")
    _write_and_commit(committed_repo, "hello.txt", "main branch version\n", "main edit")
    proc.execute(CheckoutCommand(committed_repo, "conflict-br"))
    _write_and_commit(committed_repo, "hello.txt", "branch version\n", "branch edit")
    proc.execute(CheckoutCommand(committed_repo, "main"))
    proc.clear()

    with pytest.raises(MergeConflictError):
        proc.execute(MergeCommand(committed_repo, "conflict-br"))
    assert is_merge_in_progress(committed_repo)

    proc.clear()
    abort_m = AbortMergeCommand(committed_repo)
    assert abort_m.is_noop is True
    assert abort_m.name == "abort merge"
    proc.execute(abort_m)
    assert not is_merge_in_progress(committed_repo)
    assert not proc.can_undo

    # 2. Rebase conflict -> AbortRebaseCommand
    proc.execute(CheckoutCommand(committed_repo, "conflict-br"))
    proc.clear()
    with pytest.raises(RebaseConflictError):
        proc.execute(RebaseCommand(committed_repo, "main"))
    assert is_rebase_in_progress(committed_repo)

    abort_rb = AbortRebaseCommand(committed_repo)
    assert abort_rb.is_noop is True
    assert abort_rb.name == "abort rebase"
    proc.execute(abort_rb)
    assert not is_rebase_in_progress(committed_repo)
    assert not proc.can_undo

    # 3. Revert conflict -> AbortRevertCommand
    proc.execute(CheckoutCommand(committed_repo, "main"))
    c_mid = _write_and_commit(committed_repo, "hello.txt", "middle\n", "middle edit")
    _write_and_commit(committed_repo, "hello.txt", "latest conflicting\n", "latest edit")
    proc.clear()

    with pytest.raises(MergeConflictError):
        proc.execute(RevertCommitCommand(committed_repo, c_mid))
    assert revert_head_oid(committed_repo) is not None

    abort_rv = AbortRevertCommand(committed_repo)
    assert abort_rv.is_noop is True
    assert abort_rv.name == "abort revert"
    proc.execute(abort_rv)
    assert revert_head_oid(committed_repo) is None
    assert not proc.can_undo


# ----- Undo safety guards ----------------------------------------------------


def test_undo_safety_guards_preserve_external_changes(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> None:
    cfg = _custom_author_config(tmp_path)
    proc = CommandProcessor(max_undo=10)
    errors: list[str] = []
    proc.error_occurred.connect(errors.append)
    root = Path(committed_repo.repo.workdir)

    # 1. RevertCommitCommand refuses undo if HEAD moved externally.
    c_added = _write_and_commit(committed_repo, "guard.txt", "content\n", "add guard")
    proc.execute(RevertCommitCommand(committed_repo, c_added, config_path=cfg))
    _write_and_commit(committed_repo, "later.txt", "newer\n", "external commit")
    assert proc.undo() is False
    assert errors and "HEAD has moved" in errors[-1]
    assert proc.can_undo

    # 2. DiscardFileCommand refuses to overwrite an externally recreated file on undo.
    proc.clear()
    errors.clear()
    temp_file = root / "temp_untracked.txt"
    temp_file.write_bytes(b"original")
    proc.execute(DiscardFileCommand(committed_repo, "temp_untracked.txt", max_backup_bytes=32))
    assert not temp_file.exists()
    temp_file.write_bytes(b"newer external content")
    assert proc.undo() is False
    assert temp_file.read_bytes() == b"newer external content"
    assert errors
    temp_file.unlink()

    # 3. CreateTagCommand refuses to delete a tag replaced externally.
    proc.clear()
    errors.clear()
    tip = committed_repo.head_commit.sha
    first_sha = committed_repo.get_history(max_count=10)[-1].sha
    proc.execute(CreateTagCommand(committed_repo, "v-guard", tip))
    committed_repo.repo.lookup_reference("refs/tags/v-guard").delete()
    create_tag(committed_repo, "v-guard", first_sha)
    assert proc.undo() is False
    assert errors and "changed after creation" in errors[-1]
    assert any(t.name == "v-guard" and t.target_sha == first_sha for t in committed_repo.tags)


# ----- Scope exclusion check -------------------------------------------------


def test_excluded_commands_are_not_exported() -> None:
    excluded = (
        "StageDiffLineCommand",
        "UnstageDiffLineCommand",
        "SaveFileCommand",
        "ResolveConflictCommand",
        "CompleteMergeCommand",
        "ContinueRebaseCommand",
    )
    for name in excluded:
        assert not hasattr(commands_module, name), f"Excluded command {name} must not exist"


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("ignored", [False, True])
def test_checkout_preserves_colliding_local_file(committed_repo, detached, ignored):
    repo = committed_repo
    root = Path(repo.path)
    start = repo.head_commit.sha
    create_branch(repo, "topic")
    CheckoutCommand(repo, "topic").execute()
    target = _write_and_commit(repo, "draft.txt", "branch version", "add draft")
    CheckoutCommand(repo, "main").execute()
    if ignored:
        (root / ".gitignore").write_text("draft.txt\n", encoding="utf-8")
    (root / "draft.txt").write_bytes(b"local only")

    cmd = CheckoutCommitCommand(repo, target) if detached else CheckoutCommand(repo, "topic")
    with pytest.raises(DirtyWorkTreeError):
        cmd.execute()
    assert repo.head_commit.sha == start
    assert repo.repo.head.shorthand == "main"
    assert (root / "draft.txt").read_bytes() == b"local only"
    assert "draft.txt" not in repo.repo.index


@pytest.mark.parametrize("detached", [False, True])
def test_checkout_undo_rejects_later_edits_and_branch_switch(committed_repo, detached):
    repo = committed_repo
    file = Path(repo.path) / "hello.txt"
    parent = repo.head_commit.parents[0]
    create_branch(repo, "topic", parent)
    cmd = CheckoutCommitCommand(repo, parent) if detached else CheckoutCommand(repo, "topic")
    proc = CommandProcessor(max_undo=2)
    proc.execute(cmd)
    file.write_bytes(b"later edit")
    assert not proc.undo()
    assert proc.peek_undo_command() is cmd
    assert file.read_bytes() == b"later edit"
    assert repo.head_commit.sha == parent
    create_branch(repo, "other", parent)
    repo.repo.set_head("refs/heads/other")
    assert not proc.undo()
    assert repo.repo.head.shorthand == "other"


def test_commit_undo_refuses_external_commit_and_other_branch(committed_repo):
    repo = committed_repo
    cmd = CommitCommand(repo, "ours", author=_sig())
    cmd.execute()
    create_branch(repo, "other")
    repo.repo.set_head("refs/heads/other")
    with pytest.raises(GitError):
        cmd.undo()
    assert repo.head_commit.sha == cmd.commit_sha
    repo.repo.set_head("refs/heads/main")
    external = _write_and_commit(repo, "external.txt", "new", "another commit")
    with pytest.raises(GitError):
        cmd.undo()
    assert repo.head_commit.sha == external


def test_commit_redo_restores_oid_and_rejects_changed_index(committed_repo, tmp_path):
    repo = committed_repo
    file = Path(repo.path) / "hello.txt"
    file.write_bytes(b"selected version")
    stage_file(repo, "hello.txt")
    config = _custom_author_config(tmp_path)
    cmd = CommitCommand(repo, "original", config_path=config)
    proc = CommandProcessor(max_undo=2)
    proc.execute(cmd)
    original = repo.head_commit.sha
    assert proc.undo()
    file.write_bytes(b"new staged version")
    stage_file(repo, "hello.txt")
    assert not proc.redo()
    assert proc.peek_redo_command() is cmd
    assert repo.repo[repo.repo.index["hello.txt"].id].data == b"new staged version"
    file.write_bytes(b"selected version")
    stage_file(repo, "hello.txt")
    file.write_bytes(b"later unstaged draft")
    _custom_author_config(tmp_path, name="Different Author")
    assert proc.redo()
    assert repo.head_commit.sha == original
    assert file.read_bytes() == b"later unstaged draft"


def test_discard_preserves_partial_stage_and_guards_undo_and_redo(committed_repo):
    repo = committed_repo
    file = Path(repo.path) / "hello.txt"
    file.write_bytes(b"staged")
    stage_file(repo, "hello.txt")
    file.write_bytes(b"unstaged")
    proc = CommandProcessor(max_undo=2)
    cmd = DiscardFileCommand(repo, "hello.txt")
    proc.execute(cmd)
    assert file.read_bytes() == b"staged"
    assert repo.repo[repo.repo.index["hello.txt"].id].data == b"staged"
    file.write_bytes(b"more work")
    assert not proc.undo()
    assert file.read_bytes() == b"more work"
    file.write_bytes(b"staged")
    assert proc.undo()
    assert file.read_bytes() == b"unstaged"
    file.write_bytes(b"yet more work")
    assert not proc.redo()
    assert file.read_bytes() == b"yet more work"


@pytest.mark.parametrize("command", [StashApplyCommand, StashPopCommand])
@pytest.mark.parametrize("changed", ["tracked", "new", "index"])
def test_stash_undo_preflights_every_path(committed_repo, command, changed):
    repo = committed_repo
    root = Path(repo.path)
    tracked = root / "hello.txt"
    new = root / "new.txt"
    tracked.write_bytes(b"from stash")
    new.write_bytes(b"untracked stash")
    oid = stash_push(repo)
    proc = CommandProcessor(max_undo=2)
    cmd = command(repo)
    proc.execute(cmd)
    if changed == "new":
        new.write_bytes(b"later")
    else:
        tracked.write_bytes(b"later")
        if changed == "index":
            stage_file(repo, "hello.txt")
            tracked.write_bytes(b"from stash")
    before = (tracked.read_bytes(), new.read_bytes(), repo.repo.index["hello.txt"].id)
    assert not proc.undo()
    assert proc.peek_undo_command() is cmd
    assert (tracked.read_bytes(), new.read_bytes(), repo.repo.index["hello.txt"].id) == before
    assert stash_oid_at(repo, 0) == (oid if command is StashApplyCommand else None)


@pytest.mark.parametrize("mode", ["all", "staged", "single"])
def test_undo_stash_push_by_oid_preserves_newer_stash(committed_repo, mode):
    repo = committed_repo
    file = Path(repo.path) / "hello.txt"
    file.write_bytes(b"original staged")
    stage_file(repo, "hello.txt")
    cmd = {
        "all": StashPushCommand(repo),
        "staged": StashPushStagedCommand(repo),
        "single": StashSingleFileCommand(repo, "hello.txt"),
    }[mode]
    cmd.execute()
    file.write_bytes(b"newer draft")
    newer = stash_push(repo, "newer")
    cmd.undo()
    assert file.read_bytes() == b"original staged"
    assert repo.repo[repo.repo.index["hello.txt"].id].data == b"original staged"
    assert [entry.sha for entry in repo.stash_list] == [newer]
