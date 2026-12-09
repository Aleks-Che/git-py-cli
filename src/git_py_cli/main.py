"""CLI entry point for git-py-cli."""
from __future__ import annotations

import argparse
from collections.abc import Sequence

from git_py_cli import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-py-cli",
        description="Interactive terminal (TUI) Git client based on git-py core.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Path to a Git repository (defaults to discovering from the current directory).",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to JSON config file (overrides default user config path).",
    )
    parser.add_argument(
        "--ascii",
        action="store_true",
        default=False,
        help="Render commit graph using plain ASCII characters instead of Unicode box-drawing.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    from git_py_cli.tui.app import GitPyCliApp

    app = GitPyCliApp(
        repo_path=args.path,
        config_path=args.config,
        ascii_graph=args.ascii,
    )
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
