"""SSH transport regressions; subprocesses are intercepted before any network I/O."""
from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from git_py_cli.core import operations
from git_py_cli.core.exceptions import AuthError, GitError
from git_py_cli.core.repository import RepositoryManager


@pytest.mark.parametrize("action", ["clone", "push", "fetch"])
def test_ssh_transports_keep_environment_and_select_key(
    action: str,
    committed_repo: RepositoryManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = tmp_path / "keys with spaces" / "key's $literal`name"
    key.parent.mkdir()
    key.write_text("test private key", encoding="utf-8")
    url = "git@example.invalid:team/repo.git"
    committed_repo.repo.remotes.create("origin", url)
    monkeypatch.setenv("SSH_AUTH_SOCK", "test-agent-socket")
    monkeypatch.setenv("GIT_SSH_VARIANT", "plink")
    monkeypatch.setenv("GIT_SSH_COMMAND", "previous-ssh-command")
    captured = []

    def run(args, **kwargs):
        captured.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(operations.subprocess, "run", run)
    if action == "clone":
        operations._clone_via_cli(url, str(tmp_path / "clone"), ssh_key_path=str(key))
    else:
        getattr(operations, action)(committed_repo, ssh_key_path=str(key))

    args, kwargs = captured[0]
    assert action in args
    env = kwargs["env"]
    for name in ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "SSH_AUTH_SOCK"):
        if name in os.environ:
            assert env[name] == os.environ[name]
    command = shlex.split(env["GIT_SSH_COMMAND"])
    assert command[command.index("-i") + 1] == key.as_posix()
    assert "IdentitiesOnly=yes" in command
    assert env["GIT_SSH_VARIANT"] == "ssh"
    assert os.environ["GIT_SSH_COMMAND"] == "previous-ssh-command"


@pytest.mark.parametrize("action", ["clone", "push", "fetch"])
def test_missing_configured_key_fails_before_network(
    action: str,
    committed_repo: RepositoryManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "git@example.invalid:team/repo.git"
    committed_repo.repo.remotes.create("origin", url)
    calls = []
    monkeypatch.setattr(operations.subprocess, "run", lambda *a, **k: calls.append(a))
    key = str(tmp_path / "missing-key")
    with pytest.raises(AuthError, match="SSH private key not found"):
        if action == "clone":
            operations._clone_via_cli(url, str(tmp_path / "clone"), ssh_key_path=key)
        else:
            getattr(operations, action)(committed_repo, ssh_key_path=key)
    assert not calls


def test_push_uses_ssh_push_url_when_fetch_url_is_https(
    committed_repo: RepositoryManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = committed_repo.repo
    repo.remotes.create("origin", "https://example.invalid/team/repo.git")
    repo.remotes.set_push_url("origin", "git@example.invalid:team/repo.git")
    key = tmp_path / "selected-key"
    key.write_text("test private key", encoding="utf-8")
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs["env"])
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(operations.subprocess, "run", run)
    operations.push(committed_repo, ssh_key_path=str(key))
    assert key.as_posix() in calls[0]["GIT_SSH_COMMAND"]


def test_no_selected_key_preserves_system_ssh_selection() -> None:
    assert operations._ssh_environment(None) is None


@pytest.mark.parametrize("timeout", [None, 7200])
def test_large_ssh_push_uses_extended_timeout(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
    timeout: int | None,
) -> None:
    committed_repo.repo.remotes.create("origin", "git@example.invalid:team/repo.git")
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs["timeout"])
        if kwargs["timeout"] < 120:
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(operations.subprocess, "run", run)
    options = {} if timeout is None else {"timeout": timeout}
    operations.push(committed_repo, **options)
    assert calls == [1800 if timeout is None else timeout]


def test_ssh_push_timeout_reports_configured_limit(
    committed_repo: RepositoryManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    committed_repo.repo.remotes.create("origin", "git@example.invalid:team/repo.git")

    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(operations.subprocess, "run", run)
    with pytest.raises(GitError, match="git push origin HEAD timed out after 3600s"):
        operations.push(committed_repo, timeout=3600)


def test_ssh_key_path_expands_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    key = tmp_path / ".ssh" / "selected"
    key.parent.mkdir()
    key.write_text("test private key", encoding="utf-8")
    env = operations._ssh_environment("~/.ssh/selected")
    assert env is not None
    command = shlex.split(env["GIT_SSH_COMMAND"])
    assert command[command.index("-i") + 1] == key.as_posix()
