"""Pure-Python SSH key discovery, generation (``ed25519``), and reading."""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from git_py_cli.core.exceptions import GitError


@dataclass(frozen=True)
class SshKeyPair:
    """Paths and public key text for a generated SSH key pair."""

    private_key: Path
    public_key: Path
    public_key_contents: str


def _windows_ssh_keygen_candidates() -> list[Path]:
    """Return standard Windows installation paths for ``ssh-keygen.exe``."""
    candidates: list[Path] = []
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidates.append(Path(system_root) / "System32" / "OpenSSH" / "ssh-keygen.exe")

    program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
    candidates.append(Path(program_files) / "Git" / "usr" / "bin" / "ssh-keygen.exe")
    candidates.append(Path(program_files) / "OpenSSH" / "ssh-keygen.exe")

    program_files_x86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    candidates.append(Path(program_files_x86) / "Git" / "usr" / "bin" / "ssh-keygen.exe")

    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(
            Path(local_appdata) / "Programs" / "Git" / "usr" / "bin" / "ssh-keygen.exe",
        )
    return candidates


def _is_windows() -> bool:
    return os.name == "nt"


def find_ssh_keygen() -> str | None:
    """Locate the ``ssh-keygen`` executable on ``PATH`` or standard Windows directories."""
    found = shutil.which("ssh-keygen")
    if found:
        return found
    if _is_windows():
        for candidate in _windows_ssh_keygen_candidates():
            if candidate.is_file():
                return str(candidate)
    return None


def read_public_key(path: Path | str) -> str:
    """Read and trim an SSH public key file, wrapping failures in :class:`GitError`."""
    raw = str(path).strip()
    if not raw or "\0" in raw:
        raise GitError("Public key path must not be empty.")
    pub_path = Path(raw).expanduser()
    if not pub_path.is_file():
        raise GitError(f"Public key file not found: {pub_path}")
    try:
        content = pub_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise GitError(f"Failed to read public key {pub_path}: {exc}") from exc
    if not content:
        raise GitError(f"Public key file is empty: {pub_path}")
    return content


def _ensure_parent_dir(path: Path) -> None:
    """Create *path*'s parent directory safely; refuse if a regular file occupies it."""
    parent = path.parent
    if parent.exists() and not parent.is_dir():
        raise GitError(
            f"Cannot use {parent} as a directory: a file already exists there.",
        )
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise GitError(f"Cannot create SSH key directory {parent}: {exc}") from exc


def generate_ssh_key_pair(
    private_key_path: Path | str,
    *,
    comment: str = "",
    overwrite: bool = False,
) -> SshKeyPair:
    """Generate a passphrase-less ``ed25519`` SSH key pair via ``ssh-keygen``.

    Creates the parent directory (mode ``0o700`` on POSIX) if missing. Refuses to
    overwrite existing files unless ``overwrite=True``. All operational errors
    are wrapped in :class:`GitError`.
    """
    raw = str(private_key_path).strip()
    if not raw or "\0" in raw:
        raise GitError("SSH key file path must not be empty.")

    key_path = Path(raw).expanduser().absolute()
    pub_path = Path(f"{key_path}.pub")

    if key_path.is_dir() or pub_path.is_dir():
        raise GitError(f"Cannot write SSH key: {key_path} or {pub_path} is a directory.")

    if not overwrite and (key_path.exists() or pub_path.exists()):
        raise GitError(
            f"Key file {key_path} or {pub_path} already exists. Choose a different path.",
        )

    ssh_keygen = find_ssh_keygen()
    if ssh_keygen is None:
        raise GitError("`ssh-keygen` was not found on PATH. Install OpenSSH and retry.")

    _ensure_parent_dir(key_path)

    if overwrite:
        for existing in (key_path, pub_path):
            try:
                existing.unlink(missing_ok=True)
            except OSError as exc:
                raise GitError(f"Cannot overwrite existing key file {existing}: {exc}") from exc

    cmd = [
        ssh_keygen,
        "-t",
        "ed25519",
        "-f",
        str(key_path),
        "-N",
        "",
        "-C",
        comment.strip(),
    ]
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "stdin": subprocess.DEVNULL,
        "check": False,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        completed = subprocess.run(cmd, **run_kwargs)
    except OSError as exc:
        raise GitError(f"Failed to run ssh-keygen: {exc}") from exc

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or (
            f"exit code {completed.returncode}"
        )
        raise GitError(f"ssh-keygen failed: {detail}")

    public_key_contents = read_public_key(pub_path)
    return SshKeyPair(
        private_key=key_path,
        public_key=pub_path,
        public_key_contents=public_key_contents,
    )


__all__ = [
    "SshKeyPair",
    "find_ssh_keygen",
    "generate_ssh_key_pair",
    "read_public_key",
]
