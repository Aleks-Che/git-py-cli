"""Unit tests for :mod:`git_py_cli.utils.ssh`."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from git_py_cli.core.exceptions import GitError
from git_py_cli.utils.ssh import (
    SshKeyPair,
    find_ssh_keygen,
    generate_ssh_key_pair,
    read_public_key,
)


def test_find_ssh_keygen_prefers_which(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("git_py_cli.utils.ssh.shutil.which", lambda _name: "/usr/bin/ssh-keygen")
    assert find_ssh_keygen() == "/usr/bin/ssh-keygen"


def test_find_ssh_keygen_windows_fallback_locations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exe = tmp_path / "Git" / "usr" / "bin" / "ssh-keygen.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_text("fake", encoding="utf-8")

    monkeypatch.setattr("git_py_cli.utils.ssh.shutil.which", lambda _name: None)
    monkeypatch.setattr("git_py_cli.utils.ssh._is_windows", lambda: True)
    monkeypatch.setattr(
        "git_py_cli.utils.ssh._windows_ssh_keygen_candidates",
        lambda: [tmp_path / "missing.exe", fake_exe],
    )
    assert find_ssh_keygen() == str(fake_exe)


def test_find_ssh_keygen_returns_none_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("git_py_cli.utils.ssh.shutil.which", lambda _name: None)
    monkeypatch.setattr("git_py_cli.utils.ssh._is_windows", lambda: False)
    assert find_ssh_keygen() is None


def test_read_public_key_success_and_errors(tmp_path: Path) -> None:
    pub = tmp_path / "key.pub"
    pub.write_text("  ssh-ed25519 AAAAC3Nza user@host \n", encoding="utf-8")
    assert read_public_key(pub) == "ssh-ed25519 AAAAC3Nza user@host"

    with pytest.raises(GitError, match="not be empty"):
        read_public_key("   ")

    with pytest.raises(GitError, match="not be empty"):
        read_public_key("bad\0path")

    with pytest.raises(GitError, match="not found"):
        read_public_key(tmp_path / "missing.pub")

    empty_pub = tmp_path / "empty.pub"
    empty_pub.write_text("   \n", encoding="utf-8")
    with pytest.raises(GitError, match="empty"):
        read_public_key(empty_pub)

    bad_utf8 = tmp_path / "binary.pub"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(GitError, match="Failed to read"):
        read_public_key(bad_utf8)


def test_generate_ssh_key_pair_invokes_ssh_keygen_and_creates_parent_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    key_path = tmp_path / "nested" / ".ssh" / "custom.key"

    monkeypatch.setattr("git_py_cli.utils.ssh.find_ssh_keygen", lambda: "/fake/ssh-keygen")

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        target = Path(cmd[cmd.index("-f") + 1])
        assert target.parent.is_dir()
        target.write_text("PRIVATE", encoding="utf-8")
        Path(f"{target}.pub").write_text("ssh-ed25519 FAKEKEY me@example.com\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("git_py_cli.utils.ssh.subprocess.run", fake_run)

    pair = generate_ssh_key_pair(key_path, comment=" me@example.com ")
    assert isinstance(pair, SshKeyPair)
    assert pair.private_key == key_path.absolute()
    assert pair.public_key == Path(f"{key_path.absolute()}.pub")
    assert pair.public_key_contents == "ssh-ed25519 FAKEKEY me@example.com"
    assert captured["cmd"] == [
        "/fake/ssh-keygen",
        "-t",
        "ed25519",
        "-f",
        str(key_path.absolute()),
        "-N",
        "",
        "-C",
        "me@example.com",
    ]
    assert captured["kwargs"]["stdin"] == subprocess.DEVNULL
    if os.name == "nt":
        assert captured["kwargs"]["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_generate_ssh_key_pair_error_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Empty / NUL path
    with pytest.raises(GitError, match="not be empty"):
        generate_ssh_key_pair(" ")
    with pytest.raises(GitError, match="not be empty"):
        generate_ssh_key_pair("bad\0key")

    # Target is a directory
    dir_target = tmp_path / "a_dir"
    dir_target.mkdir()
    with pytest.raises(GitError, match="is a directory"):
        generate_ssh_key_pair(dir_target)

    # Existing key refused unless overwrite=True
    existing = tmp_path / "existing_key"
    existing.write_text("old", encoding="utf-8")
    with pytest.raises(GitError, match="already exists"):
        generate_ssh_key_pair(existing)

    # Parent is a file, not a directory
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setattr("git_py_cli.utils.ssh.find_ssh_keygen", lambda: "/fake/ssh-keygen")
    with pytest.raises(GitError, match="a file already exists"):
        generate_ssh_key_pair(blocker / "id_ed25519")

    # ssh-keygen missing
    monkeypatch.setattr("git_py_cli.utils.ssh.find_ssh_keygen", lambda: None)
    with pytest.raises(GitError, match="not found"):
        generate_ssh_key_pair(tmp_path / "fresh_key")

    # subprocess OSError wrapped in GitError
    monkeypatch.setattr("git_py_cli.utils.ssh.find_ssh_keygen", lambda: "/fake/ssh-keygen")
    monkeypatch.setattr(
        "git_py_cli.utils.ssh.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("exec denied")),
    )
    with pytest.raises(GitError, match="Failed to run ssh-keygen"):
        generate_ssh_key_pair(tmp_path / "os_err_key")

    # ssh-keygen non-zero exit code
    monkeypatch.setattr(
        "git_py_cli.utils.ssh.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "permission denied"),
    )
    with pytest.raises(GitError, match="permission denied"):
        generate_ssh_key_pair(tmp_path / "nonzero_key")

    # ssh-keygen exits 0 without writing .pub
    monkeypatch.setattr(
        "git_py_cli.utils.ssh.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    with pytest.raises(GitError, match="not found"):
        generate_ssh_key_pair(tmp_path / "no_pub_key")


def test_generate_ssh_key_pair_real_ed25519_and_overwrite(tmp_path: Path) -> None:
    if find_ssh_keygen() is None:
        pytest.skip("ssh-keygen is not installed")

    key_path = tmp_path / ".ssh" / "git-py-cli-test-ed25519"
    first = generate_ssh_key_pair(key_path, comment="first@example.com")

    assert first.private_key.is_file()
    assert first.public_key.is_file()
    assert first.public_key_contents.startswith("ssh-ed25519 ")
    assert "first@example.com" in first.public_key_contents

    # Second call without overwrite must fail.
    with pytest.raises(GitError, match="already exists"):
        generate_ssh_key_pair(key_path, comment="second@example.com", overwrite=False)

    # Second call with overwrite=True must replace without hanging.
    second = generate_ssh_key_pair(key_path, comment="second@example.com", overwrite=True)
    assert second.public_key_contents.startswith("ssh-ed25519 ")
    assert "second@example.com" in second.public_key_contents
    assert second.public_key_contents != first.public_key_contents
