"""Allow running the package via ``python -m git_py_cli``."""
from __future__ import annotations

from git_py_cli.main import main

if __name__ == "__main__":
    raise SystemExit(main())
