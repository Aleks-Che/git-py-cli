"""Shared pytest fixtures for git-py-cli tests."""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pygit2
import pytest

from git_py_cli.core.repository import RepositoryManager


@pytest.fixture
def tmp_git_repo(tmp_path: Path) -> Iterator[Path]:
    """Create and return the path to a fresh, empty Git repository."""
    repo_path = tmp_path / "repo"
    repo = pygit2.init_repository(str(repo_path), initial_head="main")
    repo.config["core.autocrlf"] = False
    repo.free()
    yield repo_path


@pytest.fixture
def committed_repo(tmp_git_repo: Path) -> Iterator[RepositoryManager]:
    """A repo with two commits on ``main``; ``hello.txt`` is tracked."""
    manager = RepositoryManager(str(tmp_git_repo))
    try:
        sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)
        (tmp_git_repo / "hello.txt").write_text("hello\n", encoding="utf-8")
        manager.repo.index.add("hello.txt")
        manager.repo.index.write()
        tree1 = manager.repo.index.write_tree()
        parents: list[pygit2.Oid] = []
        c1 = manager.repo.create_commit(
            "refs/heads/main", sig, sig, "init: hello", tree1, parents,
        )
        (tmp_git_repo / "hello.txt").write_text("hello, world\n", encoding="utf-8")
        manager.repo.index.add("hello.txt")
        manager.repo.index.write()
        tree2 = manager.repo.index.write_tree()
        manager.repo.create_commit(
            "refs/heads/main", sig, sig, "greet the world", tree2, [c1],
        )
        yield manager
    finally:
        manager.close()


@pytest.fixture
def linked_worktree(
    committed_repo: RepositoryManager,
    tmp_path: Path,
) -> Iterator[RepositoryManager]:
    """A real linked checkout with a separate index on a topic branch."""
    branch = committed_repo.repo.create_branch(
        "agents-ide/run/test-worktree", committed_repo.repo.head.peel(),
    )
    path = tmp_path / "linked worktree"
    committed_repo.repo.add_worktree("linked", str(path), branch)
    manager = RepositoryManager(str(path))
    try:
        yield manager
    finally:
        manager.close()
        committed_repo.release_handles()


@pytest.fixture
def make_stale_index():
    """Reproduce a stale cached CRLF size alongside normalized LF worktree bytes."""
    def make(
        manager: RepositoryManager,
        paths: tuple[str, ...] = ("stale [1].txt", "stale [2].txt"),
    ) -> list[str]:
        repo = manager.repo
        root = Path(repo.workdir)
        (root / ".gitattributes").write_bytes(b"stale* text eol=lf\n")
        repo.index.add(".gitattributes")
        past = time.time() - 5
        for path in paths:
            full = root / path
            full.write_bytes(b"first\r\nsecond\r\n")
            os.utime(full, (past, past))
            repo.index.add(path)
        repo.index.write()
        signature = repo.head.peel().author
        repo.create_commit(
            "HEAD", signature, signature, "Files with normalized line endings",
            repo.index.write_tree(), [repo.head.target],
        )
        for path in paths:
            (root / path).write_bytes(b"first\nsecond\n")
        return list(paths)

    return make


@pytest.fixture
def packed_repo(committed_repo: RepositoryManager) -> Iterator[RepositoryManager]:
    """A packed repo for Windows handle/rename regressions."""
    committed_repo.release_handles()
    subprocess.run(
        ["git", "-C", committed_repo.path, "repack", "-ad"],
        check=True, capture_output=True, timeout=15,
    )
    try:
        yield committed_repo
    finally:
        committed_repo.close()


@pytest.fixture
def make_commit(tmp_git_repo: Path) -> Iterator[Callable[..., pygit2.Oid]]:
    """Return a factory ``(message, files=None, parents=(), ref="refs/heads/main") -> Oid``."""
    repo = pygit2.Repository(str(tmp_git_repo))
    sig = pygit2.Signature("tester", "tester@example.com", int(time.time()), 0)

    def _make(
        message: str,
        files: dict[str, str] | None = None,
        parents: list[pygit2.Oid] | None = None,
        ref: str = "refs/heads/main",
    ) -> pygit2.Oid:
        parents = parents if parents is not None else []
        parent_oids = [p if isinstance(p, pygit2.Oid) else pygit2.Oid(bytes(p)) for p in parents]
        if files:
            for path, content in files.items():
                full = tmp_git_repo / path
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_text(content, encoding="utf-8")
                repo.index.add(path)
            repo.index.write()
            tree_oid = repo.index.write_tree()
        else:
            builder = repo.TreeBuilder()
            if parents:
                parent_tree = repo[parents[0]].tree
                builder = repo.TreeBuilder(parent_tree)
            tree_oid = builder.write()
        return repo.create_commit(ref, sig, sig, message, tree_oid, parent_oids)

    try:
        yield _make
    finally:
        repo.free()
