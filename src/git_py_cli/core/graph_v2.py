"""Commit graph construction using cell-based lane tracking.

Ported from the keifu project's ``graph.rs`` (Rust + git2-rs).
The algorithm makes a single pass over the commit list (newest first),
assigning lanes, detecting fork points, building connector rows,
and producing per-row cell vectors that describe the exact geometry
for every row of the graph.

Key differences from the old ``graph.py``:

* Cell-based rendering — each row carries a ``list[CellType]`` that
  tells the widget exactly what to draw. No geometry computation in
  the widget layer.
* Fork point detection — commits with 2+ children get their merge
  cells merged into the fork point commit's own row.
* Fork siblings — the first parent of a merge commit that sits on a
  fork point is treated specially so its colour propagates correctly.
* Explicit lane merging — when a branch lane ends and its parent is
  already tracked on a different lane, the ending lane is released.
* Uncommitted changes are handled in core — inserted at position 0
  with a special colour index.
* Deterministic branch colours — ``branch_name_to_color()`` maps
  branch names to palette indices via hashing + hardcoded overrides.

This module is pure Core — no UI/TUI framework imports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from zlib import crc32

from git_py_cli.core.models import BranchInfo, CommitInfo

UNCOMMITTED_COLOR_INDEX: int = 40
"""Special colour index reserved for the uncommitted-changes node.

One past the end of :data:`BRANCH_PALETTE` so that a regular branch
hash can never collide with the WIP marker.
"""

BRANCH_PALETTE: tuple[str, ...] = (
    "#1A5924",  # 0   green
    "#2B4786",  # 1   blue
    "#782B24",  # 2   red
    "#7D5C1A",  # 3   amber
    "#523583",  # 4   violet
    "#1E626A",  # 5   teal
    "#7D2559",  # 6   pink
    "#38684F",  # 7   mint
    "#7F4112",  # 8   orange  (HEAD special)
    "#464B51",  # 9   grey
    "#6A5086",  # 10  lavender
    "#256D2D",  # 11  lime
    "#5A8A3C",  # 12  olive
    "#3B6FB0",  # 13  steel
    "#B5453C",  # 14  rust
    "#C4912E",  # 15  gold
    "#704A9E",  # 16  plum
    "#2D7F8C",  # 17  cyan
    "#C4426E",  # 18  rose
    "#4D7844",  # 19  sage
    "#AD5A28",  # 20  copper
    "#595F6B",  # 21  slate
    "#7C5E9E",  # 22  lilac
    "#41804A",  # 23  pine
    # --- extended palette (24..39): added in 2026-07 to reduce
    # crc32 % 24 collisions in repositories with 60+ branches.
    "#0F4D5C",  # 24  sea
    "#D05B3F",  # 25  coral
    "#9A7B3A",  # 26  bronze
    "#3A4F8C",  # 27  indigo
    "#5BA8C9",  # 28  sky
    "#B8945C",  # 29  sand
    "#7A2E3F",  # 30  burgundy
    "#E8956C",  # 31  peach
    "#A89968",  # 32  khaki
    "#3F8C73",  # 33  jade
    "#A8478B",  # 34  fuchsia
    "#8B5A3C",  # 35  chestnut
    "#2680B0",  # 36  cerulean
    "#9A7CB0",  # 37  wisteria
    "#C4845A",  # 38  sandalwood
    "#5C8C42",  # 39  moss
)
"""40-colour palette used by :class:`ColorAssigner` and the widget layer."""

# Hardcoded overrides ensure that important branches always get the same
# well-known colours, regardless of which repository is open.
_BRANCH_COLOR_OVERRIDES: dict[str, int] = {
    "main": 1,
    "master": 1,
    "develop": 0,
    "dev": 0,
}
"""Case-insensitive mapping from branch name # colour palette index."""

# DEPRECATED: retained for compatibility; HEAD highlighting is now handled
# by the graph layout's regular color assignment.
HEAD_SPECIAL_COLOR_INDEX: int = 8

def _pick_branch_color(name: str) -> int:
    """Return a deterministic palette index for *name*.

    Hardcoded overrides are checked first (case-insensitive); the
    remainder are hashed modulo the palette size. ``zlib.crc32`` is
    used instead of the built-in :func:`hash` because the latter is
    randomised at interpreter startup via ``PYTHONHASHSEED`` and
    would give a different colour for the same branch on every run.
    """
    lower = name.lower()
    override = _BRANCH_COLOR_OVERRIDES.get(lower)
    if override is not None:
        return override
    return crc32(lower.encode("utf-8")) % len(BRANCH_PALETTE)


# Alias kept for documentation cross-reference.
MAIN_COLOR_INDEX: int = 1  # "main"/"master" → blue via overrides


def _sha_color_seed(sha: str) -> int:
    """Deterministic palette seed derived from a commit SHA.

    Used as the fallback starting point for nameless second parents so
    the colour belongs to the *branch* (via its tip SHA) rather than to
    whatever lane the parent happened to land on — two unrelated
    branches reusing one lane at different heights must not collapse
    onto the same lane-number colour (kilocode ``e2be875b``: three
    distinct branches on one lane all painted light-red).
    """
    return crc32(sha.encode("utf-8")) % len(BRANCH_PALETTE)


def _branch_color_priority(branch: BranchInfo) -> tuple[int, bool]:
    """Prefer main/master, then dev/develop, then other refs at shared ancestry."""
    name = branch.name.lower()
    rank = 0 if name in ("main", "master") else 1 if name in ("dev", "develop") else 2
    return rank, branch.is_remote


@dataclass(frozen=True)
class _BranchContinuation:
    branch: BranchInfo
    # A named parent below a merge still identifies its own branch, even if
    # unlabelled commits separate it from the merge's first-parent edge.
    crossed_merge: bool = False


class CellType(IntEnum):
    """Atomic rendering element for one cell of a graph row.

    Integer values allow cheap serialisation (``cell.value``) for view-layer transport.
    """

    EMPTY = 0
    PIPE = 1  # │ vertical line (active lane)
    COMMIT = 2  # ● commit node
    BRANCH_RIGHT = 3  # ╭ branch starts, goes right + down
    BRANCH_LEFT = 4  # ╮ branch starts, goes left + down
    MERGE_RIGHT = 5  # ╰ merge from right, goes up
    MERGE_LEFT = 6  # ╯ merge from left, goes up
    HORIZONTAL = 7  # ─ horizontal line
    HORIZONTAL_PIPE = 8  # ─┼─ horizontal crossing a vertical
    TEE_RIGHT = 9  # ├ T-junction right
    TEE_LEFT = 10  # ┤ T-junction left
    TEE_UP = 11  # ┴ T-junction up (fork middle lane)
    CROSS = 12  # ┼ cross: horizontal + vertical up + vertical down
    # Used at a lane where a child sits above AND a
    # second parent sits below (a fork-merge point
    # whose child and second parent share the lane).
    # The horizontal pipe is the merge connector from
    # the merge commit; the vertical pipes pass
    # through the cell in both directions.


@dataclass
class CellInfo:
    """A single cell with its type and colour payload.

    For most cell types the payload is a single ``color_index``.
    ``HORIZONTAL_PIPE``, ``TEE_RIGHT``, ``TEE_LEFT``, and ``TEE_UP`` carry
    *two* indices: ``(horizontal_color, pipe_color)`` --- when
    ``pipe_color_index`` is non-zero it overrides the vertical-line colour.
    """

    cell_type: CellType
    color_index: int = 0
    pipe_color_index: int = 0
    direction: int = 0
    """For ``CROSS`` cells: ``1`` = horizontal extends to the RIGHT
    (toward the next lane), ``-1`` = to the LEFT (toward the previous
    lane), ``0`` = no horizontal segment.  Bridges the gap between the
    commit-centred vertical pipe and the between-lanes horizontal
    connector — see ``tui.graph_renderer.render_graph_cells`` for the renderer."""

    def to_dict(self) -> dict:
        d: dict = {"t": int(self.cell_type)}
        if self.cell_type == CellType.EMPTY:
            return d
        if self.cell_type in (
            CellType.HORIZONTAL_PIPE,
            CellType.TEE_RIGHT,
            CellType.TEE_LEFT,
            CellType.TEE_UP,
            CellType.CROSS,
        ):
            d["c"] = self.color_index
            # ``pipe_color_index == 0`` is a legitimate palette index
            # (GREEN ``#1A5924``) and must survive the round-trip.  The
            # renderer distinguishes "use the pipe colour" from "fall
            # back to ``color_index``" by checking whether the ``p`` key
            # is present at all.
            d["p"] = self.pipe_color_index
        elif self.cell_type == CellType.BRANCH_LEFT:
            d["c"] = self.color_index
            # A relay-split bend (merge connector owning the trunk left
            # of a fork corridor) carries the corridor colour in
            # ``color_index`` and the bend's own colour in
            # ``pipe_color_index``.  Plain bends keep both equal and
            # serialise without ``p`` so the renderer falls back to the
            # single-colour path.
            if self.pipe_color_index != self.color_index:
                d["p"] = self.pipe_color_index
        else:
            d["c"] = self.color_index
        if self.cell_type == CellType.CROSS and self.direction:
            d["d"] = self.direction
        if self.cell_type in (
            CellType.HORIZONTAL,
            CellType.HORIZONTAL_PIPE,
        ) and self.direction:
            # Trimmed horizontal: ``-1`` paints only the left half of
            # the cell's span (stops at the next lane centre), ``+1``
            # only the right half.  Used for the incoming cell of an
            # up-bend so the track does not protrude past the bend.
            d["d"] = self.direction
        return d

    @staticmethod
    def empty() -> CellInfo:
        return CellInfo(CellType.EMPTY)

    @staticmethod
    def pipe(color: int) -> CellInfo:
        return CellInfo(CellType.PIPE, color_index=color)

    @staticmethod
    def commit(color: int) -> CellInfo:
        return CellInfo(CellType.COMMIT, color_index=color)

    @staticmethod
    def branch_right(color: int) -> CellInfo:
        return CellInfo(CellType.BRANCH_RIGHT, color_index=color)

    @staticmethod
    def branch_left(color: int) -> CellInfo:
        # ``pipe_color_index`` mirrors ``color_index`` so a plain bend
        # serialises without ``p`` (see ``to_dict``); a relay-split bend
        # (corridor continuation in a different colour) sets the two
        # indices explicitly.
        return CellInfo(CellType.BRANCH_LEFT, color_index=color, pipe_color_index=color)

    @staticmethod
    def merge_right(color: int) -> CellInfo:
        return CellInfo(CellType.MERGE_RIGHT, color_index=color)

    @staticmethod
    def merge_left(color: int) -> CellInfo:
        return CellInfo(CellType.MERGE_LEFT, color_index=color)

    @staticmethod
    def horizontal(color: int, direction: int = 0) -> CellInfo:
        return CellInfo(CellType.HORIZONTAL, color_index=color, direction=direction)

    @staticmethod
    def horizontal_pipe(h_color: int, p_color: int, direction: int = 0) -> CellInfo:
        return CellInfo(
            CellType.HORIZONTAL_PIPE,
            color_index=h_color,
            pipe_color_index=p_color,
            direction=direction,
        )

    @staticmethod
    def tee_right(color: int) -> CellInfo:
        return CellInfo(CellType.TEE_RIGHT, color_index=color)

    @staticmethod
    def tee_left(color: int) -> CellInfo:
        return CellInfo(CellType.TEE_LEFT, color_index=color)

    @staticmethod
    def tee_up(color: int) -> CellInfo:
        return CellInfo(CellType.TEE_UP, color_index=color)

    @staticmethod
    def cross(h_color: int, p_color: int, direction: int = 0) -> CellInfo:
        """Cross-junction (┼): horizontal + vertical up + vertical down.

        *h_color* is the horizontal/vertical-down colour (the merge
        connector + the lane continuation down to the second parent).
        *p_color* overrides the vertical-up colour (the pipe to the
        child above).
        *direction* — ``1`` to extend the horizontal RIGHTWARD by one
        lane width, ``-1`` to extend LEFTWARD, ``0`` for no horizontal
        stub.  The renderer in ``tui.graph_renderer.render_graph_cells`` uses
        this to bridge the ``lane_w / 2`` gap between the commit-
        centred vertical pipe and the between-lanes horizontal
        connector at the merge commit's row.
        """
        return CellInfo(
            CellType.CROSS,
            color_index=h_color,
            pipe_color_index=p_color,
            direction=direction,
        )


@dataclass
class GraphNode:
    """A row in the commit graph — either a real commit, an uncommitted-changes
    marker, or a fork-connector row (``commit is None``)."""

    commit: CommitInfo | None = None
    lane: int = 0
    color_index: int = 0
    branch_names: list[str] = field(default_factory=list)
    is_head: bool = False
    is_uncommitted: bool = False
    uncommitted_count: int | None = None
    cells: list[CellInfo] = field(default_factory=list)

    def to_dict(self) -> dict:
        commit_dict = None
        if self.commit is not None:
            commit_dict = {
                "sha": self.commit.sha,
                "short_sha": self.commit.short_sha,
                "subject": _subject(self.commit.message),
                "author_name": self.commit.author_name,
                "author_email": self.commit.author_email,
                "author_time": self.commit.author_time,
                "parents": list(self.commit.parents),
                "kind": self.commit.kind,
            }
        return {
            "commit": commit_dict,
            "lane": self.lane,
            "color_index": self.color_index,
            "branch_names": list(self.branch_names),
            "is_head": self.is_head,
            "is_uncommitted": self.is_uncommitted,
            "uncommitted_count": self.uncommitted_count,
            "cells": [c.to_dict() for c in self.cells],
        }


@dataclass
class GraphLayout:
    """Complete graph layout."""

    nodes: list[GraphNode]
    max_lane: int


# ---------------------------------------------------------------------------
# ColorAssigner
# ---------------------------------------------------------------------------


class ColorAssigner:
    """Manages allocation of colour indices for graph lanes.

    Colour assignment is **deterministic by branch name** (``_pick_branch_color``)
    so the same branch always gets the same colour across sessions.
    When a commit carries no branch name (mid-history commit) the lane
    simply re-uses the colour that was already assigned to it.
    """

    def __init__(self) -> None:
        self._lane_colors: dict[int, int] = {}
        self._used_colors: set[int] = set()
        self._main_lane: int | None = None
        self._main_color: int = 1  # main/master → blue via overrides
        # Legacy bookkeeping retained for compatibility with the old lane API.
        self._in_fork: bool = False

    # -- public API --------------------------------------------------------

    def advance_row(self) -> None:
        """Called at the start of each commit row."""
        pass

    def is_main_lane(self, lane: int) -> bool:
        return self._main_lane == lane

    def get_main_color(self) -> int:
        return self._main_color

    def continue_lane(self, lane: int) -> int:
        """Return the colour for *lane*, assigning one if necessary."""
        if lane in self._lane_colors:
            return self._lane_colors[lane]
        return self._pick_fallback(lane)

    def assign_main_color(self, lane: int, branch_name: str | None = None) -> int:
        """Reserve the main-lane colour, derived from *branch_name*."""
        self._main_lane = lane
        color = _pick_branch_color(branch_name or "main")
        self._main_color = color
        self._set_lane_color(lane, color)
        return color

    def assign_color(
        self, lane: int, branch_name: str | None = None, *, seed: int | None = None
    ) -> int:
        """Allocate a colour for *lane* derived from *branch_name*.

        *seed* replaces the lane number as the fallback starting point —
        a nameless parent seeded by its own SHA keeps one colour for the
        whole branch instead of inheriting whatever the lane number
        yields (two unrelated branches reusing one lane would otherwise
        paint in the same fallback colour — kilocode ``e2be875b``).
        """
        if branch_name:
            color = _pick_branch_color(branch_name)
        else:
            color = self._pick_fallback(lane, seed)
        self._set_lane_color(lane, color)
        return color

    def assign_fork_sibling_color(
        self, lane: int, branch_name: str | None = None, *, seed: int | None = None
    ) -> int:
        """Allocate a colour for a fork-sibling lane."""
        return self.assign_color(lane, branch_name, seed=seed)

    def begin_fork(self) -> None:
        """Legacy hook retained for compatibility with old callers."""
        self._in_fork = True

    def end_fork(self) -> None:
        """Legacy hook retained for compatibility with old callers."""
        self._in_fork = False

    def release_lane(self, lane: int) -> None:
        """Free *lane*'s colour so it can be reused."""
        if lane in self._lane_colors:
            self._used_colors.discard(self._lane_colors.pop(lane))

    # -- internals ---------------------------------------------------------

    def _pick_fallback(self, lane: int, seed: int | None = None) -> int:
        """Sequential fallback when no branch name is available.

        *seed* (typically derived from the parent SHA) shifts the
        starting candidate so different nameless branches landing on
        the same lane do not all collapse onto the lane's own colour.
        """
        start = seed if seed is not None else lane
        for offset in range(len(BRANCH_PALETTE)):
            candidate = (start + offset) % len(BRANCH_PALETTE)
            if candidate not in self._used_colors:
                self._used_colors.add(candidate)
                return candidate
        return start % len(BRANCH_PALETTE)

    def _set_lane_color(self, lane: int, color: int) -> None:
        self._lane_colors[lane] = color
        self._used_colors.add(color)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def build_graph(
    commits: list[CommitInfo],
    branches: list[BranchInfo],
    uncommitted_count: int | None = None,
    head_commit_sha: str | None = None,
) -> GraphLayout:
    """Build a cell-based graph layout from *commits* (newest first).

    Parameters
    ----------
    commits:
        Commit history, newest first.
    branches:
        All known branches (local + remote).
    uncommitted_count:
        Pass a non-negative integer when there are uncommitted changes and
        a synthetic WIP node should appear above HEAD.  ``None`` means
        no uncommitted node.
    head_commit_sha:
        The SHA that HEAD points to.  Used to position the uncommitted
        node correctly.
    """
    if not commits:
        if uncommitted_count is not None:
            return GraphLayout(
                nodes=[
                    GraphNode(
                        commit=None,
                        lane=0,
                        color_index=UNCOMMITTED_COLOR_INDEX,
                        is_uncommitted=True,
                        uncommitted_count=uncommitted_count,
                        cells=[CellInfo.commit(UNCOMMITTED_COLOR_INDEX)],
                    )
                ],
                max_lane=0,
            )
        return GraphLayout(nodes=[], max_lane=0)

    # SHA -> list of branch names
    oid_to_branches: dict[str, list[str]] = {}
    color_branch_at_tip: dict[str, BranchInfo] = {}
    head_oid: str | None = None
    for branch in branches:
        if branch.target_sha:
            oid_to_branches.setdefault(branch.target_sha, []).append(branch.name)
            previous = color_branch_at_tip.get(branch.target_sha)
            if previous is None or (
                _branch_color_priority(branch), branch.name
            ) < (_branch_color_priority(previous), previous.name):
                color_branch_at_tip[branch.target_sha] = branch
            if branch.is_head:
                head_oid = branch.target_sha

    # Fallback: use the parameter if branches didn't yield a HEAD
    if head_oid is None:
        head_oid = head_commit_sha

    # SHA -> row index
    oid_to_row: dict[str, int] = {c.sha: i for i, c in enumerate(commits)}

    # ``nodes_by_sha`` maps a commit's SHA to its index in the
    # ``nodes`` list built by the main loop below.  R3.1 (P1):
    # replacing the previous ``any(n.commit.sha == ...)`` linear
    # scans over the (already-processed) ``nodes`` list — O(n²) on
    # a 5 000-commit repo.  The dict is updated every time
    # ``nodes.append(...)`` runs so callers always see a current
    # snapshot.
    nodes_by_sha: dict[str, int] = {}

    # Detect fork points (commits with 2+ children in the visible history)
    parent_children: dict[str, list[str]] = {}
    for commit in commits:
        for parent_sha in commit.parents:
            if parent_sha in oid_to_row:
                parent_children.setdefault(parent_sha, []).append(commit.sha)
    fork_points: set[str] = {
        parent for parent, children in parent_children.items() if len(children) >= 2
    }

    # Reserve HEAD's lane for WIP before routing any stash edges. Moving
    # stash nodes after layout would leave their intervening pipes behind.
    # A clean worktree needs no reservation: its newest stash can naturally
    # occupy the same lane as its base commit.
    has_wip = uncommitted_count is not None and uncommitted_count >= 0
    reserve_head_lane = has_wip and head_oid in oid_to_row and any(
        c.kind == "stash" and c.parents and c.parents[0] == head_oid
        for c in commits[:oid_to_row[head_oid]]
    )
    if reserve_head_lane:
        # WIP is another child of HEAD, though its row is inserted later.
        # All stash edges must converge at HEAD rather than at a stash.
        fork_points.add(head_oid)

    # Lane tracking: each lane holds the SHA it is currently tracking (or None)
    lanes: list[str | None] = [head_oid] if reserve_head_lane else []
    nodes: list[GraphNode] = []
    max_lane: int = 0

    color_assigner = ColorAssigner()
    oid_color_index: dict[str, int] = {}
    lane_color_index: dict[int, int] = {}
    # A ref labels a commit; it does not necessarily own its history. Track
    # named first-parent continuations by SHA, independently of lane reuse,
    # so an idle branch at an older tip cannot recolour the continuing branch.
    continuing_branches: dict[str, _BranchContinuation] = {}
    if reserve_head_lane:
        head_branch = color_branch_at_tip.get(head_oid)
        head_color = color_assigner.assign_main_color(0, head_branch.name if head_branch else None)
        oid_color_index[head_oid] = head_color
        lane_color_index[0] = UNCOMMITTED_COLOR_INDEX
    # Lane -> colour of a pending merge connector: set when a second
    # (non-first) parent is placed on a fresh lane.  Unlike
    # ``lane_color_index`` this is written even for the branch-name
    # fallback colour (the anti-poisoning rule at the placement site
    # deliberately skips ``lane_color_index`` there) — and it is
    # consulted ONLY by the fork-connector colour picks, so it cannot
    # poison ``continue_lane`` or pipe colouring.  Without it the
    # arrival bend of a merge connector falls back to the lane NUMBER
    # while the trunk pipe uses the oid fallback, painting one
    # connector in two colours (kilocode ``df9e1fb1``).
    connector_lane_color: dict[int, int] = {}

    for commit in commits:
        color_assigner.advance_row()

        # Find the lane tracking this commit OID (if any)
        commit_lane_opt: int | None = None
        for i, lo in enumerate(lanes):
            if lo == commit.sha:
                commit_lane_opt = i
                break

        lane: int
        if commit_lane_opt is not None:
            lane = commit_lane_opt
        else:
            empty = _find_empty_lane(lanes)
            if empty is not None:
                lane = empty
            else:
                lanes.append(None)
                lane = len(lanes) - 1

        # --- fork point handling: multiple lanes track the same commit ---
        fork_lanes: list[int] = [i for i, lo in enumerate(lanes) if lo == commit.sha]

        def _fork_lane_color(ln: int) -> int:
            """Lane colour for fork-connector picks: live cache first,
            then the pending merge-connector colour (a fallback-coloured
            second parent deliberately never entered ``lane_color_index``),
            then the lane number as a last resort."""
            c = lane_color_index.get(ln)
            if c is None:
                c = connector_lane_color.get(ln, ln)
            return c

        # Snapshot the colour of every fork lane NOW, before the
        # fork-connector handling releases those lanes. The CROSS
        # cell placed at a fork-merge point needs the lane's
        # original colour (the child's branch colour) for the
        # vertical-up pipe; once ``lane_color_index.pop(ml)`` runs
        # below the colour is gone and the CROSS cell would fall
        # back to the second parent's colour, blending the two
        # connections visually.
        fork_lane_colors: dict[int, int] = {ml: _fork_lane_color(ml) for ml in fork_lanes}
        # Track the fork lanes (children lanes) so that, when this
        # commit is also a merge, a second parent landing on one of
        # these lanes can be drawn with a CROSS cell at the
        # intersection. The set is captured BEFORE the fork connector
        # cells are merged into the commit's row and BEFORE the lanes
        # are released, because we need to know which lanes are about
        # to be freed (those lanes have a child of this commit).
        fork_lane_set: set[int] = set(fork_lanes)

        # ``child_lane_set`` collects the lanes of every child of
        # *this* commit. ``fork_lane_set`` only knows about lanes that
        # are tracking the commit SHA right now; for a fork-merge
        # commit whose children landed on different lanes earlier
        # (e.g. ``gpt-researcher`` ``409b8b60`` — children ``18d4051``
        # on lane 0 and ``3080b0c4`` on lane 1, only the latter left
        # ``lanes[0] == commit.sha`` at processing time), the second
        # parent can collide with a child's lane that ``fork_lane_set``
        # does NOT cover. Building the child-lane set from
        # ``parent_children`` + the already-processed ``nodes`` list
        # is the only way to detect every such case.
        #
        # R3.1 (P1): use ``nodes_by_sha`` (O(1) dict lookup) instead
        # of the previous ``for n in nodes: if n.commit.sha == ...``
        # linear scan that made the per-commit block O(n).
        child_lane_set: set[int] = set()
        for child_sha in parent_children.get(commit.sha, []):
            child_idx = nodes_by_sha.get(child_sha)
            if child_idx is None:
                continue
            child_lane_set.add(nodes[child_idx].lane)
        fork_lane_set |= child_lane_set
        # Also snapshot the colour of any child lane not already in
        # ``fork_lane_colors``. ``oid_color_index`` carries the
        # commit's assigned colour even after the lane was released.
        for cl in child_lane_set:
            if cl not in fork_lane_colors:
                # Find the child SHA again to look up its colour.
                for child_sha in parent_children.get(commit.sha, []):
                    child_idx = nodes_by_sha.get(child_sha)
                    if child_idx is None:
                        continue
                    child_node = nodes[child_idx]
                    if child_node.lane != cl:
                        continue
                    fork_lane_colors[cl] = lane_color_index.get(cl)
                    if fork_lane_colors[cl] is None:
                        fork_lane_colors[cl] = oid_color_index.get(child_sha, cl)
                    break
        fork_merging_cells: list[CellInfo] | None = None
        fork_merging_lanes: list[tuple[int, int]] = []
        fork_main_lane: int = 0
        merging_lanes: list[tuple[int, int]] = []
        connector_active_lanes: list[str | None] = []
        if len(fork_lanes) >= 2:
            fork_main_lane = min(fork_lanes)
            for fl in fork_lanes:
                if fl == fork_main_lane:
                    continue
                color = lane_color_index.get(fl)
                if color is None:
                    # Lane-colour cache miss (the lane was released and
                    # reused): fall back to the child-colour snapshot,
                    # which resolves the colour from the child commit's
                    # own oid entry.  The old fallback (the fork point's
                    # own colour) flattened the whole corridor into one
                    # colour whenever the cache was poisoned — e.g. by
                    # a stash lane reuse (kilocode ``bdb9070a``).
                    color = fork_lane_colors.get(fl, fl)
                merging_lanes.append((fl, color))

            for ml, _ in merging_lanes:
                if ml > max_lane:
                    max_lane = ml
            if fork_main_lane > max_lane:
                max_lane = fork_main_lane

            for ml, _ in merging_lanes:
                if ml < len(lanes):
                    lanes[ml] = None
                    color_assigner.release_lane(ml)
                    lane_color_index.pop(ml, None)
                    connector_lane_color.pop(ml, None)

            # Snapshot the lane table for the fork-connector build,
            # which is deferred until the commit's own colour is
            # decided (the corridor takes the commit's final colour —
            # see the call site below).  Parent processing in between
            # rewrites ``lanes``, so the pre-parent state must be
            # captured here.
            connector_active_lanes = list(lanes)

        # --- determine colour index ---
        color_branch = color_branch_at_tip.get(commit.sha)
        continuation = continuing_branches.pop(commit.sha, None)
        crossed_merge = False
        if continuation is not None and (
            color_branch is None or (
                not continuation.crossed_merge
                and color_branch.name.lower() not in _BRANCH_COLOR_OVERRIDES
            )
        ):
            color_branch = continuation.branch
            crossed_merge = continuation.crossed_merge
        primary_branch = color_branch.name if color_branch else None

        if color_branch is not None and commit.kind == "commit" and commit.parents:
            parent_sha = commit.parents[0]
            previous = continuing_branches.get(parent_sha)
            if previous is None or (
                _branch_color_priority(color_branch) < _branch_color_priority(previous.branch)
            ):
                continuing_branches[parent_sha] = _BranchContinuation(
                    color_branch, crossed_merge or len(commit.parents) > 1,
                )
        # Only the first parent continues the merging branch. Other parents
        # keep their own colours; explicit named parents remain boundaries.

        commit_color_index: int
        if commit_lane_opt is not None:
            # Prefer the resolved branch over a lane's fallback, while
            # preserving explicit side-branch colours below a merge.
            if primary_branch is not None:
                commit_color_index = color_assigner.assign_color(
                    lane, primary_branch
                )
            else:
                commit_color_index = color_assigner.continue_lane(lane)
        elif not reserve_head_lane and (not nodes or all(n.commit is None for n in nodes)):
            commit_color_index = color_assigner.assign_main_color(lane, primary_branch)
        else:
            commit_color_index = color_assigner.assign_color(lane, primary_branch)
        if commit.kind == "wip":
            commit_color_index = UNCOMMITTED_COLOR_INDEX
        oid_color_index[commit.sha] = commit_color_index
        lane_color_index[lane] = commit_color_index

        # Clear this commit's lane
        if lane < len(lanes):
            lanes[lane] = None

        # --- process parents ---
        # Parents that fall outside the loaded window (history is
        # truncated at ``history_limit``) are kept: registering them
        # on a lane lets the pipe continue to the bottom edge of the
        # graph instead of ending in a half-cell stub right under the
        # commit (GitKraken renders truncated lanes the same way).
        # The SHA can never match a later row — if it were in the
        # window it would be in ``oid_to_row`` — so the lane simply
        # runs off the bottom.  When two in-window commits share the
        # same off-window parent, the second one finds the lane
        # already tracking it and the lines converge before leaving
        # the window, mirroring the fork point below the boundary.
        valid_parents: list[str] = list(commit.parents)

        fork_sibling_color: int | None = None

        if len(valid_parents) >= 2:
            color_assigner.begin_fork()

        parent_lanes: list[tuple[str, int, bool, int, bool]] = []
        # (parent_sha, parent_lane, was_existing, color, already_shown)

        for parent_idx, parent_sha in enumerate(valid_parents):
            existing_parent_lane: int | None = None
            for i, lo in enumerate(lanes):
                if lo == parent_sha:
                    existing_parent_lane = i
                    break

            # R3.1 (P1): the previous implementation did a linear
            # ``any(n.commit.sha == parent_sha for n in nodes)`` which
            # made the whole loop O(n²) on 5 000-commit repos.  The
            # ``nodes_by_sha`` dict lets us resolve any "is this
            # commit already rendered?" question in O(1).
            parent_already_shown = nodes_by_sha.get(parent_sha) is not None

            parent_lane: int
            was_existing: bool
            parent_color: int

            if existing_parent_lane is not None:
                if (
                    parent_idx == 0
                    and parent_sha in fork_points
                    and len(valid_parents) >= 2
                ):
                    # Merge commit whose first parent is a fork point:
                    # keep parent on the same lane as commit and
                    # force ``final_color_index`` to ``main_color`` so
                    # the merge reads as the main line's colour.
                    lanes[lane] = parent_sha
                    main_c = color_assigner.get_main_color()
                    color = main_c if color_assigner.is_main_lane(lane) else commit_color_index
                    fork_sibling_color = color
                    lane_color_index[lane] = color
                    parent_lane = lane
                    was_existing = False
                    parent_color = color
                elif parent_idx == 0 and parent_sha in fork_points:
                    # Single-parent commit whose parent sits on a
                    # fork-point lane (the legacy path).  Keep
                    # parent on the same lane as commit, but DO NOT
                    # overwrite the lane colour with the main line's
                    # colour — that clobbers a side-branch tip's own
                    # ``commit_color_index`` (e.g. the
                    # ``3mk4yl/fix-dict-unhashable-bug`` GOLD tip
                    # would otherwise be repainted as BLUE/master).
                    lanes[lane] = parent_sha
                    parent_lane = lane
                    was_existing = False
                    parent_color = commit_color_index
                else:
                    color = lane_color_index.get(existing_parent_lane)
                    if color is None:
                        color = oid_color_index.get(parent_sha, existing_parent_lane)
                    parent_lane = existing_parent_lane
                    was_existing = True
                    parent_color = color
            elif parent_idx == 0:
                lanes[lane] = parent_sha
                oid_color_index[parent_sha] = commit_color_index
                parent_lane = lane
                was_existing = False
                parent_color = commit_color_index
            else:
                empty = _find_empty_lane(lanes)
                if empty is not None:
                    new_lane = empty
                else:
                    lanes.append(None)
                    new_lane = len(lanes) - 1
                lanes[new_lane] = parent_sha
                parent_tip = color_branch_at_tip.get(parent_sha)
                parent_branch = parent_tip.name if parent_tip else None
                new_color = color_assigner.assign_fork_sibling_color(
                    new_lane, parent_branch, seed=_sha_color_seed(parent_sha)
                )
                oid_color_index[parent_sha] = new_color
                # Deliberately do NOT overwrite ``lane_color_index[new_lane]``
                # with ``new_color`` when ``new_color`` is a fallback
                # (``primary_branch is None``).  Doing so poisons the
                # lane cache for every later commit that lands on this
                # lane via ``continue_lane()`` and renders the mainline
                # around a merge commit in the fork-sibling fallback
                # colour (e.g. ``gpt-researcher`` mainline around
                # ``31b22352`` drawn in PINK instead of BLUE/master).
                # The branch-name case is harmless: when the parent
                # itself is processed its ``commit_lane_opt`` branch
                # calls ``assign_color(lane, primary_branch)`` and
                # writes the correct lane colour anyway.
                if parent_branch is not None:
                    lane_color_index[new_lane] = new_color
                # The pending connector's colour is tracked separately so
                # the arrival bend (fork-connector build at the parent's
                # row) uses the SAME colour the departure corridor and
                # the trunk pipe already use — see the declaration of
                # ``connector_lane_color`` above.
                connector_lane_color[new_lane] = new_color
                parent_lane = new_lane
                was_existing = False
                parent_color = new_color

            parent_lanes.append(
                (parent_sha, parent_lane, was_existing, parent_color, parent_already_shown)
            )

        final_color_index = (
            fork_sibling_color if fork_sibling_color is not None else commit_color_index
        )

        # When a commit is BOTH a fork point (has children) AND
        # has a second parent whose lane coincides with a child's
        # lane, GitKraken-style rendering keeps the second
        # parent on the SAME lane as the child and lets a
        # dedicated ``CROSS`` cell at the intersection make
        # both connections (merge from below + branch to above)
        # visually unambiguous. The second parent therefore
        # stays on its natural lane; nothing is reshuffled here.
        # See ``_build_row_cells`` for the ``CROSS`` placement.
        if merging_lanes:
            # Deferred connector build: the commit's own colour is
            # decided only now, and the corridor's trunk pipe must
            # match it (the old pre-build needed a fixup pass for the
            # half-cell under the dot — kilocode ``22149292``).  The
            # lane table is rewritten by parent processing in between,
            # so the pre-parent snapshot captured above is used.
            fork_merging_cells = _build_fork_connector_cells(
                fork_main_lane,
                final_color_index,
                merging_lanes,
                connector_active_lanes,
                oid_color_index,
                lane_color_index,
                max_lane,
            )
            fork_merging_lanes = list(merging_lanes)

        if lane > max_lane:
            max_lane = lane
        for _, pl, _, _, _ in parent_lanes:
            if pl > max_lane:
                max_lane = pl

        # Detect lane merge
        lane_merge: tuple[int, int] | None = None
        for _, pl, was_existing, color, _ in parent_lanes:
            if was_existing and pl != lane:
                lane_merge = (pl, color)
                break

        # Build cells
        cells = _build_row_cells(
            lane,
            final_color_index,
            parent_lanes,
            lanes,
            oid_color_index,
            lane_color_index,
            max_lane,
            fork_lane_set=fork_lane_set,
            fork_lane_colors=fork_lane_colors,
        )

        # Merge fork connector cells into the commit's own cells so the
        # branching is rendered directly from the fork point commit node.
        # The fork connector already supplies the correct horizontal and
        # pipe colours, so the cells are used as-is.
        # EXCEPTION: a CROSS cell already placed by ``_build_row_cells``
        # at a fork-merge point (second parent sharing a fork lane)
        # must NOT be overwritten by the fork connector's TEE_UP /
        # MERGE_LEFT — the cross carries the merge-from-below +
        # branch-to-above semantic that the curve alone would lose.
        # The CROSS cell occupies the lane centre (col = lane * 2), so
        # the fork connector's TEE_UP at that col is dropped, but the
        # rest of the connector (horizontal at lane centres 1, 3, 5…,
        # TEE_UP / MERGE_LEFT at other fork lanes, and PIPE at
        # unrelated lanes) is merged in.
        if fork_merging_cells is not None:
            # Priority rule (update2 B4): when the row carries CROSS
            # cells (a second parent landed on a fork lane) the MERGE
            # connector owns the horizontal track between the commit
            # and each CROSS — the forking branch's colour appears
            # only going up from the CROSS and on fork segments beyond
            # it.  ``_build_row_cells`` already wrote the merge
            # connector in the second parent's colour, so the fork
            # connector must not overwrite those columns.
            merge_own_cols: set[int] = set()
            for col_e, cell_e in enumerate(cells):
                if cell_e.cell_type != CellType.CROSS:
                    continue
                if cell_e.direction == -1:
                    merge_own_cols.update(range(lane * 2, col_e))
                elif cell_e.direction == 1:
                    merge_own_cols.update(range(col_e + 1, lane * 2 + 1))
            # Left-merge protection (update2 follow-up): when the commit
            # is BOTH a fork point (children on lanes to the right) AND
            # a merge whose parent sits on a lane to the LEFT, the fork
            # connector's plain PIPE cells would clobber the merge
            # connector drawn by ``_build_row_cells`` — the TEE junction
            # on the parent's lane and the HORIZONTAL_PIPE crossings in
            # between — leaving a disconnected stub that crosses one
            # parallel pipe and breaks off (kilocode ``a87ddecf``).
            left_merge_cols: set[int] = set()
            left_merge_color: int | None = None
            for _psha, pl, _wex, pcol, _ash in parent_lanes:
                if pl < lane and pl not in fork_lane_set:
                    left_merge_cols.update(range(pl * 2, lane * 2))
                    if left_merge_color is None:
                        left_merge_color = pcol
            # Right-merge trunk protection (kilocode ``1a3c7191``): when
            # the commit is BOTH a fork point AND a merge whose second
            # parent bends down (``BRANCH_LEFT``) LEFT of every fork
            # bend, the merge connector owns the track from the commit
            # to that bend — the second parent's colour must run all
            # the way into the commit node instead of stopping at the
            # bend's half-cell arm.  Same ownership rule as
            # ``merge_own_cols`` for CROSS fork-merge points.
            right_bend_cols: list[int] = []
            right_bend_span: set[int] = set()
            first_fork_bend_col = (
                min(ml * 2 for ml, _ in fork_merging_lanes)
                if fork_merging_lanes
                else None
            )
            for col_e, cell_e in enumerate(cells):
                if (
                    cell_e.cell_type == CellType.BRANCH_LEFT
                    and col_e > lane * 2
                    and (first_fork_bend_col is None or col_e < first_fork_bend_col)
                ):
                    right_bend_cols.append(col_e)
                    # The merge connector owns these columns outright —
                    # including the gap cell left of the bend, which the
                    # fork connector would otherwise paint in the
                    # corridor colour half a cell early.
                    right_bend_span.update(range(lane * 2, col_e))
            while len(cells) < len(fork_merging_cells):
                cells.append(CellInfo.empty())
            for fci, fc in enumerate(fork_merging_cells):
                if fc.cell_type == CellType.EMPTY:
                    continue
                existing = cells[fci]
                if existing.cell_type in (
                    CellType.BRANCH_RIGHT,
                    CellType.BRANCH_LEFT,
                    CellType.MERGE_LEFT,
                    CellType.MERGE_RIGHT,
                    CellType.CROSS,
                ):
                    continue
                if fci in merge_own_cols and existing.cell_type in (
                    CellType.TEE_RIGHT,
                    CellType.TEE_LEFT,
                    CellType.HORIZONTAL,
                    CellType.HORIZONTAL_PIPE,
                ):
                    continue
                if fci in right_bend_span:
                    continue
                if (
                    fci in left_merge_cols
                    and fc.cell_type == CellType.PIPE
                    and existing.cell_type != CellType.EMPTY
                ):
                    continue
                cells[fci] = fc
            # The fork's TEE_RIGHT at the commit cell replaced the
            # left-merge TEE_LEFT, which used to paint the half-cell
            # between the commit dot and the connector.  Bridge that
            # span so the merge line still reaches the commit.
            if (
                left_merge_color is not None
                and lane > 0
                and cells[lane * 2 - 1].cell_type == CellType.EMPTY
            ):
                cells[lane * 2 - 1] = CellInfo.horizontal(left_merge_color)

            # Split the protected right-side BRANCH_LEFT bends
            # relay-style (same convention as the fork corridor's
            # TEE_UP): the 90-degree bend (left arm + down pipe) keeps
            # the second parent's colour, while the corridor leaving
            # the bend rightward carries the first fork child's colour
            # (kilocode ``1a3c7191``).
            if right_bend_cols and fork_merging_lanes:
                corridor_color = min(fork_merging_lanes)[1]
                for bend_col in right_bend_cols:
                    bend = cells[bend_col]
                    if bend.cell_type == CellType.BRANCH_LEFT:
                        cells[bend_col] = CellInfo(
                            CellType.BRANCH_LEFT,
                            color_index=corridor_color,
                            pipe_color_index=bend.color_index,
                        )

            # --- half-cell cleanup past fork-connector bends ---------
            # Even/odd column geometry makes every horizontal cell
            # paint half a cell into the next column's span.  For most
            # bends the bend cell itself repaints that overshoot
            # (TEE_UP draws its own horizontal).  Two bend kinds do
            # not, leaving a foreign-coloured half-cell past the bend:
            #
            # * ``CROSS`` with ``direction == -1``: the stub covers the
            #   span arriving from the commit in the merge colour, but
            #   the left neighbour cell's right half sticks out past
            #   the bend in the forking branch's colour.  That half
            #   belongs to the NEXT fork segment (e.g. the stash lane)
            #   — recolour it (sql-skill ``8ee78fc``, update2 B1).
            #
            # * ``MERGE_LEFT`` (upward bend, end of the segment): a
            #   foreign horizontal surviving from the parent connector
            #   paints half a cell into the void past the bend —
            #   drop the horizontal part (keep any vertical pipe)
            #   (sql-skill ``460f62c``, update2 B2).
            for mi, (ml, ml_color) in enumerate(fork_merging_lanes):
                bend_idx = ml * 2
                prev_idx = bend_idx - 1
                if bend_idx >= len(cells) or prev_idx < 0:
                    continue
                bend = cells[bend_idx]
                prev = cells[prev_idx]
                if bend.cell_type == CellType.CROSS and bend.direction == -1:
                    next_color = (
                        fork_merging_lanes[mi + 1][1]
                        if mi + 1 < len(fork_merging_lanes)
                        else bend.color_index
                    )
                    if (
                        prev.cell_type == CellType.HORIZONTAL
                        and prev.color_index != next_color
                    ):
                        cells[prev_idx] = CellInfo.horizontal(next_color)
                    elif (
                        prev.cell_type == CellType.HORIZONTAL_PIPE
                        and prev.color_index != next_color
                    ):
                        cells[prev_idx] = CellInfo.horizontal_pipe(
                            next_color, prev.pipe_color_index
                        )
                    # The fork connector stopped one cell early before
                    # its next bend assuming an intermediate pipe/tee
                    # covers the gap; a CROSS bend paints nothing
                    # rightward, so fill the hole up to the next bend.
                    # The last filled cell (immediately left of the
                    # bend) is right-trimmed (``direction=-1``) — a
                    # full-width odd cell would paint a half-cell past
                    # the bend into the void (kilocode ``9c0e4f76``
                    # col 11, ``5c7978c2`` col 11).
                    if mi + 1 < len(fork_merging_lanes):
                        next_bend_idx = fork_merging_lanes[mi + 1][0] * 2
                        for gap_idx in range(bend_idx + 1, next_bend_idx):
                            if gap_idx >= len(cells):
                                break
                            gap_cell = cells[gap_idx]
                            trim = -1 if gap_idx == next_bend_idx - 1 else 0
                            if gap_cell.cell_type == CellType.EMPTY:
                                cells[gap_idx] = CellInfo.horizontal(
                                    next_color, direction=trim
                                )
                            elif gap_cell.cell_type == CellType.PIPE:
                                cells[gap_idx] = CellInfo.horizontal_pipe(
                                    next_color, gap_cell.color_index, direction=trim
                                )
                elif bend.cell_type == CellType.MERGE_LEFT:
                    if (
                        prev.cell_type == CellType.HORIZONTAL
                        and prev.color_index != ml_color
                    ):
                        cells[prev_idx] = CellInfo.empty()
                    elif (
                        prev.cell_type == CellType.HORIZONTAL_PIPE
                        and prev.color_index != ml_color
                    ):
                        cells[prev_idx] = CellInfo.pipe(prev.pipe_color_index)

        branch_names = oid_to_branches.get(commit.sha, [])
        is_head = head_oid is not None and head_oid == commit.sha

        nodes.append(
            GraphNode(
                commit=commit,
                lane=lane,
                color_index=final_color_index,
                branch_names=branch_names,
                is_head=is_head,
                is_uncommitted=commit.kind == "wip",
                cells=cells,
            )
        )
        # R3.1 (P1): keep the O(1) lookup dict in sync with the
        # ``nodes`` list.  Appended at the same index so a future
        # ``nodes_by_sha[commit.sha]`` returns the position of the
        # node we just inserted.
        nodes_by_sha[commit.sha] = len(nodes) - 1

        # --- handle lane merging ---
        if lane_merge is not None:
            parent_lane_m, _ = lane_merge
            if parent_lane_m < lane:
                main_l = parent_lane_m
                ending_l = lane
            else:
                main_l = lane
                ending_l = parent_lane_m

            ending_oid = lanes[ending_l] if ending_l < len(lanes) else None
            ending_already_shown = True
            if ending_oid is not None:
                # R3.1 (P1): ``nodes_by_sha`` replaces the previous
                # ``any(n.commit.sha == ending_oid for n in nodes)``
                # linear scan.
                ending_already_shown = nodes_by_sha.get(ending_oid) is not None

            continues_down = not ending_already_shown

            if ending_l < len(lanes):
                first_parent_on_ending = False
                if parent_lanes:
                    first_parent_on_ending = parent_lanes[0][1] == ending_l

                if not first_parent_on_ending and not continues_down:
                    if ending_l < len(lanes) and lanes[ending_l] is not None:
                        ending_oid_val = lanes[ending_l]
                        if main_l < len(lanes) and lanes[main_l] is None:
                            lanes[main_l] = ending_oid_val
                    lanes[ending_l] = None
                    color_assigner.release_lane(ending_l)
                    lane_color_index.pop(ending_l, None)
                    connector_lane_color.pop(ending_l, None)

    # --- Insert uncommitted changes node ---
    if uncommitted_count is not None and uncommitted_count >= 0:
        head_node_idx: int | None = None
        if head_oid is not None:
            for i, n in enumerate(nodes):
                if n.commit is not None and n.commit.sha == head_oid:
                    head_node_idx = i
                    break

        if head_node_idx is not None:
            head_lane = nodes[head_node_idx].lane

            head_lane_available = _is_wip_compatible(nodes, head_node_idx, head_lane)

            uncommitted_lane: int
            if head_lane_available:
                uncommitted_lane = head_lane
            else:
                best_lane = max_lane + 1
                best_distance = 999999
                for candidate in range(max_lane + 2):
                    available = True
                    c_idx = candidate * 2
                    # Check every row, including the arrival cell at HEAD.
                    # A short early row says nothing about lanes allocated by
                    # a later merge; breaking there overwrote a live pipe.
                    for i in range(head_node_idx + 1):
                        if c_idx < len(nodes[i].cells):
                            if nodes[i].cells[c_idx].cell_type != CellType.EMPTY:
                                available = False
                                break
                    if available:
                        dist = abs(candidate - head_lane)
                        if dist < best_distance:
                            best_distance = dist
                            best_lane = candidate
                uncommitted_lane = best_lane

            if uncommitted_lane > max_lane:
                max_lane = uncommitted_lane

            # Ensure all nodes have enough cells
            required_cells = (max_lane + 1) * 2
            for node in nodes:
                while len(node.cells) < required_cells:
                    node.cells.append(CellInfo.empty())

            # Add Pipe to all nodes before HEAD
            pipe_cell_idx = uncommitted_lane * 2
            for i in range(head_node_idx):
                cell = nodes[i].cells[pipe_cell_idx]
                if cell.cell_type == CellType.EMPTY:
                    nodes[i].cells[pipe_cell_idx] = CellInfo.pipe(UNCOMMITTED_COLOR_INDEX)
                elif cell.cell_type in (CellType.BRANCH_LEFT, CellType.BRANCH_RIGHT):
                    # A down-bend already leads to HEAD. Extend it upwards
                    # without deleting its horizontal arm or recolouring the
                    # original branch. A plain bend lacks that upper segment.
                    tee = (
                        CellType.TEE_LEFT if cell.cell_type == CellType.BRANCH_LEFT
                        else CellType.TEE_RIGHT
                    )
                    pipe_color = (
                        cell.pipe_color_index if cell.cell_type == CellType.BRANCH_LEFT
                        else cell.color_index
                    )
                    nodes[i].cells[pipe_cell_idx] = CellInfo(
                        tee, color_index=cell.color_index, pipe_color_index=pipe_color,
                    )

            # Connector from HEAD to uncommitted lane if different
            if uncommitted_lane != head_lane:
                head_cell_idx2 = head_lane * 2
                uncommitted_cell_idx = uncommitted_lane * 2
                head_cells = nodes[head_node_idx].cells
                if head_cells[head_cell_idx2].cell_type == CellType.COMMIT:
                    head_cells[head_cell_idx2] = CellInfo(
                        CellType.TEE_RIGHT if uncommitted_lane > head_lane else CellType.TEE_LEFT,
                        color_index=UNCOMMITTED_COLOR_INDEX,
                        pipe_color_index=nodes[head_node_idx].color_index,
                    )

                first_col, last_col = sorted((head_cell_idx2, uncommitted_cell_idx))
                for col in range(first_col + 1, last_col):
                    cell = head_cells[col]
                    if cell.cell_type == CellType.EMPTY:
                        head_cells[col] = CellInfo.horizontal(UNCOMMITTED_COLOR_INDEX)
                    elif cell.cell_type == CellType.PIPE:
                        # The horizontal crosses, but does not replace, the
                        # neighbouring branch's vertical continuation.
                        head_cells[col] = CellInfo.horizontal_pipe(
                            UNCOMMITTED_COLOR_INDEX, cell.color_index,
                        )
                if uncommitted_lane > head_lane:
                    head_cells[uncommitted_cell_idx] = CellInfo.merge_left(
                        UNCOMMITTED_COLOR_INDEX,
                    )
                else:
                    head_cells[uncommitted_cell_idx] = CellInfo.merge_right(
                        UNCOMMITTED_COLOR_INDEX,
                    )

            uncommitted_cells: list[CellInfo] = [CellInfo.empty() for _ in range(required_cells)]
            uncommitted_cells[uncommitted_lane * 2] = CellInfo.commit(UNCOMMITTED_COLOR_INDEX)

            nodes.insert(
                0,
                GraphNode(
                    commit=None,
                    lane=uncommitted_lane,
                    color_index=UNCOMMITTED_COLOR_INDEX,
                    is_uncommitted=True,
                    uncommitted_count=uncommitted_count,
                    cells=uncommitted_cells,
                ),
            )

    return GraphLayout(nodes=nodes, max_lane=max_lane)


# ---------------------------------------------------------------------------
# Cell building helpers
# ---------------------------------------------------------------------------


def _is_wip_compatible(
    nodes: list[GraphNode],
    head_node_idx: int,
    head_lane: int,
) -> bool:
    """Return True if a WIP node could sit on *head_lane* above HEAD.

    HEAD's lane is "free" for the WIP when no row above
    HEAD places something at that lane that would interrupt the
    vertical pipe leading from WIP down to HEAD.  Concretely:

    * ``EMPTY`` — trivially fine.
    * ``PIPE`` / ``HORIZONTAL_PIPE`` / ``TEE_*`` / ``MERGE_*`` / ``COMMIT`` —
      these all share a vertical line at the cell centre, so the WIP's
      vertical pipe continues through them without a visual break.
      In particular, a HORIZONTAL_PIPE keeps its independent horizontal
      and vertical colours; crossing it must not push WIP into another lane.
    * Plain ``BRANCH_*`` — the down-bend is extended upwards with a TEE.
      A two-colour relay-split also has a right-hand corridor; replacing
      that compound bend with a TEE would lose the corridor, so it blocks WIP.
    * ``HORIZONTAL`` — no existing vertical continuation; keep the
      separate-lane fallback for this different geometry.
    """
    head_cell_idx = head_lane * 2
    blocking = {CellType.HORIZONTAL}
    for i in range(head_node_idx):
        if head_cell_idx >= len(nodes[i].cells):
            continue
        cell = nodes[i].cells[head_cell_idx]
        if cell.cell_type in blocking or (
            cell.cell_type == CellType.BRANCH_LEFT
            and cell.color_index != cell.pipe_color_index
        ):
            return False
    return True




def _build_row_cells(
    commit_lane: int,
    commit_color: int,
    parent_lanes: list[tuple[str, int, bool, int, bool]],
    active_lanes: list[str | None],
    oid_color_index: dict[str, int],
    lane_color_index: dict[int, int],
    max_lane: int,
    *,
    fork_lane_set: set[int] | None = None,
    fork_lane_colors: dict[int, int] | None = None,
) -> list[CellInfo]:
    """Build the cell list for one row.

    *fork_lane_set* — when provided, lanes in this set are treated as
    "fork lanes": lanes that host a CHILD of the current commit. When the
    second parent lands on one of those lanes (a fork-merge commit
    whose child and second parent share a lane), the cell at that lane
    is replaced with a :class:`CellType.CROSS` so the merge connector
    (horizontal from the commit) and the vertical pipe passing through
    (child above + second parent below) read as two distinct
    connections instead of one continuous line. GitKraken does the
    same — the second parent stays on the natural lane and a
    cross-junction cell marks the fork-merge point.

    *fork_lane_colors* — optional mapping of fork-lane → colour used
    for the CROSS cell's vertical-up pipe. Captured BEFORE the fork
    handling releases the lanes so the original child's branch
    colour survives. Falls back to ``parent_color`` if missing.
    """
    if fork_lane_set is None:
        fork_lane_set = set()
    if fork_lane_colors is None:
        fork_lane_colors = {}

    cells = [CellInfo.empty() for _ in range((max_lane + 1) * 2)]

    # Vertical lines for active lanes
    for lane_idx, lane_oid in enumerate(active_lanes):
        if lane_oid is not None and lane_idx != commit_lane:
            cell_idx = lane_idx * 2
            if cell_idx < len(cells):
                # ``0`` (GREEN) is a valid palette index, so the lookup
                # must use ``is None`` for the fallback — ``or`` would
                # treat 0 as "missing" and silently fall back to the
                # oid-derived colour (which is the *other* branch's
                # colour for a re-used lane).  See the
                # ``BUG_VISUAL_FEAT_PIPE_COLOR`` regression.
                color = lane_color_index.get(lane_idx)
                if color is None:
                    color = oid_color_index.get(lane_oid, lane_idx)
                cells[cell_idx] = CellInfo.pipe(color)

    # Commit node
    commit_cell_idx = commit_lane * 2
    if commit_cell_idx < len(cells):
        cells[commit_cell_idx] = CellInfo.commit(commit_color)

    # Connections to parents
    for parent_idx, (
        _parent_sha,
        parent_lane,
        was_existing,
        parent_color,
        already_shown,
    ) in enumerate(parent_lanes):
        if parent_lane == commit_lane:
            continue

        # Detect fork-merge point: this parent is the second parent
        # (or any non-first parent) AND lands on a fork lane (a lane
        # hosting one of the current commit's children). In that
        # situation a CROSS cell replaces the curve so the merge
        # connector reads as horizontal from the commit centre, and
        # the vertical pipes (up to child + down to second parent)
        # stay continuous through the cell.
        on_fork_lane = parent_idx >= 1 and parent_lane in fork_lane_set

        if on_fork_lane:
            end_idx = parent_lane * 2
            if end_idx < len(cells):
                # The horizontal is the merge connector (the second
                # parent's colour); the vertical-up is the child's
                # colour (the fork lane above); the vertical-down is
                # the second parent's colour (continuing down to the
                # second parent itself). Use the fork-lane snapshot
                # colour (captured before fork-lane release) for the
                # child, so the two pipe sections stay colour-coded
                # — gold for the branch-up, blue for the merge-down.
                child_color = fork_lane_colors.get(
                    parent_lane,
                    lane_color_index.get(parent_lane, parent_color),
                )
                # Direction of the merge connector at the fork-merge
                # CROSS cell: extend the horizontal toward the merge
                # commit so it bridges the ``lane_w / 2`` gap between
                # the commit-centred vertical pipe and the between-
                # lanes horizontal at col 1 / col 2*parent_lane-1.
                cross_dir = -1 if parent_lane > commit_lane else 1
                cells[end_idx] = CellInfo.cross(
                    parent_color,
                    child_color,
                    direction=cross_dir,
                )
            # The horizontal connector from the commit lane to this
            # lane is handled by the ``TEE_RIGHT``/``TEE_LEFT`` block
            # below. Continue so we still draw the connector.
            # (We intentionally do NOT add a BRANCH_LEFT/MERGE_LEFT
            # curve at this lane — CROSS replaces it.)
            if parent_lane > commit_lane:
                # Connection to the right.
                if commit_cell_idx < len(cells):
                    cells[commit_cell_idx] = CellInfo(
                        CellType.TEE_RIGHT,
                        color_index=parent_color,
                        pipe_color_index=commit_color,
                    )
                if parent_lane > commit_lane + 1:
                    for col in range(commit_lane * 2 + 1, parent_lane * 2 - 1):
                        if col < len(cells):
                            existing = cells[col]
                            if existing.cell_type == CellType.PIPE:
                                cells[col] = CellInfo.horizontal_pipe(
                                    parent_color,
                                    existing.color_index,
                                )
                            elif existing.cell_type == CellType.EMPTY:
                                cells[col] = CellInfo.horizontal(parent_color)
            else:
                # Connection to the left.
                if commit_cell_idx < len(cells):
                    cells[commit_cell_idx] = CellInfo(
                        CellType.TEE_LEFT,
                        color_index=parent_color,
                        pipe_color_index=commit_color,
                    )
                if parent_lane < commit_lane - 1:
                    for col in range(parent_lane * 2 + 1, commit_lane * 2 - 1):
                        if col < len(cells):
                            existing = cells[col]
                            if existing.cell_type == CellType.PIPE:
                                cells[col] = CellInfo.horizontal_pipe(
                                    parent_color,
                                    existing.color_index,
                                )
                            elif existing.cell_type == CellType.EMPTY:
                                cells[col] = CellInfo.horizontal(parent_color)
            continue

        if parent_lane > commit_lane:
            # Connection to the right.
            # Replace the COMMIT cell with TEE_RIGHT so the horizontal
            # HORIZONTAL cell sits at the mid of the commit lane and
            # leaves a visible gap (≈ ``node_radius`` pixels) between
            # the commit ellipse and the connector — a common symptom
            # on PR-merge commits where the second parent lives
            # multiple lanes away from the main line.
            if commit_cell_idx < len(cells):
                cells[commit_cell_idx] = CellInfo(
                    CellType.TEE_RIGHT,
                    color_index=parent_color,
                    pipe_color_index=commit_color,
                )
            if parent_lane > commit_lane + 1:
                for col in range(commit_lane * 2 + 1, parent_lane * 2 - 1):
                    if col < len(cells):
                        existing = cells[col]
                        if existing.cell_type == CellType.PIPE:
                            cells[col] = CellInfo.horizontal_pipe(
                                parent_color,
                                existing.color_index,
                            )
                        elif existing.cell_type == CellType.EMPTY:
                            cells[col] = CellInfo.horizontal(parent_color)

            end_idx = parent_lane * 2
            if end_idx < len(cells):
                if was_existing and already_shown:
                    cells[end_idx] = CellInfo.merge_left(parent_color)
                elif was_existing:
                    cells[end_idx] = CellInfo(
                        CellType.TEE_LEFT,
                        color_index=parent_color,
                        pipe_color_index=parent_color,
                    )
                else:
                    cells[end_idx] = CellInfo.branch_left(parent_color)
        else:
            # Connection to the left.
            # Replace the COMMIT cell with TEE_LEFT so the horizontal
            # line reaches the commit centre. Symmetric to the
            # rightward branch above.
            if commit_cell_idx < len(cells):
                cells[commit_cell_idx] = CellInfo(
                    CellType.TEE_LEFT,
                    color_index=parent_color,
                    pipe_color_index=commit_color,
                )
            if parent_lane < commit_lane - 1:
                for col in range(parent_lane * 2 + 1, commit_lane * 2 - 1):
                    if col < len(cells):
                        existing = cells[col]
                        if existing.cell_type == CellType.PIPE:
                            cells[col] = CellInfo.horizontal_pipe(
                                parent_color,
                                existing.color_index,
                            )
                        elif existing.cell_type == CellType.EMPTY:
                            cells[col] = CellInfo.horizontal(parent_color)

            start_idx = parent_lane * 2
            if start_idx < len(cells):
                if was_existing and already_shown:
                    cells[start_idx] = CellInfo.merge_right(parent_color)
                elif was_existing:
                    cells[start_idx] = CellInfo(
                        CellType.TEE_RIGHT,
                        color_index=parent_color,
                        pipe_color_index=parent_color,
                    )
                else:
                    cells[start_idx] = CellInfo.branch_right(parent_color)

    return cells


def _build_fork_connector_cells(
    main_lane: int,
    main_color: int,
    merging_lanes: list[tuple[int, int]],
    active_lanes: list[str | None],
    oid_color_index: dict[str, int],
    lane_color_index: dict[int, int],
    max_lane: int,
) -> list[CellInfo]:
    """Build the corridor that joins a fork point's children into one track.

    Corridor colouring (the "priority relay", matching GitKraken):

    * the trunk (from the main lane to the first bend) carries the
      FIRST merging child's colour;
    * each segment between two bends carries the colour of the child
      whose bend terminates the segment;
    * each ``TEE_UP`` bend cell carries the NEXT child's colour in its
      horizontal (``color_index``) — the continuation leaving the bend
      to the right starts in the next branch's colour right at the
      junction — while the vertical-up pipe keeps the OWN child's
      colour (``pipe_color_index``), so the 90-degree bend (left arm +
      up arm) reads as the own branch's colour;
    * the rightmost ``MERGE_LEFT`` bend carries its child's colour.
    """
    cells = [CellInfo.empty() for _ in range((max_lane + 1) * 2)]

    merging_lane_nums = sorted(ml for ml, _ in merging_lanes)
    first_merge_color = merging_lanes[0][1] if merging_lanes else main_color

    # Main lane: PIPE (no merges) or TEE_RIGHT with the first child's
    # corridor colour.
    main_cell_idx = main_lane * 2
    if main_cell_idx < len(cells):
        if merging_lanes:
            cells[main_cell_idx] = CellInfo(
                CellType.TEE_RIGHT, color_index=first_merge_color, pipe_color_index=main_color
            )
        else:
            cells[main_cell_idx] = CellInfo.pipe(main_color)

    # Vertical lines for active lanes (except main and merging)
    for lane_idx, lane_oid in enumerate(active_lanes):
        if lane_oid is not None and lane_idx != main_lane and lane_idx not in merging_lane_nums:
            cell_idx = lane_idx * 2
            if cell_idx < len(cells):
                # ``0`` (GREEN) is a valid palette index; use ``is None``
                # for the fallback.  See ``BUG_VISUAL_FEAT_PIPE_COLOR``.
                color = lane_color_index.get(lane_idx)
                if color is None:
                    color = oid_color_index.get(lane_oid, lane_idx)
                cells[cell_idx] = CellInfo.pipe(color)

    prev_lane = main_lane
    for idx, (merge_lane, merge_color) in enumerate(merging_lanes):
        is_rightmost = idx == len(merging_lanes) - 1
        is_adjacent = merge_lane == prev_lane + 1

        # Skip intermediate horizontals for the rightmost merge only
        # when it is adjacent (the previous cell's horizontal already
        # covers the gap).  For non-adjacent rightmost merges stop one
        # cell early --- the HORIZONTAL_PIPE on the intermediate lane
        # already reaches the merge point.
        if not is_rightmost or not is_adjacent:
            end_col = merge_lane * 2
            if is_rightmost and not is_adjacent:
                end_col -= 1
            for col in range(prev_lane * 2 + 1, end_col):
                if col < len(cells):
                    existing = cells[col]
                    if existing.cell_type == CellType.PIPE:
                        cells[col] = CellInfo.horizontal_pipe(
                            merge_color, existing.color_index,
                        )
                    elif existing.cell_type in (CellType.EMPTY, CellType.HORIZONTAL):
                        cells[col] = CellInfo.horizontal(merge_color)

        end_idx = merge_lane * 2
        if end_idx < len(cells):
            if not is_rightmost:
                # Horizontal = NEXT child's colour (the continuation
                # leaving the bend rightward); vertical pipe = OWN
                # child's colour (the bend itself).
                next_merge_color = merging_lanes[idx + 1][1]
                cells[end_idx] = CellInfo(
                    CellType.TEE_UP,
                    color_index=next_merge_color,
                    pipe_color_index=merge_color,
                )
            else:
                cells[end_idx] = CellInfo.merge_left(merge_color)

        prev_lane = merge_lane

    return cells


def _find_empty_lane(lanes: list[str | None]) -> int | None:
    """Return the index of the first empty lane, or None."""
    for i, lo in enumerate(lanes):
        if lo is None:
            return i
    return None


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------


def graph_to_dicts(layout: GraphLayout) -> list[dict]:
    """Serialise a :class:`GraphLayout` to plain dicts for view-layer transport."""
    return [n.to_dict() for n in layout.nodes]


# ---------------------------------------------------------------------------
# Old-graph compatibility: BranchRef + refs/branch_refs helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BranchRef:
    """A branch that points at a commit, with display metadata."""

    name: str
    is_head: bool
    is_remote: bool

    def to_dict(self) -> dict:
        return {"name": self.name, "is_head": self.is_head, "is_remote": self.is_remote}


def _build_refs_map(
    tags: list,
    head_target_sha: str | None,
) -> dict[str, list[str]]:
    """Map SHA -> list of ref chip labels (HEAD, tag names)."""
    result: dict[str, list[str]] = {}
    if head_target_sha:
        result.setdefault(head_target_sha, []).append("HEAD")
    for tag in tags:
        if tag.target_sha:
            result.setdefault(tag.target_sha, []).append(tag.name)
    return result


def _build_branch_refs_map(branches: list[BranchInfo]) -> dict[str, list[BranchRef]]:
    """Map SHA -> list of BranchRef for the left-hand branch column."""
    result: dict[str, list[BranchRef]] = {}
    for branch in branches:
        if not branch.target_sha:
            continue
        if not _is_valid_sha(branch.target_sha):
            continue
        result.setdefault(branch.target_sha, []).append(
            BranchRef(name=branch.name, is_head=branch.is_head, is_remote=branch.is_remote),
        )
    return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _subject(message: str) -> str:
    """Return the first non-empty line of *message*, stripped."""
    for line in message.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _is_valid_sha(s: str) -> bool:
    """Return ``True`` for a full SHA-1 or SHA-256 hexadecimal object ID."""
    return len(s) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in s)


__all__ = [
    "BRANCH_PALETTE",
    "BranchRef",
    "CellInfo",
    "CellType",
    "ColorAssigner",
    "GraphLayout",
    "GraphNode",
    "HEAD_SPECIAL_COLOR_INDEX",
    "MAIN_COLOR_INDEX",
    "UNCOMMITTED_COLOR_INDEX",
    "build_graph",
    "graph_to_dicts",
    "_pick_branch_color",
]
