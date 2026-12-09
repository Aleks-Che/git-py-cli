# AGENTS.md

## Project overview
- `git-py-cli` is an autonomous interactive TUI Git client derived from `git-py`, built with Python 3.10+, `Textual`, `Rich`, `pygit2`, and the system `git` CLI.
- Authoritative design documents live in `docs/` (in Russian):
  - `docs/ARCHITECTURE.md` — layers, data flow, TUI layout, async model.
  - `docs/DEVELOPMENT_RULES.md` — hard architectural constraints and Git invariants.
  - `docs/IMPLEMENTATION_PLAN.md` — staged roadmap and checklist.
  - `docs/TEST_PLAN.md` — test matrix and performance targets.

## Hard rules (from `docs/DEVELOPMENT_RULES.md`)
- `core/`, `utils/`, and `viewmodels/` MUST NOT import `PySide6`, `textual`, or `rich`.
- Zero `PySide6` dependency anywhere in the repository.
- Explicitly excluded features (DO NOT ADD): AI features, conflict resolution editor, diff viewing/parsing/line-staging, inline file editor, image viewer, file history/blame diff viewer.
- Every mutating Git operation (except documented single-file stage/unstage and confirmed destructive operations `reset_local_branch_to_remote` / `delete_file_from_disk`) MUST be a `GitCommand` subclass routed through `CommandProcessor`.
- Wrap all `pygit2` / `subprocess` / `OSError` exceptions in `core/` into domain exceptions (`GitError`, `MergeConflictError`, `RebaseConflictError`, `AuthError`, `StashSaveError`, etc.).
- Every worker thread opens its own `RepositoryManager` and calls `close()` in `finally`.
- Re-read index with `index.read(force=True)` before staging and committing.

## Commands
- Lint: `python -m ruff check src/ tests/`
- Tests: `python -m pytest`
- Run: `git-py-cli [PATH]` or `python -m git_py_cli.main [PATH]`
