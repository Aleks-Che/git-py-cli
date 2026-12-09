"""Tests for :class:`git_py_cli.core.repository.RepositoryManager`."""
from __future__ import annotations

import time
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.exceptions import (
    AuthError,
    GitError,
    InvalidRefError,
    NetworkError,
    RepositoryNotFoundError,
)
from git_py_cli.core.models import (
    BranchInfo,
    CommitInfo,
    FileChange,
    FileStatus,
)
from git_py_cli.core.operations import (
    _clone_via_cli,
    _extract_repo_name,
    commit_changes,
    push,
    stash_push,
)
from git_py_cli.core.repository import RepositoryManager

# ----- lifecycle -----------------------------------------------------------


def test_open_existing_repo(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager()
    try:
        mgr.open(str(tmp_git_repo))
        assert mgr.is_open
        assert mgr.path == str(tmp_git_repo)
        assert mgr.repo is not None
    finally:
        mgr.close()


def test_open_via_constructor(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        assert mgr.is_open
        assert mgr.path == str(tmp_git_repo)
    finally:
        mgr.close()


def test_open_nonexistent_path_raises(tmp_path: Path) -> None:
    with pytest.raises(RepositoryNotFoundError):
        RepositoryManager(str(tmp_path / "missing"))


def test_open_non_git_path_raises(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    with pytest.raises(RepositoryNotFoundError):
        RepositoryManager(str(not_a_repo))


def test_open_with_nonexistent_path_does_not_leak_repo_handle(tmp_path: Path) -> None:
    mgr = RepositoryManager()
    assert mgr._repo is None
    assert mgr._path is None
    with pytest.raises(RepositoryNotFoundError):
        mgr.open(str(tmp_path / "does-not-exist"))
    assert mgr._repo is None
    assert mgr._path is None
    assert not mgr.is_open


def test_open_non_git_after_successful_open_leaves_prior_repo_intact(
    tmp_path: Path,
    tmp_git_repo: Path,
) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        assert mgr.is_open
        prior_repo = mgr.repo
        not_a_repo = tmp_path / "plain"
        not_a_repo.mkdir()
        with pytest.raises(RepositoryNotFoundError):
            mgr.open(str(not_a_repo))
        assert mgr.is_open
        assert mgr.path == str(tmp_git_repo)
        assert mgr.repo is prior_repo
    finally:
        mgr.close()


def test_init_creates_empty_repo(tmp_path: Path) -> None:
    target = tmp_path / "new"
    mgr = RepositoryManager()
    try:
        mgr.init(str(target))
        assert (target / ".git").exists()
        assert mgr.repo.head_is_unborn
        assert mgr.is_bare is False
    finally:
        mgr.close()


def test_init_with_custom_initial_head(tmp_path: Path) -> None:
    target = tmp_path / "new"
    mgr = RepositoryManager()
    try:
        mgr.init(str(target), initial_head="trunk")
        assert mgr.repo.head_is_unborn
        head_file = (target / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        assert head_file == "ref: refs/heads/trunk"
    finally:
        mgr.close()


def test_init_bare_repo(tmp_path: Path) -> None:
    target = tmp_path / "bare.git"
    mgr = RepositoryManager()
    try:
        mgr.init(str(target), bare=True)
        assert mgr.is_bare is True
        assert (target / "HEAD").exists()
        assert (target / "objects").exists()
    finally:
        mgr.close()


def test_is_valid_recognises_normal_and_bare_repos(
    tmp_git_repo: Path,
    tmp_path: Path,
) -> None:
    bare = tmp_path / "bare.git"
    repo = pygit2.init_repository(str(bare), bare=True)
    repo.free()
    assert RepositoryManager.is_valid(str(tmp_git_repo)) is True
    assert RepositoryManager.is_valid(str(bare)) is True
    assert RepositoryManager.is_valid("/no/such/path") is False
    assert RepositoryManager.is_valid(str(tmp_git_repo / "missing")) is False


def test_close_drops_handle_without_touching_disk(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    mgr.close()
    assert mgr.is_open is False
    assert mgr.path is None
    assert (tmp_git_repo / ".git").is_dir()


def test_repo_property_raises_when_closed() -> None:
    mgr = RepositoryManager()
    with pytest.raises(GitError, match="No repository is open"):
        _ = mgr.repo


def test_excluded_diff_and_content_methods_not_present() -> None:
    for removed in (
        "get_commit_diff_text",
        "get_stash_diff_text",
        "get_commit_file_diff_text",
        "get_workdir_diff_text",
        "read_file_content",
        "_blob_bytes",
    ):
        assert not hasattr(RepositoryManager, removed)


# ----- Windows pack-handle release -----------------------------------------


def _rename_packs(path: str) -> None:
    packs = list((Path(path) / ".git" / "objects" / "pack").glob("*.pack"))
    assert packs
    for pack in packs:
        moved = pack.with_suffix(".probe")
        pack.rename(moved)
        moved.rename(pack)


def test_release_keeps_repository_readable_and_preserves_index(
    packed_repo: RepositoryManager,
) -> None:
    manager = packed_repo
    history = manager.get_all_history()
    raw_repo = manager.repo
    index = raw_repo.index
    entries = [(entry.path, str(entry.id)) for entry in index]
    manager.release_handles()
    _rename_packs(manager.path)
    assert manager.repo is raw_repo
    assert [(entry.path, str(entry.id)) for entry in index] == entries
    assert manager.get_all_history() == history
    manager.release_handles()
    _rename_packs(manager.path)


@pytest.mark.parametrize("action", ["close", "open", "init", "clone"])
def test_lifecycle_releases_packs_even_with_retained_raw_repo(
    packed_repo: RepositoryManager,
    tmp_path: Path,
    action: str,
) -> None:
    manager = packed_repo
    old_path = manager.path
    raw_repo = manager.repo
    manager.get_all_history()
    if action == "close":
        manager.close()
        manager.close()
    elif action == "open":
        manager.open(old_path)
    elif action == "init":
        manager.init(str(tmp_path / "new"))
    else:
        manager.clone(old_path, str(tmp_path / "clone"))
        manager.release_handles()
    _rename_packs(old_path)
    assert raw_repo is not None


# ----- properties ----------------------------------------------------------


def test_head_commit_raises_when_unborn(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        with pytest.raises(GitError, match="unborn"):
            _ = mgr.head_commit
    finally:
        mgr.close()


def test_head_commit_returns_commit_info(committed_repo: RepositoryManager) -> None:
    info = committed_repo.head_commit
    assert isinstance(info, CommitInfo)
    assert info.message.strip() == "greet the world"
    assert len(info.sha) == 40
    assert info.short_sha == info.sha[:7]
    assert info.author_name == "tester"
    assert info.parents


def test_branches_includes_head_and_remote_only_when_present(
    committed_repo: RepositoryManager,
) -> None:
    branches = committed_repo.branches
    assert len(branches) == 1
    assert branches[0] == BranchInfo(
        name="main",
        is_head=True,
        is_remote=False,
        target_sha=branches[0].target_sha,
    )


def test_branches_reports_upstream_ahead_behind(tmp_path: Path) -> None:
    origin_path = tmp_path / "origin.git"
    clone_path = tmp_path / "clone"
    origin_repo = pygit2.init_repository(str(origin_path), bare=True, initial_head="main")
    origin_repo.free()

    mgr = RepositoryManager()
    try:
        mgr.clone(str(origin_path), str(clone_path))
        (clone_path / "a.txt").write_text("a\n", encoding="utf-8")
        mgr.repo.index.add("a.txt")
        mgr.repo.index.write()
        commit_changes(mgr, "initial", stage_all=False)
        branch = mgr.repo.head.shorthand
        push(mgr, "origin", f"refs/heads/{branch}")
        mgr.repo.remotes["origin"].fetch()
        local = mgr.repo.branches.local[branch]
        local.upstream = mgr.repo.branches.remote[f"origin/{branch}"]

        (clone_path / "b.txt").write_text("b\n", encoding="utf-8")
        mgr.repo.index.add("b.txt")
        mgr.repo.index.write()
        commit_changes(mgr, "ahead commit", stage_all=False)

        local_info = next(b for b in mgr.branches if not b.is_remote and b.name == branch)
        assert local_info.upstream == f"origin/{branch}"
        assert local_info.ahead == 1
        assert local_info.behind == 0
        assert local_info.upstream_sha is not None
    finally:
        mgr.close()


def test_branches_resolves_symref_remote_target(committed_repo: RepositoryManager) -> None:
    repo = committed_repo.repo
    head_sha = committed_repo.head_commit.sha
    head_oid = pygit2.Oid(bytes.fromhex(head_sha))

    repo.references.create("refs/remotes/origin/main", head_oid)
    repo.references.create("refs/remotes/origin/HEAD", "refs/remotes/origin/main", force=True)

    by_name = {b.name: b for b in committed_repo.branches}
    assert "origin/main" in by_name
    assert "origin/HEAD" in by_name
    sha = by_name["origin/HEAD"].target_sha
    assert sha == head_sha


def test_branches_skips_broken_symref(committed_repo: RepositoryManager) -> None:
    repo = committed_repo.repo
    repo.references.create(
        "refs/remotes/origin/DEAD", "refs/remotes/origin/nonexistent", force=True,
    )
    assert not any(b.name == "origin/DEAD" for b in committed_repo.branches)


def test_get_all_history_includes_remote_symref_tip(committed_repo: RepositoryManager) -> None:
    repo = committed_repo.repo
    head_sha = committed_repo.head_commit.sha
    head_oid = pygit2.Oid(bytes.fromhex(head_sha))

    repo.references.create("refs/remotes/origin/main", head_oid)
    repo.references.create("refs/remotes/origin/HEAD", "refs/remotes/origin/main", force=True)

    shas = {c.sha for c in committed_repo.get_all_history()}
    assert head_sha in shas


def test_tags_includes_lightweight_and_annotated(committed_repo: RepositoryManager) -> None:
    repo = committed_repo.repo
    sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
    head_oid = pygit2.Oid(bytes.fromhex(committed_repo.head_commit.sha))
    repo.references.create("refs/tags/v0.1", head_oid)
    repo.create_tag("v0.2", head_oid, pygit2.GIT_OBJECT_COMMIT, sig, "release notes")

    by_name = {t.name: t for t in committed_repo.tags}
    assert set(by_name) == {"v0.1", "v0.2"}
    assert by_name["v0.1"].is_annotated is False
    assert by_name["v0.2"].is_annotated is True
    assert by_name["v0.2"].message == "release notes"


def test_repository_tags_returns_git_error_for_missing_ref(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = committed_repo.repo
    head_oid = pygit2.Oid(bytes.fromhex(committed_repo.head_commit.sha))
    repo.references.create("refs/tags/race", head_oid)
    original_lookup = repo.lookup_reference

    def _lookup(ref_name: str):
        if ref_name == "refs/tags/race":
            original_lookup(ref_name).delete()
        return original_lookup(ref_name)

    monkeypatch.setattr(repo, "lookup_reference", _lookup)
    with pytest.raises(GitError, match="Cannot resolve tag"):
        _ = committed_repo.tags


def test_stash_list_reports_entries(committed_repo: RepositoryManager) -> None:
    assert committed_repo.stash_list == []
    (Path(committed_repo.path) / "hello.txt").write_text("stash me\n", encoding="utf-8")
    oid = stash_push(committed_repo, "my stash")
    assert oid is not None
    stashes = committed_repo.stash_list
    assert len(stashes) == 1
    assert stashes[0].sha == oid
    assert stashes[0].index == 0
    assert stashes[0].parent_sha == committed_repo.head_commit.sha


# ----- queries -------------------------------------------------------------


def test_get_status_reports_untracked_file(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "scratch.txt").write_text("x\n", encoding="utf-8")
        changes = mgr.get_status()
        assert changes == [FileChange(path="scratch.txt", status=FileStatus.UNTRACKED)]
    finally:
        mgr.close()


def test_get_status_prioritises_index_over_worktree(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        (tmp_git_repo / "f.txt").write_text("a\n", encoding="utf-8")
        mgr.repo.index.add("f.txt")
        mgr.repo.index.write()
        (tmp_git_repo / "f.txt").write_text("a modified\n", encoding="utf-8")

        changes = {c.path: c.status for c in mgr.get_status()}
        assert changes["f.txt"] == FileStatus.NEW
    finally:
        mgr.close()


def test_get_status_marks_conflicts() -> None:
    assert RepositoryManager._map_status(pygit2.GIT_STATUS_CONFLICTED) == FileStatus.CONFLICTED
    assert RepositoryManager._map_status(pygit2.GIT_STATUS_IGNORED) == FileStatus.IGNORED


def test_get_history_and_count_all_history(
    committed_repo: RepositoryManager,
    tmp_git_repo: Path,
    make_commit,
) -> None:
    history = committed_repo.get_history()
    assert [c.message.strip() for c in history] == ["greet the world", "init: hello"]
    assert len(committed_repo.get_history(max_count=1)) == 1
    assert committed_repo.get_history(max_count=0) == []
    assert committed_repo.count_all_history() == 2

    with pytest.raises(InvalidRefError):
        committed_repo.get_history(branch="does-not-exist")

    init_sha = history[-1].sha
    make_commit(
        "feat: side",
        files={"a.txt": "a\n"},
        ref="refs/heads/feature",
        parents=[pygit2.Oid(bytes.fromhex(init_sha))],
    )
    assert committed_repo.count_all_history() == 3
    assert len(committed_repo.get_all_history(max_count=1)) == 1


def test_get_history_and_count_on_empty_repo(tmp_git_repo: Path) -> None:
    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        assert mgr.get_history() == []
        assert mgr.get_all_history() == []
        assert mgr.count_all_history() == 0
    finally:
        mgr.close()


def test_get_all_history_includes_tags_and_deduplicates(
    committed_repo: RepositoryManager,
) -> None:
    repo = committed_repo.repo
    head_sha = committed_repo.head_commit.sha
    init_sha = committed_repo.get_history()[-1].sha
    repo.references.create("refs/tags/at-init", pygit2.Oid(bytes.fromhex(init_sha)))
    repo.references.create("refs/tags/v1", pygit2.Oid(bytes.fromhex(head_sha)))
    repo.references.create("refs/tags/v2", pygit2.Oid(bytes.fromhex(head_sha)))
    history = committed_repo.get_all_history()
    assert sum(1 for c in history if c.sha == head_sha) == 1
    assert init_sha in {c.sha for c in history}


def test_get_all_history_keeps_topological_order_under_inverted_timestamps(
    tmp_git_repo: Path,
) -> None:
    repo = pygit2.Repository(str(tmp_git_repo))
    try:
        base_time = 1_700_000_000
        child_sig = pygit2.Signature("tester", "t@example.com", base_time, 0)
        parent_sig = pygit2.Signature("tester", "t@example.com", base_time + 10, 0)
        tree_oid = repo.TreeBuilder().write()
        parent_oid = repo.create_commit(
            "refs/heads/main", parent_sig, parent_sig, "parent", tree_oid, [],
        )
        child_oid = repo.create_commit(
            "refs/heads/main", child_sig, child_sig, "child", tree_oid, [parent_oid],
        )
    finally:
        repo.free()

    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        history = mgr.get_all_history()
        assert [c.sha for c in history] == [str(child_oid), str(parent_oid)]
        assert history[0].author_time < history[1].author_time
    finally:
        mgr.close()


def test_get_all_history_merges_parallel_branches_in_topological_order(
    tmp_git_repo: Path,
) -> None:
    repo = pygit2.Repository(str(tmp_git_repo))
    try:
        base = 1_700_000_000

        def make_sig(offset: int) -> pygit2.Signature:
            return pygit2.Signature("tester", "t@example.com", base + offset, 0)

        tree_oid = repo.TreeBuilder().write()
        root_oid = repo.create_commit(
            "refs/heads/main", make_sig(0), make_sig(0), "root", tree_oid, [],
        )
        main_oid = repo.create_commit(
            "refs/heads/main", make_sig(10), make_sig(10), "main tip", tree_oid, [root_oid],
        )
        feat_oid = repo.create_commit(
            "refs/heads/feature", make_sig(20), make_sig(20), "feature tip", tree_oid, [root_oid],
        )
    finally:
        repo.free()

    mgr = RepositoryManager(str(tmp_git_repo))
    try:
        shas = [c.sha for c in mgr.get_all_history()]
        assert shas[-1] == str(root_oid)
        assert shas.index(str(main_oid)) < shas.index(str(root_oid))
        assert shas.index(str(feat_oid)) < shas.index(str(root_oid))
    finally:
        mgr.close()


def test_get_commit_resolves_short_sha_and_branch_name(
    committed_repo: RepositoryManager,
) -> None:
    full = committed_repo.head_commit.sha
    assert committed_repo.get_commit(full[:7]).sha == full
    assert committed_repo.get_commit("main").sha == full
    with pytest.raises(InvalidRefError):
        committed_repo.get_commit("0" * 40)


def test_get_commit_changes_root_modify_delete_and_unknown(
    committed_repo: RepositoryManager,
) -> None:
    history = committed_repo.get_history()
    root_sha = history[-1].sha
    second_sha = history[0].sha

    root_changes = committed_repo.get_commit_changes(root_sha)
    assert root_changes == [FileChange(path="hello.txt", status=FileStatus.NEW)]

    second_changes = committed_repo.get_commit_changes(second_sha)
    assert second_changes == [FileChange(path="hello.txt", status=FileStatus.MODIFIED)]

    root = Path(committed_repo.path)
    (root / "hello.txt").unlink()
    (root / "added.txt").write_text("added\n", encoding="utf-8")
    committed_repo.repo.index.remove("hello.txt")
    committed_repo.repo.index.add("added.txt")
    committed_repo.repo.index.write()
    third = commit_changes(committed_repo, "delete and add", stage_all=False)
    by_path = {c.path: c.status for c in committed_repo.get_commit_changes(third.sha)}
    assert by_path == {"hello.txt": FileStatus.DELETED, "added.txt": FileStatus.NEW}

    with pytest.raises(InvalidRefError):
        committed_repo.get_commit_changes("0" * 40)


# ----- clone: local bare & SSH CLI fallback --------------------------------


def test_clone_local_bare_repo(tmp_path: Path) -> None:
    bare_path = tmp_path / "origin.git"
    seed_path = tmp_path / "seed"
    clone_path = tmp_path / "cloned"
    bare = pygit2.init_repository(str(bare_path), bare=True)
    bare.free()

    seed = RepositoryManager()
    try:
        seed.clone(str(bare_path), str(seed_path))
        (seed_path / "readme.md").write_text("# hi\n", encoding="utf-8")
        seed.repo.index.add("readme.md")
        seed.repo.index.write()
        commit_changes(seed, "seed", stage_all=False)
        push(seed, "origin", f"refs/heads/{seed.repo.head.shorthand}")
    finally:
        seed.close()

    cloned = RepositoryManager()
    try:
        cloned.clone(str(bare_path), str(clone_path))
        assert cloned.is_open
        assert cloned.head_commit.message.strip() == "seed"
        assert (clone_path / "readme.md").read_text(encoding="utf-8") == "# hi\n"
    finally:
        cloned.close()


def test_clone_routes_ssh_url_through_git_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: list[list[str]] = []

    def fake_run(args, **kwargs):
        captured.append(list(args))
        target = Path(args[-1])
        (target / ".git").mkdir(parents=True, exist_ok=True)
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("git_py_cli.core.operations.subprocess.run", fake_run)
    monkeypatch.setattr("git_py_cli.core.repository.pygit2.Repository", lambda _path: object())

    mgr = RepositoryManager()
    ssh_url = "git@github.com:example/git-py-cli.git"
    target = tmp_path / "myrepo"
    mgr.clone(ssh_url, str(target))

    assert captured
    cmd = captured[0]
    assert Path(cmd[0]).name.lower() in {"git", "git.exe"}
    assert "clone" in cmd
    assert ssh_url in cmd
    assert str(target) in cmd


def test_clone_uses_pygit2_for_https_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pygit2_calls: list[tuple[str, str]] = []

    class _FakeRepo:
        def free(self) -> None:
            pass

    def fake_clone_repository(url, path, bare=False, callbacks=None):
        pygit2_calls.append((url, path))
        (Path(path) / ".git").mkdir(parents=True, exist_ok=True)
        return _FakeRepo()

    monkeypatch.setattr(
        "git_py_cli.core.repository.pygit2.clone_repository", fake_clone_repository,
    )
    subprocess_calls: list[list[str]] = []
    monkeypatch.setattr(
        "git_py_cli.core.operations.subprocess.run",
        lambda args, **kwargs: subprocess_calls.append(list(args)),
    )

    mgr = RepositoryManager()
    mgr.clone("https://github.com/example/git-py-cli.git", str(tmp_path / "myrepo"))
    assert pygit2_calls
    assert subprocess_calls == []


def test_clone_via_cli_error_classification_and_ssh_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("git_py_cli.core.operations.shutil.which", lambda _: "/usr/bin/git")

    monkeypatch.setattr(
        "git_py_cli.core.operations.subprocess.run",
        lambda args, **kw: type(
            "P", (), {"returncode": 128, "stdout": "", "stderr": "Permission denied (publickey)."},
        )(),
    )
    with pytest.raises(AuthError, match="Permission denied"):
        _clone_via_cli("git@github.com:foo/bar.git", str(tmp_path / "a"))

    monkeypatch.setattr(
        "git_py_cli.core.operations.subprocess.run",
        lambda args, **kw: type(
            "P", (), {"returncode": 128, "stdout": "", "stderr": "Could not resolve hostname x"},
        )(),
    )
    with pytest.raises(NetworkError, match="Could not resolve"):
        _clone_via_cli("git@github.com:foo/bar.git", str(tmp_path / "b"))

    captured: dict[str, object] = {}

    def fake_ok(args, **kwargs):
        captured["env"] = kwargs.get("env")
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("git_py_cli.core.operations.subprocess.run", fake_ok)
    _clone_via_cli("git@github.com:foo/bar.git", str(tmp_path / "c"))
    assert captured["env"] is None

    key = tmp_path / ".ssh" / "ed25519"
    key.parent.mkdir()
    key.write_text("key", encoding="utf-8")
    _clone_via_cli("git@github.com:foo/bar.git", str(tmp_path / "d"), ssh_key_path=key.as_posix())
    env = captured["env"]
    assert isinstance(env, dict)
    assert key.as_posix() in env["GIT_SSH_COMMAND"]
    assert "IdentitiesOnly=yes" in env["GIT_SSH_COMMAND"]


def test_extract_repo_name() -> None:
    assert _extract_repo_name("git@github.com:example/git-py-cli.git") == "git-py-cli"
    assert _extract_repo_name("https://github.com/example/git-py-cli.git") == "git-py-cli"
    assert _extract_repo_name("https://gitlab.com/user/my-project") == "my-project"
    assert _extract_repo_name("") is None
