"""RepositoryManager: open, init, clone, and inspect a Git repository.

The manager is the only object in the Core layer that holds a
``pygit2.Repository``. All higher layers (ViewModels, TUI panels) talk to
it through the typed properties and dataclass return values defined
here; they never touch ``pygit2`` directly. Every public method
translates ``pygit2`` exceptions into domain exceptions from
:mod:`git_py_cli.core.exceptions` so callers see a single, narrow failure
vocabulary.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

import pygit2

from git_py_cli.core.exceptions import (
    GitError,
    InvalidRefError,
    RepositoryNotFoundError,
)
from git_py_cli.core.models import (
    BranchInfo,
    CommitInfo,
    FileChange,
    FileStatus,
    StashInfo,
    TagInfo,
)

SORT_TOPOLOGICAL_TIME: int = pygit2.GIT_SORT_TOPOLOGICAL | pygit2.GIT_SORT_TIME
"""Combined sort flag: topological order primary, committer time as tiebreaker.

Used by :meth:`RepositoryManager.get_history` and
:meth:`RepositoryManager.get_all_history` so the returned list is a
proper ancestor-first commit order, not a flat "newest by time"
list. The graph layout engine in :mod:`git_py_cli.core.graph_v2` assumes
this ordering.
"""

_OPEN_NO_SEARCH: int = (
    int(pygit2.enums.RepositoryOpenFlag.NO_SEARCH)
    if hasattr(getattr(pygit2, "enums", None), "RepositoryOpenFlag")
    else int(getattr(pygit2, "GIT_REPOSITORY_OPEN_NO_SEARCH", 0))
)


@contextlib.contextmanager
def unwrap(repo_or_manager: RepositoryManager | pygit2.Repository) -> Iterator[pygit2.Repository]:
    """Accept either a :class:`RepositoryManager` or a raw ``pygit2.Repository``."""
    if isinstance(repo_or_manager, RepositoryManager):
        yield repo_or_manager.repo
    else:
        yield repo_or_manager


def _delta_status(delta: pygit2.DiffDelta) -> FileStatus:
    """Translate a single ``pygit2`` delta into a :class:`FileStatus`."""
    raw = delta.status
    if raw == pygit2.GIT_DELTA_DELETED:
        return FileStatus.DELETED
    if raw == pygit2.GIT_DELTA_RENAMED:
        return FileStatus.RENAMED
    if raw == pygit2.GIT_DELTA_COPIED:
        return FileStatus.COPIED
    if raw == pygit2.GIT_DELTA_TYPECHANGE:
        return FileStatus.TYPE_CHANGED
    if raw == pygit2.GIT_DELTA_ADDED:
        return FileStatus.NEW
    if raw == pygit2.GIT_DELTA_MODIFIED:
        return FileStatus.MODIFIED
    if raw == pygit2.GIT_DELTA_UNTRACKED:
        return FileStatus.NEW
    return FileStatus.MODIFIED


class RepositoryManager:
    """Facade over :class:`pygit2.Repository` with typed, exception-safe APIs."""

    def __init__(self, path: str | None = None) -> None:
        self._path: str | None = None
        self._repo: pygit2.Repository | None = None
        if path is not None:
            self.open(path)

    # ----- accessors ---------------------------------------------------

    @property
    def path(self) -> str | None:
        """Filesystem path of the currently open repository, or ``None``."""
        return self._path

    @property
    def repo(self) -> pygit2.Repository:
        """Underlying ``pygit2.Repository``. Raises if no repo is open."""
        if self._repo is None:
            raise GitError("No repository is open. Call open() or init() first.")
        return self._repo

    @property
    def is_open(self) -> bool:
        return self._repo is not None

    @property
    def is_bare(self) -> bool:
        return self._repo is not None and self._repo.is_bare

    # ----- lifecycle ---------------------------------------------------

    def open(self, path: str) -> None:
        """Open an existing repository at ``path``.

        On any failure (missing path, not a repo, ``pygit2`` error) the
        previously open repository, if any, is left untouched.
        """
        p = Path(path)
        if not p.exists():
            raise RepositoryNotFoundError(f"Path does not exist: {path}")
        try:
            repo = pygit2.Repository(str(p), flags=_OPEN_NO_SEARCH)
        except pygit2.GitError as exc:
            raise RepositoryNotFoundError(f"Not a Git repository: {path}") from exc
        self.release_handles()
        self._repo = repo
        self._path = str(p)

    def init(
        self,
        path: str,
        initial_head: str = "main",
        bare: bool = False,
    ) -> None:
        """Create a new repository at ``path`` and open it.

        The default is an empty repo (no initial commit); ``HEAD`` is set
        up as an unborn reference pointing at ``initial_head``. On failure
        the previously open repository is left untouched.
        """
        try:
            repo = pygit2.init_repository(path, bare=bare, initial_head=initial_head)
        except pygit2.GitError as exc:
            raise GitError(f"Failed to initialize repository at {path}: {exc}") from exc
        self.release_handles()
        self._repo = repo
        self._path = str(Path(path))

    def clone(
        self,
        url: str,
        path: str,
        bare: bool = False,
        callbacks: pygit2.RemoteCallbacks | None = None,
        ssh_key_path: str | None = None,
    ) -> None:
        """Clone ``url`` to ``path``.

        For SSH URLs (``git@host:path`` / ``ssh://...``) delegates to the
        system ``git`` CLI via :func:`git_py_cli.core.operations._clone_via_cli`
        because prebuilt Windows ``pygit2`` wheels ship without ``libssh2``.
        HTTPS / ``file://`` / ``git://`` URLs go through ``pygit2``.
        """
        from git_py_cli.core.operations import _clone_via_cli, _url_needs_cli_fallback

        if _url_needs_cli_fallback(url):
            _clone_via_cli(url, path, bare=bare, ssh_key_path=ssh_key_path)
            try:
                repo = pygit2.Repository(path)
            except pygit2.GitError as exc:
                self.close()
                raise GitError(
                    f"Cloned {url} to {path}, but failed to open the "
                    f"resulting repository: {exc}",
                ) from exc
            self.release_handles()
            self._repo = repo
            self._path = str(Path(path))
            return

        try:
            repo = pygit2.clone_repository(url, path, bare=bare, callbacks=callbacks)
        except pygit2.GitError as exc:
            raise GitError(f"Failed to clone {url} -> {path}: {exc}") from exc
        self.release_handles()
        self._repo = repo
        self._path = str(Path(path))

    def release_handles(self) -> None:
        """Release cached database files while keeping the repository usable.

        libgit2 retains pack mappings after reads, preventing external repack,
        deletion and directory renames on Windows. ``Repository.free()`` closes
        those handles without destroying the repository; the next read reopens
        them. Call only between operations on this manager's owning thread.
        """
        if self._repo is not None:
            try:
                self._repo.free()
            except pygit2.GitError as exc:
                raise GitError(f"Cannot release repository handles: {exc}") from exc

    def close(self) -> None:
        """Release database handles even if a traceback or caller retains the repo."""
        self.release_handles()
        self._repo = None
        self._path = None

    @staticmethod
    def is_valid(path: str) -> bool:
        """Return ``True`` if ``path`` looks like a Git repository (regular or bare)."""
        p = Path(path)
        if not p.exists():
            return False
        if (p / ".git").exists():
            return True
        if (p / "HEAD").exists() and (p / "objects").exists() and (p / "refs").exists():
            return True
        return False

    # ----- queries (properties) ----------------------------------------

    @property
    def head_commit(self) -> CommitInfo:
        """The commit ``HEAD`` points at. Raises if HEAD is unborn."""
        if self.repo.head_is_unborn:
            raise GitError("HEAD is unborn (repository has no commits yet).")
        try:
            commit = self.repo[self.repo.head.target]
        except (KeyError, pygit2.GitError) as exc:
            raise GitError(f"Cannot resolve HEAD: {exc}") from exc
        return self._to_commit_info(commit)

    @property
    def branches(self) -> list[BranchInfo]:
        """All local and remote-tracking branches known to the repository."""
        result: list[BranchInfo] = []
        head_name = self.repo.head.shorthand if not self.repo.head_is_unborn else None
        for name in self.repo.branches.local:
            try:
                branch = self.repo.lookup_branch(name)
            except Exception:
                continue
            if branch is None or branch.target is None:
                continue
            upstream_name: str | None = None
            upstream_sha: str | None = None
            ahead: int | None = None
            behind: int | None = None
            try:
                up = branch.upstream
            except (ValueError, pygit2.GitError):
                up = None
            if up is not None:
                try:
                    upstream_name = up.shorthand
                    resolved_up = up.resolve()
                    if resolved_up.target is not None:
                        upstream_sha = str(resolved_up.target)
                        ahead, behind = self.repo.ahead_behind(
                            branch.target, resolved_up.target,
                        )
                except (ValueError, pygit2.GitError):
                    pass
            result.append(
                BranchInfo(
                    name=name,
                    is_head=(name == head_name),
                    is_remote=False,
                    upstream=upstream_name,
                    target_sha=str(branch.target),
                    upstream_sha=upstream_sha,
                    ahead=ahead,
                    behind=behind,
                ),
            )
        for name in self.repo.branches.remote:
            try:
                branch = self.repo.lookup_branch(name, pygit2.enums.BranchType.REMOTE)
            except Exception:
                continue
            if branch is None:
                continue
            try:
                resolved = branch.resolve()
                target_sha = None if resolved.target is None else str(resolved.target)
            except Exception:
                target_sha = None
            if target_sha is None:
                continue
            try:
                upstream: str | None = branch.upstream_name
            except (ValueError, AttributeError):
                upstream = name
            result.append(
                BranchInfo(
                    name=name,
                    is_head=False,
                    is_remote=True,
                    upstream=upstream,
                    target_sha=target_sha,
                ),
            )
        return result

    @property
    def tags(self) -> list[TagInfo]:
        """All tags (annotated and lightweight)."""
        result: list[TagInfo] = []
        for ref_name in self.repo.references:
            if not ref_name.startswith("refs/tags/"):
                continue
            name = ref_name[len("refs/tags/"):]
            try:
                ref = self.repo.lookup_reference(ref_name)
                obj = self.repo[ref.target]
            except KeyError as exc:
                raise GitError(f"Cannot resolve tag {name!r}: {exc}") from exc
            if obj.type == pygit2.GIT_OBJECT_TAG:
                tag: pygit2.Tag = obj
                tagger = tag.tagger
                target = tag.target
                target_sha = str(target.id if hasattr(target, "id") else target)
                result.append(
                    TagInfo(
                        name=name,
                        target_sha=target_sha,
                        is_annotated=True,
                        message=tag.message,
                        tagger_name=tagger.name if tagger else None,
                        tagger_email=tagger.email if tagger else None,
                    ),
                )
            else:
                result.append(
                    TagInfo(
                        name=name,
                        target_sha=str(obj.id),
                        is_annotated=False,
                    ),
                )
        return result

    @property
    def stash_list(self) -> list[StashInfo]:
        """All stash entries, most recent first (index 0 is ``stash@{0}``)."""
        result: list[StashInfo] = []
        for idx, entry in enumerate(self.repo.listall_stashes()):
            sha = entry.commit_id if hasattr(entry, "commit_id") else entry
            parent_sha = None
            author_time = 0
            try:
                oid = pygit2.Oid(hex=str(sha))
                commit = self.repo.get(oid)
                if commit is not None:
                    author_time = int(commit.author.time)
                    if commit.parents:
                        parent_sha = str(commit.parents[0].id)
            except Exception:
                pass
            result.append(StashInfo(
                index=idx,
                message=entry.message.strip(),
                sha=str(sha),
                parent_sha=parent_sha,
                author_time=author_time,
            ))
        return result

    # ----- queries (methods) -------------------------------------------

    def get_raw_status(self) -> dict[str, int]:
        """Read status without holding the Python GIL during the worktree scan."""
        from git_py_cli.core.status import read_status

        return read_status(self.repo)

    def get_status(self) -> list[FileChange]:
        """Working-tree and index status as a list of :class:`FileChange`.

        When a file is both staged and modified in the worktree, the
        staged (index) status is reported — matching ``git status``.
        """
        return self.get_status_from_raw(self.get_raw_status())

    def get_status_from_raw(
        self,
        raw_status: dict[str, int],
    ) -> list[FileChange]:
        """Convert a pre-fetched status bitfield dict into :class:`FileChange` items."""
        return [
            FileChange(path=path, status=self._map_status(flag))
            for path, flag in raw_status.items()
        ]

    def get_history(
        self,
        branch: str | None = None,
        max_count: int = 100,
    ) -> list[CommitInfo]:
        """Walk commit history, newest first.

        ``branch`` is a local branch name; ``None`` means ``HEAD``.
        Returns an empty list if the repository has no commits.
        """
        if max_count <= 0:
            return []
        if branch is None:
            if self.repo.head_is_unborn:
                return []
            start = self.repo.head.target
        else:
            try:
                looked_up = self.repo.lookup_branch(branch)
            except (KeyError, ValueError) as exc:
                raise InvalidRefError(f"Unknown branch: {branch!r}") from exc
            if looked_up is None:
                raise InvalidRefError(f"Unknown branch: {branch!r}")
            start = looked_up.target
        result: list[CommitInfo] = []
        for commit in self.repo.walk(start, SORT_TOPOLOGICAL_TIME):
            if len(result) >= max_count:
                break
            result.append(self._to_commit_info(commit))
        return result

    def _collect_all_tip_oids(self) -> set[pygit2.Oid]:
        """Return the set of OIDs reachable from every local/remote/tag tip."""
        if self.repo.head_is_unborn:
            return set()
        # A linked worktree may be detached at a commit unreachable from refs.
        tip_oids: set[pygit2.Oid] = {self.repo.head.target}
        for name in self.repo.branches.local:
            branch = self.repo.lookup_branch(name)
            if branch is not None and branch.target is not None:
                tip_oids.add(branch.target)
        for name in self.repo.branches.remote:
            try:
                ref = self.repo.lookup_reference(f"refs/remotes/{name}")
                ref = ref.resolve()
            except (KeyError, ValueError):
                continue
            if ref.target is not None and isinstance(ref.target, pygit2.Oid):
                tip_oids.add(ref.target)
        for ref_name in self.repo.references:
            if not ref_name.startswith("refs/tags/"):
                continue
            ref = self.repo.lookup_reference(ref_name)
            try:
                tip_oids.add(ref.peel(pygit2.Commit).id)
            except Exception:
                if isinstance(ref.target, pygit2.Oid):
                    tip_oids.add(ref.target)
        return tip_oids

    def get_all_history(
        self, max_count: int = 500, *, extra_tips: list[str] | None = None,
    ) -> list[CommitInfo]:
        """Walk the full commit DAG reachable from any branch (local/remote) or tag.

        ``extra_tips`` includes detached sibling-worktree HEADs in the same
        topological walk without creating or moving any references.
        """
        if max_count <= 0 or self.repo.head_is_unborn:
            return []
        try:
            tip_oids = self._collect_all_tip_oids()
            tip_oids.update(pygit2.Oid(hex=sha) for sha in (extra_tips or []))
            if not tip_oids:
                return []

            revwalk = self.repo.walk(None, SORT_TOPOLOGICAL_TIME)
            for tip in tip_oids:
                revwalk.push(tip)

            result: list[CommitInfo] = []
            for commit in revwalk:
                if len(result) >= max_count:
                    break
                result.append(self._to_commit_info(commit))
            return result
        except (pygit2.GitError, ValueError, KeyError) as exc:
            raise GitError(f"Cannot read repository history: {exc}") from exc

    def count_all_history(self) -> int:
        """Return the total number of commits reachable from any tip."""
        if self.repo.head_is_unborn:
            return 0
        tip_oids = self._collect_all_tip_oids()
        if not tip_oids:
            return 0
        revwalk = self.repo.walk(None, SORT_TOPOLOGICAL_TIME)
        for tip in tip_oids:
            revwalk.push(tip)
        count = 0
        for _commit in revwalk:
            count += 1
        return count

    def get_commit(self, sha: str) -> CommitInfo:
        """Resolve any revision (``HEAD``, branch name, short SHA, full SHA) to a commit."""
        try:
            obj = self.repo.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        return self._to_commit_info(obj)

    def get_commit_changes(self, sha: str) -> list[FileChange]:
        """Return the list of files changed by ``sha`` (vs its first parent).

        The initial commit (``parents == []``) is diffed against the empty
        tree so every introduced file is reported as :attr:`FileStatus.NEW`.
        """
        try:
            obj = self.repo.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        if obj.parent_ids:
            try:
                parent_tree = obj.parents[0].tree
            except (KeyError, ValueError):
                parent_tree = self.repo.TreeBuilder().write()
        else:
            parent_tree = self.repo.TreeBuilder().write()
        try:
            diff = self.repo.diff(parent_tree, obj.tree)
        except (pygit2.GitError, KeyError, ValueError) as exc:
            raise GitError(f"Failed to diff {sha!r}: {exc}") from exc
        result: list[FileChange] = []
        for patch in diff:
            delta = patch.delta
            new_path = delta.new_file.path
            old_path = delta.old_file.path
            path = new_path or old_path
            if path is None:
                continue
            status = _delta_status(delta)
            result.append(FileChange(path=path, status=status))
        return result

    # ----- internals ---------------------------------------------------

    @staticmethod
    def _to_commit_info(commit: pygit2.Commit) -> CommitInfo:
        author = commit.author
        committer = commit.committer
        return CommitInfo(
            sha=str(commit.id),
            short_sha=str(commit.short_id),
            message=commit.message,
            author_name=author.name,
            author_email=author.email,
            author_time=author.time,
            committer_name=committer.name,
            committer_email=committer.email,
            committer_time=committer.time,
            parents=[str(p) for p in commit.parent_ids],
        )

    @staticmethod
    def _map_status(flag: int) -> FileStatus:
        """Translate a pygit2 status bitfield into a :class:`FileStatus`."""
        if flag & pygit2.GIT_STATUS_CONFLICTED:
            return FileStatus.CONFLICTED
        if flag & pygit2.GIT_STATUS_IGNORED:
            return FileStatus.IGNORED
        # Index flags take priority over worktree flags (matches ``git status``).
        if flag & pygit2.GIT_STATUS_INDEX_NEW:
            return FileStatus.NEW
        if flag & pygit2.GIT_STATUS_INDEX_RENAMED:
            return FileStatus.RENAMED
        if flag & pygit2.GIT_STATUS_INDEX_DELETED:
            return FileStatus.DELETED
        if flag & pygit2.GIT_STATUS_INDEX_TYPECHANGE:
            return FileStatus.TYPE_CHANGED
        if flag & pygit2.GIT_STATUS_INDEX_MODIFIED:
            return FileStatus.MODIFIED
        if flag & pygit2.GIT_STATUS_WT_NEW:
            return FileStatus.UNTRACKED
        if flag & pygit2.GIT_STATUS_WT_RENAMED:
            return FileStatus.RENAMED
        if flag & pygit2.GIT_STATUS_WT_DELETED:
            return FileStatus.DELETED
        if flag & pygit2.GIT_STATUS_WT_TYPECHANGE:
            return FileStatus.TYPE_CHANGED
        if flag & pygit2.GIT_STATUS_WT_MODIFIED:
            return FileStatus.MODIFIED
        return FileStatus.MODIFIED


__all__ = ["RepositoryManager", "SORT_TOPOLOGICAL_TIME", "unwrap"]
