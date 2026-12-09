"""ViewModel for the commit graph panel.

Bridges the pure-Python :mod:`git_py_cli.core.graph_v2` cell-based layout
engine and passive TUI views via :class:`git_py_cli.utils.events.Event` and
:class:`git_py_cli.utils.task_runner.TaskRunner`.

The active WIP node is constructed by :func:`build_graph` using the dirty file
count and HEAD SHA. Sibling-worktree WIP entries and stashes are synthesised as
:class:`CommitInfo` nodes before laying out the DAG.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pygit2

from git_py_cli.core.exceptions import GitError
from git_py_cli.core.graph_v2 import (
    BRANCH_PALETTE,
    _build_branch_refs_map,
    _build_refs_map,
    build_graph,
    graph_to_dicts,
)
from git_py_cli.core.models import BranchInfo, CommitInfo, StashInfo
from git_py_cli.core.repository import RepositoryManager
from git_py_cli.core.worktree_status import (
    WorktreeChanges,
    read_branch_worktrees,
    read_other_worktree_changes,
)
from git_py_cli.utils.config import default_config_path, get_int, load_config
from git_py_cli.utils.events import Event
from git_py_cli.utils.task_runner import SyncTaskRunner, TaskRunner

WIP_SHA = "WIP"
WIP_MESSAGE = "WIP: Uncommitted changes"
DEFAULT_GRAPH_HISTORY_LIMIT: int = 500
SEARCH_HISTORY_MAX_COUNT: int = 100_000

_REPO_STATE_NONE: int = (
    int(pygit2.enums.RepositoryState.NONE)
    if hasattr(getattr(pygit2, "enums", None), "RepositoryState")
    else int(getattr(pygit2, "GIT_REPOSITORY_STATE_NONE", 0))
)


def _load_graph_history_limit(config_path: Path | str | None = None) -> int:
    """Read ``graph_history_limit`` from config, falling back to the default."""
    try:
        path = config_path if config_path is not None else default_config_path()
        config = load_config(path)
    except (OSError, ValueError):
        return DEFAULT_GRAPH_HISTORY_LIMIT
    limit = get_int(config, "graph_history_limit", DEFAULT_GRAPH_HISTORY_LIMIT)
    return limit if limit > 0 else DEFAULT_GRAPH_HISTORY_LIMIT


class GraphViewModel:
    """Drives the commit graph view without any UI framework coupling."""

    def __init__(
        self,
        repo_manager: RepositoryManager | None = None,
        *,
        history_limit: int | None = None,
        config_path: Path | str | None = None,
        task_runner: TaskRunner | None = None,
    ) -> None:
        self.graph_updated: Event = Event[list[dict[str, Any]]]()
        """Emitted with the list of enriched graph row dicts after layout updates."""

        self.commit_selected: Event = Event[str]()
        """Emitted when the user selects a commit SHA (or ``WIP_SHA``)."""

        self.error_occurred: Event = Event[str]()
        """Emitted when a Core query fails."""

        self.search_results_changed: Event = Event[list[str]]()
        """Emitted with matching commit SHAs after :meth:`search_commits`."""

        self.history_loading_changed: Event = Event[bool]()
        """Emitted with ``True`` while paginating or revealing history, ``False`` on completion."""

        self.scroll_to_commit_requested: Event = Event[str]()
        """Emitted when the view should scroll to bring a commit SHA into view."""

        self.commit_revealed: Event = Event[str]()
        """Emitted once :meth:`reveal_commit` ensures the target SHA is in the graph."""

        self.recently_created_changed: Event = Event[set[str]]()
        """Emitted when session-created branch names change."""

        self._repo: RepositoryManager | None = repo_manager
        self._config_path: Path | str | None = config_path
        self._task_runner: TaskRunner = (
            task_runner if task_runner is not None else SyncTaskRunner()
        )

        resolved_limit = (
            int(history_limit)
            if history_limit is not None and history_limit > 0
            else _load_graph_history_limit(config_path)
        )
        self._history_limit: int = resolved_limit
        self._page_size: int = resolved_limit

        self._rows: list[dict[str, Any]] = []
        self._max_lane: int = 0
        self._truncated_count: int = 0
        self._head_sha: str | None = None
        self._head_branch: str | None = None
        self._other_worktrees: dict[str, WorktreeChanges] = {}
        self._branch_worktrees: dict[str, str] = {}
        self._branch_priority_cache: dict[str, tuple[int, str]] = {}
        self._recently_created: set[str] = set()

        self._load_generation: int = 0
        self._load_more_in_flight: bool = False
        self._reveal_in_flight: bool = False
        self._navigation_tip: str | None = None

    # ------------------------------------------------------------------
    # repository binding & read-only getters
    # ------------------------------------------------------------------

    def set_repository(
        self,
        manager: RepositoryManager | None,
        *,
        refresh: bool = True,
    ) -> None:
        """Bind (or unbind) the repository and invalidate any in-flight async loads."""
        self._repo = manager
        self._load_generation += 1
        was_loading = self._load_more_in_flight or self._reveal_in_flight
        self._load_more_in_flight = False
        self._reveal_in_flight = False
        self._navigation_tip = None
        self._history_limit = self._page_size
        self._clear_graph_state()
        if was_loading:
            self.history_loading_changed.emit(False)
        if refresh:
            self.refresh_graph()

    def repository(self) -> RepositoryManager | None:
        return self._repo

    def rows(self) -> list[dict[str, Any]]:
        """Return a shallow copy of the current graph rows."""
        return list(self._rows)

    def max_lane(self) -> int:
        """Return the maximum lane index present in the current graph."""
        return self._max_lane

    def truncated_count(self) -> int:
        """Number of commits currently hidden behind the history limit."""
        return self._truncated_count

    @property
    def history_limit(self) -> int:
        """Maximum number of commits currently loaded for the graph."""
        return self._history_limit

    @history_limit.setter
    def history_limit(self, value: int) -> None:
        if value <= 0:
            return
        self._history_limit = int(value)
        self._page_size = int(value)

    @property
    def navigation_tip(self) -> str | None:
        """Extra commit SHA pinned into history by :meth:`reveal_commit`."""
        return self._navigation_tip

    def head_sha(self) -> str | None:
        """Commit SHA that ``HEAD`` currently points at, or ``None`` if unborn."""
        return self._head_sha

    def head_branch(self) -> str | None:
        """Checked-out local branch name, or ``None`` if unborn or detached."""
        return self._head_branch

    def worktree_changes(self, node_id: str | None) -> WorktreeChanges | None:
        if node_id is None:
            return None
        return self._other_worktrees.get(node_id)

    def other_worktrees(self) -> list[WorktreeChanges]:
        return sorted(self._other_worktrees.values(), key=lambda entry: entry.path)

    def branch_worktrees(self) -> dict[str, str]:
        """Latest branch-to-checkout path snapshot, including clean/off-screen worktrees."""
        return dict(self._branch_worktrees)

    def recently_created(self) -> set[str]:
        return set(self._recently_created)

    def can_revert_commit(self) -> bool:
        """Return ``True`` when a checked-out local branch can accept a revert."""
        manager = self._repo
        if manager is None or not manager.is_open:
            return False
        try:
            repo = manager.repo
            return (
                not repo.is_bare
                and not repo.head_is_unborn
                and not repo.head_is_detached
                and int(repo.state()) == _REPO_STATE_NONE
            )
        except (GitError, pygit2.GitError):
            return False

    # ------------------------------------------------------------------
    # refresh & payload application
    # ------------------------------------------------------------------

    def refresh_graph(self) -> None:
        """Recompute the graph layout synchronously and emit :attr:`graph_updated`."""
        if self._repo is None or not self._repo.is_open:
            self._clear_graph_state()
            self.graph_updated.emit([])
            return
        try:
            payload = self._compute_graph_data(
                self._repo,
                history_limit=self._history_limit,
                navigation_tip=self._navigation_tip,
            )
        except (GitError, pygit2.GitError, OSError) as exc:
            self.error_occurred.emit(str(exc))
            return
        self.apply_graph_data(payload)

    def apply_graph_data(self, payload: dict[str, Any]) -> None:
        """Apply a pre-computed graph payload on the UI/main thread and notify listeners."""
        error = payload.get("error")
        if error is not None:
            self.error_occurred.emit(str(error))
            return

        rows = list(payload.get("rows", ()))
        self._rows = rows
        self._truncated_count = int(payload.get("truncated_count", 0))
        if "max_lane" in payload:
            self._max_lane = int(payload["max_lane"])
        else:
            self._max_lane = max((int(r.get("lane", 0)) for r in rows), default=0)

        if "branch_priority_cache" in payload:
            self._branch_priority_cache = dict(payload["branch_priority_cache"])
        if "head_sha" in payload:
            self._head_sha = payload["head_sha"]
        if "head_branch" in payload:
            self._head_branch = payload["head_branch"]

        if "branch_worktrees" in payload:
            self._branch_worktrees = dict(payload["branch_worktrees"])
        elif rows and isinstance(rows[0].get("branch_worktrees"), dict):
            self._branch_worktrees = dict(rows[0]["branch_worktrees"])
        else:
            self._branch_worktrees = {}

        if "other_worktrees" in payload:
            self._other_worktrees = {
                entry.node_id: entry for entry in payload["other_worktrees"]
            }
        else:
            self._other_worktrees = {
                row["sha"]: row["worktree"]
                for row in rows
                if row.get("worktree") is not None
            }

        for warning in payload.get("warnings", ()):
            self.error_occurred.emit(str(warning))

        self.graph_updated.emit(list(self._rows))

    # ------------------------------------------------------------------
    # pagination & commit reveal (via TaskRunner)
    # ------------------------------------------------------------------

    def load_more_commits(self) -> None:
        """Grow the visible history window by one page and recompute via ``TaskRunner``."""
        if self._repo is None or not self._repo.is_open or not self._repo.path:
            return
        if self._truncated_count <= 0:
            return
        if self._load_more_in_flight or self._reveal_in_flight:
            return

        repo = self._repo
        repo_path = repo.path
        self._history_limit += self._page_size
        limit = self._history_limit
        navigation_tip = self._navigation_tip
        generation = self._load_generation

        self._load_more_in_flight = True
        self.history_loading_changed.emit(True)

        def _work() -> dict[str, Any]:
            worker_repo = RepositoryManager()
            worker_repo.open(repo_path)
            try:
                return GraphViewModel._compute_graph_data(
                    worker_repo,
                    history_limit=limit,
                    navigation_tip=navigation_tip,
                )
            finally:
                worker_repo.close()

        def _on_success(payload: dict[str, Any]) -> None:
            if generation != self._load_generation or self._repo is not repo:
                return
            self._load_more_in_flight = False
            self.apply_graph_data(payload)
            self.history_loading_changed.emit(False)

        def _on_error(exc: Exception) -> None:
            if generation != self._load_generation or self._repo is not repo:
                return
            self._load_more_in_flight = False
            self.error_occurred.emit(str(exc))
            self.history_loading_changed.emit(False)

        def _on_finally() -> None:
            if generation == self._load_generation and self._load_more_in_flight:
                self._load_more_in_flight = False
                self.history_loading_changed.emit(False)

        self._task_runner.submit_read(
            _work,
            on_success=_on_success,
            on_error=_on_error,
            on_finally=_on_finally,
        )

    def cancel_reveal(self) -> None:
        """Cancel any in-flight :meth:`reveal_commit` request."""
        if self._reveal_in_flight:
            self._load_generation += 1
            self._reveal_in_flight = False
            self.history_loading_changed.emit(False)

    def reveal_commit(self, sha: str) -> None:
        """Expand history / pin *sha* as an extra tip until it appears in the graph."""
        if (
            self._repo is None
            or not self._repo.is_open
            or not self._repo.path
            or self._load_more_in_flight
            or self._reveal_in_flight
        ):
            return

        repo = self._repo
        repo_path = repo.path
        limit = max(1, self._history_limit)
        generation = self._load_generation

        self._reveal_in_flight = True
        self.history_loading_changed.emit(True)

        def _work() -> tuple[str, int, dict[str, Any]]:
            worker_repo = RepositoryManager()
            worker_repo.open(repo_path)
            try:
                target = worker_repo.get_commit(sha).sha
                size = limit
                while True:
                    history = worker_repo.get_all_history(max_count=size, extra_tips=[target])
                    if any(commit.sha == target for commit in history):
                        break
                    if len(history) < size:
                        raise GitError("Commit is unavailable in this repository's graph.")
                    size *= 2
                while True:
                    payload = GraphViewModel._compute_graph_data(
                        worker_repo,
                        history_limit=size,
                        navigation_tip=target,
                    )
                    rows = payload["rows"]
                    if any(row.get("sha") == target for row in rows):
                        break
                    if len(rows) < size:
                        raise GitError("Commit could not be displayed in the graph.")
                    size *= 2
                return target, size, payload
            finally:
                worker_repo.close()

        def _on_success(result: tuple[str, int, dict[str, Any]]) -> None:
            if generation != self._load_generation or self._repo is not repo:
                return
            target, size, payload = result
            self._history_limit = size
            self._navigation_tip = target
            self._reveal_in_flight = False
            self.history_loading_changed.emit(False)
            self.apply_graph_data(payload)
            self.commit_revealed.emit(target)
            self.scroll_to_commit_requested.emit(target)

        def _on_error(exc: Exception) -> None:
            if generation != self._load_generation or self._repo is not repo:
                return
            self._reveal_in_flight = False
            self.history_loading_changed.emit(False)
            self.error_occurred.emit(str(exc))

        def _on_finally() -> None:
            if generation == self._load_generation and self._reveal_in_flight:
                self._reveal_in_flight = False
                self.history_loading_changed.emit(False)

        self._task_runner.submit_read(
            _work,
            on_success=_on_success,
            on_error=_on_error,
            on_finally=_on_finally,
        )

    # ------------------------------------------------------------------
    # selection, navigation, search, priority
    # ------------------------------------------------------------------

    def select_commit(self, sha: str) -> None:
        """Forward a user commit selection."""
        self.commit_selected.emit(sha)

    def scroll_to_commit(self, sha: str) -> None:
        """Request scrolling the view to *sha* without forcing selection."""
        if not sha:
            return
        self.scroll_to_commit_requested.emit(sha)

    def get_commit_details(self, sha: str) -> CommitInfo | None:
        """Resolve *sha* to a :class:`CommitInfo`, or ``None`` if unavailable."""
        if self._repo is None or not self._repo.is_open:
            return None
        try:
            return self._repo.get_commit(sha)
        except GitError:
            return None

    def branch_priority_for(self, branch_name: str) -> tuple[int, str]:
        """Return precomputed priority bucket ``(bucket, name)`` for *branch_name*."""
        if not branch_name:
            return (3, "")
        cached = self._branch_priority_cache.get(branch_name)
        if cached is not None:
            return cached
        return (3, branch_name)

    def update_recently_created(self, names: set[str]) -> None:
        """Store and publish branch names created during the current session."""
        self._recently_created = set(names)
        self.recently_created_changed.emit(set(self._recently_created))

    def search_commits(self, query: str) -> list[str]:
        """Case-insensitive search across the full DAG (up to ``SEARCH_HISTORY_MAX_COUNT``)."""
        if not query or not query.strip():
            self.search_results_changed.emit([])
            return []
        if self._repo is None or not self._repo.is_open:
            self.search_results_changed.emit([])
            return []
        try:
            extra_tips = [self._navigation_tip] if self._navigation_tip else None
            history = self._repo.get_all_history(
                max_count=SEARCH_HISTORY_MAX_COUNT,
                extra_tips=extra_tips,
            )
        except GitError:
            self.search_results_changed.emit([])
            return []

        query_lower = query.lower()
        results: list[str] = [
            commit.sha
            for commit in history
            if (
                query_lower in commit.sha.lower()
                or query_lower in commit.message.lower()
                or query_lower in commit.author_name.lower()
            )
        ]
        self.search_results_changed.emit(results)
        return results

    # ------------------------------------------------------------------
    # static worker computation
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_graph_data(
        repo: RepositoryManager,
        error_callback: Callable[[str], None] | None = None,
        history_limit: int = DEFAULT_GRAPH_HISTORY_LIMIT,
        other_worktrees: list[WorktreeChanges] | None = None,
        raw_status: dict[str, int] | None = None,
        branch_worktrees: dict[str, str] | None = None,
        navigation_tip: str | None = None,
    ) -> dict[str, Any]:
        """Compute complete graph layout + metadata dict for *repo*.

        Pure data-in/data-out — safe to invoke on a background worker thread
        with a worker-owned :class:`RepositoryManager`. Raises :class:`GitError`
        on fatal history/layout errors; non-fatal issues (e.g. broken stash or
        sibling worktree) are collected into ``payload["warnings"]`` (or sent
        to *error_callback* when explicitly provided).
        """
        warnings: list[str] = []
        warn: Callable[[str], None] = (
            error_callback if error_callback is not None else warnings.append
        )

        if branch_worktrees is None:
            try:
                branch_worktrees = read_branch_worktrees(repo, warn)
            except GitError as exc:
                warn(str(exc))
                branch_worktrees = {}
        else:
            branch_worktrees = dict(branch_worktrees)

        if other_worktrees is None:
            try:
                other_worktrees = read_other_worktree_changes(repo, warn)
            except GitError as exc:
                warn(str(exc))
                other_worktrees = []
        else:
            other_worktrees = list(other_worktrees)

        extra_tips = [w.head_sha for w in other_worktrees if w.head_sha and w.branch is None]
        if navigation_tip:
            extra_tips.append(navigation_tip)

        history = (
            repo.get_all_history(max_count=history_limit, extra_tips=extra_tips)
            if extra_tips
            else repo.get_all_history(max_count=history_limit)
        )
        branches = repo.branches
        tags = repo.tags
        head_target, head_branch = GraphViewModel._head_info_from(repo)
        if repo.is_bare:
            status = []
        elif raw_status is None:
            status = repo.get_status()
        else:
            status = repo.get_status_from_raw(raw_status)

        try:
            stash_entries = repo.stash_list
        except (GitError, pygit2.GitError, OSError) as exc:
            warn(f"Stash list failed: {exc}")
            stash_entries = []

        # Position stashes relative to timestamps while keeping HEAD-based stashes above HEAD.
        head_idx: int = 0
        if head_target is not None:
            for i, commit in enumerate(history):
                if commit.sha == head_target:
                    head_idx = i
                    break

        for entry in stash_entries:
            stash_ci = GraphViewModel._stash_commit(entry, head_target)
            t = stash_ci.author_time
            idx = 0
            while idx < len(history) and history[idx].author_time > t:
                idx += 1
            while idx < len(history) and history[idx].author_time == t:
                idx += 1
            if stash_ci.parents and stash_ci.parents[0] == head_target:
                idx = min(idx, head_idx)
            history.insert(idx, stash_ci)
            if idx <= head_idx:
                head_idx += 1

        uncommitted_count: int | None = len(status) if status else None

        # Synthesise DAG nodes for dirty sibling worktrees.
        worktrees_by_id = {entry.node_id: entry for entry in other_worktrees}
        for entry in other_worktrees:
            label = entry.branch or f"detached HEAD {entry.head_sha[:7] if entry.head_sha else ''}"
            marker = CommitInfo(
                sha=entry.node_id,
                short_sha="WIP",
                message=f"WIP: {entry.count} files · {label} · {Path(entry.path).name}",
                author_name="",
                author_email="",
                author_time=0,
                committer_name="",
                committer_email="",
                committer_time=0,
                parents=[entry.head_sha] if entry.head_sha else [],
                kind="wip",
            )
            parent_index = next(
                (i for i, commit in enumerate(history) if commit.sha == entry.head_sha),
                0,
            )
            history.insert(parent_index, marker)

        layout = build_graph(
            history,
            branches,
            uncommitted_count=uncommitted_count,
            head_commit_sha=head_target,
        )

        rows = graph_to_dicts(layout)
        if rows:
            rows[0]["branch_worktrees"] = dict(branch_worktrees)

        refs_by_sha = _build_refs_map(tags, head_target)
        branch_refs_by_sha = _build_branch_refs_map(branches)
        for idx, row in enumerate(rows):
            commit = row.get("commit")
            sha = commit["sha"] if commit else ""
            row_refs = list(refs_by_sha.get(sha, []))
            row_branch_refs = [b.to_dict() for b in branch_refs_by_sha.get(sha, [])]
            for branch_dict in row_branch_refs:
                if not branch_dict.get("is_remote") and branch_dict["name"] in branch_worktrees:
                    branch_dict["worktree_path"] = branch_worktrees[branch_dict["name"]]

            has_head_branch = any(
                bool(b.get("is_head"))
                or (
                    head_branch is not None
                    and not bool(b.get("is_remote"))
                    and b.get("name") == head_branch
                )
                for b in row_branch_refs
            )
            row_tags = [
                ref for ref in row_refs if not (ref == "HEAD" and has_head_branch)
            ]

            row["refs"] = row_refs
            row["tags"] = row_tags
            row["branch_refs"] = row_branch_refs

            if row.get("is_uncommitted") and not commit:
                row["sha"] = WIP_SHA
            else:
                row["sha"] = sha
            row["row"] = idx

            ci = row.get("color_index", 0)
            if 0 <= ci < len(BRANCH_PALETTE):
                row["color"] = BRANCH_PALETTE[ci]
            else:
                row["color"] = BRANCH_PALETTE[0]

            if commit:
                row["short_sha"] = commit.get("short_sha", "")
                row["subject"] = commit.get("subject", "")
                row["author_name"] = commit.get("author_name", "")
                row["author_time"] = commit.get("author_time", 0)
                row["parents"] = list(commit.get("parents", []))
                row["kind"] = commit.get("kind", "commit")
            elif row.get("is_uncommitted"):
                row["short_sha"] = "WIP"
                row["subject"] = WIP_MESSAGE
                row["author_name"] = ""
                row["author_time"] = 0
                row["parents"] = [head_target] if head_target else []
                row["kind"] = "wip"
            else:
                row["short_sha"] = ""
                row["subject"] = ""
                row["author_name"] = ""
                row["author_time"] = 0
                row["parents"] = []
                row["kind"] = "commit"

            if sha in worktrees_by_id:
                row["worktree"] = worktrees_by_id[sha]
                row["uncommitted_count"] = worktrees_by_id[sha].count

        try:
            total = repo.count_all_history()
            truncated_count = total - history_limit if total > history_limit else 0
        except (GitError, pygit2.GitError, OSError) as exc:
            truncated_count = 0
            warn(f"Failed to count history: {exc}")

        branch_priority_cache = GraphViewModel._compute_branch_priority_cache(
            repo, branches, head_target,
        )

        return {
            "rows": rows,
            "max_lane": layout.max_lane,
            "truncated_count": truncated_count,
            "branch_priority_cache": branch_priority_cache,
            "head_sha": head_target,
            "head_branch": head_branch,
            "branch_worktrees": branch_worktrees,
            "other_worktrees": other_worktrees,
            "warnings": warnings,
        }

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _clear_graph_state(self) -> None:
        self._rows = []
        self._max_lane = 0
        self._truncated_count = 0
        self._head_sha = None
        self._head_branch = None
        self._other_worktrees = {}
        self._branch_worktrees = {}
        self._branch_priority_cache = {}

    @staticmethod
    def _head_info_from(repo: RepositoryManager) -> tuple[str | None, str | None]:
        """Return ``(head_sha, head_branch_name)`` (branch is ``None`` when unborn/detached)."""
        raw = repo.repo
        if raw.head_is_unborn:
            return None, None
        head = raw.head
        head_sha = str(head.target)
        head_branch = None if raw.head_is_detached else head.shorthand
        return head_sha, head_branch

    @staticmethod
    def _compute_branch_priority_cache(
        repo: RepositoryManager,
        branches: list[BranchInfo],
        head_target: str | None,
    ) -> dict[str, tuple[int, str]]:
        """Precompute ``branch_name -> (bucket, branch_name)`` without touching UI thread.

        Buckets:
        * ``0`` — current HEAD branch.
        * ``1`` — local branch whose tip lies on HEAD's first-parent chain (within 256 hops).
        * ``3`` — remote or unrelated local branch.
        """
        head_ancestor_tips = (
            GraphViewModel._head_ancestor_tips(repo, branches, head_target)
            if head_target
            else set()
        )
        cache: dict[str, tuple[int, str]] = {}
        for branch in branches:
            name = branch.name
            if branch.is_head:
                bucket = 0
            elif (
                head_target
                and branch.target_sha
                and branch.target_sha in head_ancestor_tips
                and not branch.is_remote
            ):
                bucket = 1
            else:
                bucket = 3
            cache[name] = (bucket, name)
        return cache

    @staticmethod
    def _head_ancestor_tips(
        repo: RepositoryManager,
        branches: list[BranchInfo],
        head_target: str,
    ) -> set[str]:
        """Collect branch tip SHAs encountered along HEAD's first-parent chain (max 256 hops)."""
        branch_tips = {b.target_sha for b in branches if b.target_sha}
        if not branch_tips:
            return set()
        reachable: set[str] = set()
        seen: set[str] = set()
        cur_oid: str | None = head_target
        hops = 0
        max_hops = 256
        while cur_oid and cur_oid not in seen and hops < max_hops:
            seen.add(cur_oid)
            if cur_oid in branch_tips:
                reachable.add(cur_oid)
            try:
                commit = repo.repo.revparse_single(cur_oid).peel(pygit2.Commit)
            except (KeyError, pygit2.GitError, ValueError, OSError):
                break
            parents = commit.parent_ids
            cur_oid = str(parents[0]) if parents else None
            hops += 1
        return reachable

    @staticmethod
    def _stash_commit(entry: StashInfo, head_target: str | None) -> CommitInfo:
        """Build a synthetic :class:`CommitInfo` for a stash entry."""
        raw = entry.message
        if ": " in raw:
            raw = raw.split(": ", 1)[1]
        label = f"Stash @{{{entry.index}}}: {raw}"
        parent = entry.parent_sha or head_target
        timestamp = entry.author_time if entry.author_time else int(time.time())
        return CommitInfo(
            sha=entry.sha,
            short_sha=entry.sha[:7],
            message=label,
            author_name="",
            author_email="",
            author_time=timestamp,
            committer_name="",
            committer_email="",
            committer_time=timestamp,
            parents=[parent] if parent else [],
            kind="stash",
        )


__all__ = [
    "DEFAULT_GRAPH_HISTORY_LIMIT",
    "GraphViewModel",
    "SEARCH_HISTORY_MAX_COUNT",
    "WIP_MESSAGE",
    "WIP_SHA",
]
