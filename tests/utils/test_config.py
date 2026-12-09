"""Unit tests for :mod:`git_py_cli.utils.config`."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from git_py_cli.utils.config import (
    _DEFAULT_CONFIG,
    DEFAULT_PUSH_TIMEOUT_SECONDS,
    MAX_PUSH_TIMEOUT_SECONDS,
    default_config_path,
    default_ssh_key_path,
    get_int,
    load_author_signature,
    load_config,
    load_graph_charset,
    load_push_timeout,
    load_theme,
    normalize_config,
    save_config,
    save_ssh_key_paths,
)


def _default_keys() -> set[str]:
    return set(_DEFAULT_CONFIG.keys())


def test_default_config_excludes_qt_ai_diff_and_editor_keys() -> None:
    excluded = {
        "ai",
        "window_size",
        "splitter_sizes",
        "panel_layout",
        "hotkeys",
        "graph_configs",
        "diff_view_mode",
        "file_editor_max_bytes",
        "file_history_page_size",
        "file_history_max_bytes",
        "file_history_window_size",
        "blame_max_lines",
        "merge_async_threshold",
    }
    assert excluded.isdisjoint(_default_keys())
    assert _DEFAULT_CONFIG["theme"] == "textual-dark"
    assert _DEFAULT_CONFIG["graph_charset"] == "unicode"
    assert _DEFAULT_CONFIG["push_timeout_seconds"] == DEFAULT_PUSH_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "payload",
    [
        "[1, 2, 3]",
        "42",
        "3.14",
        '"hello"',
        "true",
        "null",
        "{ this is : not json }",
    ],
)
def test_load_config_rejects_bad_or_non_mapping_json(tmp_path: Path, payload: str) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(payload, encoding="utf-8")
    result = load_config(cfg)
    assert set(result.keys()) == _default_keys()
    result["theme"] = "mutated"
    assert load_config(cfg)["theme"] == _DEFAULT_CONFIG["theme"]


def test_load_config_invalid_utf8_returns_defaults(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_bytes(b"\xff\xfe")
    assert load_config(cfg) == load_config(tmp_path / "missing.json")


def test_load_config_returns_independent_copy_each_call(tmp_path: Path) -> None:
    cfg = tmp_path / "missing.json"
    a = load_config(cfg)
    b = load_config(cfg)
    assert a is not b
    a["recent_repos"].append("/tmp/repo")
    assert b["recent_repos"] == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("theme", "monokai"),
        ("theme", 123),
        ("graph_charset", "emoji"),
        ("graph_charset", []),
        ("author_name", 123),
        ("author_name", "bad\0name"),
        ("author_email", []),
        ("ssh_private_key", {}),
        ("ssh_public_key", "bad\0path"),
        ("use_default_git_credentials", "false"),
        ("auto_fetch_enabled", 1),
        ("auto_fetch_interval_ms", 2**40),
        ("auto_fetch_interval_ms", True),
        ("worktree_refresh_interval_ms", 0),
        ("worktree_refresh_interval_ms", 99),
        ("worktree_refresh_interval_ms", 60_001),
        ("worktree_refresh_interval_ms", "1000"),
        ("push_timeout_seconds", 0),
        ("push_timeout_seconds", -1),
        ("push_timeout_seconds", MAX_PUSH_TIMEOUT_SECONDS + 1),
        ("push_timeout_seconds", True),
        ("command_processor_history_size", 0),
        ("discard_file_max_backup_bytes", -1),
        ("graph_history_limit", 0),
        ("graph_history_limit", False),
        ("recent_repos", "not-a-list"),
        ("active_repo", []),
        ("active_repo", "bad\0path"),
    ],
)
def test_normalize_config_rejects_bad_types_and_ranges(
    tmp_path: Path,
    key: str,
    value: object,
) -> None:
    target = tmp_path / "config.json"
    save_config(target, {key: value})
    defaults = load_config(tmp_path / "missing.json")
    assert load_config(target)[key] == defaults[key]


@pytest.mark.parametrize("interval", [0, -10])
def test_nonpositive_auto_fetch_interval_disables_auto_fetch(tmp_path: Path, interval: int) -> None:
    target = tmp_path / "config.json"
    save_config(target, {"auto_fetch_enabled": True, "auto_fetch_interval_ms": interval})
    loaded = load_config(target)
    assert loaded["auto_fetch_enabled"] is False
    assert loaded["auto_fetch_interval_ms"] == 0


def test_normalize_config_preserves_unknown_keys_and_deduplicates_recent_repos(
    tmp_path: Path,
) -> None:
    target = tmp_path / "config.json"
    save_config(
        target,
        {
            "theme": "textual-light",
            "graph_charset": "ascii",
            "recent_repos": [123, "/a", "/a", "", "  ", "bad\0path", "/b"],
            "active_repo": "/a",
            "future_plugin": {"enabled": True, "version": 2},
        },
    )
    loaded = load_config(target)
    assert loaded["theme"] == "textual-light"
    assert loaded["graph_charset"] == "ascii"
    assert loaded["recent_repos"] == ["/a", "/b"]
    assert loaded["active_repo"] == "/a"
    assert loaded["future_plugin"] == {"enabled": True, "version": 2}

    save_config(target, loaded)
    reloaded = load_config(target)
    assert reloaded["future_plugin"] == {"enabled": True, "version": 2}


def test_get_int_and_typed_loaders() -> None:
    assert get_int({"k": 10}, "k", 5) == 10
    assert get_int({"k": True}, "k", 5) == 5
    assert get_int({"k": "10"}, "k", 5) == 5
    assert get_int({}, "k", 5) == 5

    assert load_theme({"theme": "textual-light"}) == "textual-light"
    assert load_theme({"theme": "unknown"}) == "textual-dark"
    assert load_theme({}) == "textual-dark"

    assert load_graph_charset({"graph_charset": "ascii"}) == "ascii"
    assert load_graph_charset({"graph_charset": "invalid"}) == "unicode"
    assert load_graph_charset({}) == "unicode"


@pytest.mark.parametrize("timeout", [1, 1800, 3600, MAX_PUSH_TIMEOUT_SECONDS])
def test_push_timeout_valid_roundtrip(tmp_path: Path, timeout: int) -> None:
    target = tmp_path / "config.json"
    save_config(target, {"push_timeout_seconds": timeout})
    assert load_push_timeout(load_config(target)) == timeout


@pytest.mark.parametrize(
    "bad_value",
    [0, -5, MAX_PUSH_TIMEOUT_SECONDS + 1, True, False, "3600", 1.5, None, [], {}],
)
def test_push_timeout_invalid_falls_back(bad_value: object) -> None:
    assert load_push_timeout({"push_timeout_seconds": bad_value}) == DEFAULT_PUSH_TIMEOUT_SECONDS


def test_save_config_atomic_creates_parents_and_leaves_no_tmp(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "deep" / "config.json"
    save_config(target, {"theme": "textual-light"})
    save_config(target, {"theme": "textual-dark"})
    assert target.is_file()
    assert json.loads(target.read_text(encoding="utf-8")) == {"theme": "textual-dark"}
    assert list(target.parent.glob("*.tmp")) == []


def test_save_config_concurrent_writes_succeed_without_tmp_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "config.json"
    barrier = Barrier(2)
    original_dump = json.dump

    def overlapping_dump(*args: object, **kwargs: object) -> None:
        barrier.wait(timeout=5)
        original_dump(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("git_py_cli.utils.config.json.dump", overlapping_dump)
    payloads = [{"writer": "first"}, {"writer": "second", "blob": "x" * 200}]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(save_config, target, payload) for payload in payloads]
        for fut in futures:
            fut.result(timeout=5)

    assert json.loads(target.read_text(encoding="utf-8")) in payloads
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_config_failed_replace_keeps_original_and_cleans_tmp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "config.json"
    save_config(target, {"author_name": "Original"})

    def fail_replace(*_args: object) -> None:
        raise PermissionError("read-only target")

    monkeypatch.setattr("git_py_cli.utils.config.os.replace", fail_replace)
    with pytest.raises(PermissionError):
        save_config(target, {"author_name": "Changed"})

    assert load_config(target)["author_name"] == "Original"
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_ssh_key_paths_preserves_other_and_unknown_settings(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    save_config(target, {"author_name": "Alice", "custom_flag": True})
    save_ssh_key_paths(target, "/keys/id_ed25519", "/keys/id_ed25519.pub")

    loaded = load_config(target)
    assert loaded["ssh_private_key"] == "/keys/id_ed25519"
    assert loaded["ssh_public_key"] == "/keys/id_ed25519.pub"
    assert loaded["author_name"] == "Alice"
    assert loaded["custom_flag"] is True


def test_default_ssh_key_path_uses_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_ssh_key_path() == tmp_path / ".ssh" / "git-py-cli-ed25519"


def test_default_config_path_env_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "custom-config.json"
    monkeypatch.setenv("GIT_PY_CLI_CONFIG", str(custom))
    assert default_config_path() == custom


def test_default_config_path_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GIT_PY_CLI_CONFIG", raising=False)
    monkeypatch.setattr("git_py_cli.utils.config._is_windows", lambda: True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    appdata = tmp_path / "RoamingDir"
    monkeypatch.setenv("APPDATA", str(appdata))
    assert default_config_path() == appdata / "git-py-cli" / "config.json"

    monkeypatch.delenv("APPDATA", raising=False)
    assert default_config_path() == (
        tmp_path / "AppData" / "Roaming" / "git-py-cli" / "config.json"
    )


def test_default_config_path_macos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GIT_PY_CLI_CONFIG", raising=False)
    monkeypatch.setattr("git_py_cli.utils.config._is_windows", lambda: False)
    monkeypatch.setattr("git_py_cli.utils.config.sys.platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert default_config_path() == (
        tmp_path / "Library" / "Application Support" / "git-py-cli" / "config.json"
    )


def test_default_config_path_linux_xdg_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GIT_PY_CLI_CONFIG", raising=False)
    monkeypatch.setattr("git_py_cli.utils.config._is_windows", lambda: False)
    monkeypatch.setattr("git_py_cli.utils.config.sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    xdg = tmp_path / "xdg-cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert default_config_path() == xdg / "git-py-cli" / "config.json"

    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert default_config_path() == tmp_path / ".config" / "git-py-cli" / "config.json"


def test_load_author_signature_from_custom_config() -> None:
    sig = load_author_signature(
        {
            "use_default_git_credentials": False,
            "author_name": "  Ada Lovelace ",
            "author_email": " ada@example.com ",
        },
    )
    assert sig.name == "Ada Lovelace"
    assert sig.email == "ada@example.com"


def test_load_author_signature_custom_fallback_when_incomplete() -> None:
    sig = load_author_signature(
        {
            "use_default_git_credentials": False,
            "author_name": "Ada",
            "author_email": "   ",
        },
    )
    assert sig.name == "git-py-cli"
    assert sig.email == "git-py-cli@localhost"


def test_load_author_signature_from_git_config_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = {"user.name": "Git User", "user.email": "git@example.com"}
    monkeypatch.setattr("git_py_cli.utils.config._git_config_get", lambda k: values.get(k, ""))

    sig = load_author_signature(None)
    assert sig.name == "Git User"
    assert sig.email == "git@example.com"

    values.clear()
    fallback = load_author_signature({"use_default_git_credentials": True})
    assert fallback.name == "git-py-cli"
    assert fallback.email == "git-py-cli@localhost"


def test_normalize_config_does_not_mutate_input() -> None:
    raw = {"theme": "invalid", "extra": [1, 2]}
    normalized = normalize_config(raw)
    assert raw == {"theme": "invalid", "extra": [1, 2]}
    normalized["extra"].append(3)
    assert raw["extra"] == [1, 2]
