"""Stage 0 smoke tests for CLI parser and Textual app lifecycle."""
from __future__ import annotations

import pytest

from git_py_cli.main import build_parser
from git_py_cli.tui.app import GitPyCliApp


def test_cli_parser_defaults() -> None:
    parser = build_parser()
    args = parser.parse_args([])
    assert args.path is None
    assert args.config is None
    assert args.ascii is False


def test_cli_parser_arguments() -> None:
    parser = build_parser()
    args = parser.parse_args(["/tmp/repo", "--config", "/tmp/cfg.json", "--ascii"])
    assert args.path == "/tmp/repo"
    assert args.config == "/tmp/cfg.json"
    assert args.ascii is True


@pytest.mark.asyncio
async def test_app_smoke_starts_and_quits(tmp_path) -> None:
    app = GitPyCliApp(config_path=tmp_path / "config.json")
    async with app.run_test() as pilot:
        await pilot.press("q")
