"""Tests for :mod:`git_py_cli.core.graph_v2` — cell-based graph layout.

Covers core layout invariants, fork/merge geometry, CROSS and relay-split
cells, branch colour continuity, WIP/stash regressions, serialisation, layer
isolation, and a synthetic 5 000-commit performance benchmark (< 1.0 s).
"""
from __future__ import annotations

import ast
import inspect
import subprocess
import sys
import time
from dataclasses import replace

import pytest

from git_py_cli.core import graph_v2
from git_py_cli.core.graph_v2 import (
    BRANCH_PALETTE,
    UNCOMMITTED_COLOR_INDEX,
    CellInfo,
    CellType,
    ColorAssigner,
    _build_branch_refs_map,
    _build_fork_connector_cells,
    _build_refs_map,
    _build_row_cells,
    _pick_branch_color,
    _sha_color_seed,
    build_graph,
    graph_to_dicts,
)
from git_py_cli.core.models import BranchInfo, CommitInfo, TagInfo


def _c(
    sha: str,
    parents: list[str] | None = None,
    message: str = "subject",
    ts: int = 0,
    kind: str = "commit",
) -> CommitInfo:
    return CommitInfo(
        sha=sha,
        short_sha=sha[:7],
        message=message,
        author_name="tester",
        author_email="t@example.com",
        author_time=ts,
        committer_name="tester",
        committer_email="t@example.com",
        committer_time=ts,
        parents=parents or [],
        kind=kind,
    )


def _b(name: str, sha: str, is_head: bool = False, is_remote: bool = False) -> BranchInfo:
    return BranchInfo(name=name, target_sha=sha, is_head=is_head, is_remote=is_remote)


def _commit_short(sha: str, *parents: str, kind: str = "commit") -> CommitInfo:
    return CommitInfo(
        sha=sha,
        short_sha=sha[:7],
        message=sha,
        author_name="tester",
        author_email="test@example.com",
        author_time=0,
        committer_name="tester",
        committer_email="test@example.com",
        committer_time=0,
        parents=list(parents),
        kind=kind,
    )


# ---- layer isolation guard -----------------------------------------------


def test_core_graph_v2_has_no_ui_framework_imports() -> None:
    """``core/graph_v2.py`` must never import PySide6, textual, or rich."""
    source = inspect.getsource(graph_v2)
    tree = ast.parse(source)
    forbidden = {"PySide6", "PyQt5", "PyQt6", "textual", "rich"}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in forbidden:
                    found.add(root)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in forbidden:
                found.add(root)
    assert not found, f"Forbidden UI imports in core/graph_v2.py: {found}"


# ---- empty / single / linear ---------------------------------------------


def test_empty_history_no_uncommitted() -> None:
    layout = build_graph([], [])
    assert layout.nodes == []
    assert layout.max_lane == 0


def test_empty_history_with_uncommitted() -> None:
    layout = build_graph([], [], uncommitted_count=3)
    assert len(layout.nodes) == 1
    n = layout.nodes[0]
    assert n.is_uncommitted
    assert n.uncommitted_count == 3
    assert n.color_index == UNCOMMITTED_COLOR_INDEX
    assert n.cells[0].cell_type == CellType.COMMIT


def test_single_commit() -> None:
    commits = [_c("a" * 40, ts=1)]
    layout = build_graph(commits, [])
    assert len(layout.nodes) == 1
    n = layout.nodes[0]
    assert n.commit is not None
    assert n.commit.sha == "a" * 40
    assert n.lane == 0
    assert n.color_index == 1  # main branch -> blue via override
    assert n.cells[0].cell_type == CellType.COMMIT
    assert n.cells[0].color_index == 1


def test_single_commit_with_branch() -> None:
    commits = [_c("a" * 40, ts=1)]
    branches = [_b("main", "a" * 40, is_head=True)]
    layout = build_graph(commits, branches)
    assert len(layout.nodes) == 1
    assert layout.nodes[0].branch_names == ["main"]
    assert layout.nodes[0].is_head


def test_linear_three_commits() -> None:
    c3, c2, c1 = "c" * 40, "b" * 40, "a" * 40
    commits = [_c(c3, parents=[c2], ts=3), _c(c2, parents=[c1], ts=2), _c(c1, ts=1)]
    layout = build_graph(commits, [])
    assert len(layout.nodes) == 3
    assert [n.commit.sha for n in layout.nodes] == [c3, c2, c1]
    assert all(n.lane == 0 for n in layout.nodes)
    assert all(n.color_index == 1 for n in layout.nodes)
    assert all(n.cells[0].cell_type == CellType.COMMIT for n in layout.nodes)


# ---- branching & fork points ---------------------------------------------


def test_simple_branch() -> None:
    c1, c2, c3 = "a" * 40, "b" * 40, "c" * 40
    commits = [_c(c3, parents=[c1], ts=3), _c(c2, parents=[c1], ts=2), _c(c1, ts=1)]
    layout = build_graph(commits, [])
    assert len(layout.nodes) == 3

    n0, n1, n_root = layout.nodes
    assert n0.commit.sha == c3 and n0.lane == 0
    assert n1.commit.sha == c2 and n1.lane == 1
    assert n1.cells[0].cell_type == CellType.PIPE
    assert n1.cells[2].cell_type == CellType.COMMIT

    assert n_root.commit.sha == c1 and n_root.lane == 0
    assert n_root.cells[0].cell_type == CellType.TEE_RIGHT
    assert n_root.cells[0].pipe_color_index == n_root.color_index
    assert any(c.cell_type == CellType.MERGE_LEFT for c in n_root.cells)


def test_branch_with_refs() -> None:
    c1, c2, c3 = "a" * 40, "b" * 40, "c" * 40
    commits = [_c(c3, parents=[c1], ts=3), _c(c2, parents=[c1], ts=2), _c(c1, ts=1)]
    branches = [_b("main", c2, is_head=True), _b("feature", c3)]
    layout = build_graph(commits, branches)
    assert layout.nodes[0].branch_names == ["feature"]
    assert layout.nodes[1].branch_names == ["main"]
    assert layout.nodes[1].is_head
    assert layout.nodes[2].branch_names == []


def test_fork_point_with_three_children() -> None:
    c1, c2, c3, c4 = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    commits = [
        _c(c4, parents=[c1], ts=4),
        _c(c3, parents=[c1], ts=3),
        _c(c2, parents=[c1], ts=2),
        _c(c1, ts=1),
    ]
    layout = build_graph(commits, [])
    root_node = layout.nodes[-1]
    assert root_node.commit.sha == c1
    assert any(c.cell_type == CellType.TEE_RIGHT for c in root_node.cells)
    assert any(c.cell_type == CellType.TEE_UP for c in root_node.cells)
    assert any(c.cell_type == CellType.MERGE_LEFT for c in root_node.cells)


# ---- merge & CROSS & direction -------------------------------------------


def test_merge_commit() -> None:
    c1, c2, c3 = "a" * 40, "b" * 40, "c" * 40
    commits = [_c(c3, parents=[c2, c1], ts=3), _c(c2, parents=[c1], ts=2), _c(c1, ts=1)]
    layout = build_graph(commits, [])
    n0 = layout.nodes[0]
    assert n0.commit.sha == c3 and n0.lane == 0
    assert n0.cells[0].cell_type == CellType.TEE_RIGHT
    assert n0.cells[0].pipe_color_index == n0.color_index
    assert any(
        c.cell_type in (CellType.MERGE_LEFT, CellType.TEE_LEFT, CellType.BRANCH_LEFT)
        for c in n0.cells[2:]
    )


def test_merge_non_adjacent_parent_uses_tee_right_and_tee_left() -> None:
    cells_right = _build_row_cells(
        commit_lane=0,
        commit_color=1,
        parent_lanes=[("p1", 0, False, 1, False), ("p2", 2, False, 3, False)],
        active_lanes=[None, None, "p2"],
        oid_color_index={"p2": 3},
        lane_color_index={0: 1, 2: 3},
        max_lane=2,
    )
    assert cells_right[0].cell_type == CellType.TEE_RIGHT
    assert cells_right[0].color_index == 3
    assert cells_right[0].pipe_color_index == 1
    assert cells_right[1].cell_type == CellType.HORIZONTAL
    assert cells_right[4].cell_type == CellType.BRANCH_LEFT

    cells_left = _build_row_cells(
        commit_lane=2,
        commit_color=1,
        parent_lanes=[("p1", 2, False, 1, False), ("p2", 0, False, 3, False)],
        active_lanes=["p2", None, None],
        oid_color_index={"p2": 3},
        lane_color_index={0: 3, 2: 1},
        max_lane=2,
    )
    assert cells_left[4].cell_type == CellType.TEE_LEFT
    assert cells_left[4].color_index == 3
    assert cells_left[4].pipe_color_index == 1
    assert cells_left[0].cell_type == CellType.BRANCH_RIGHT


def test_merge_and_fork_on_same_lane_uses_cross_cell() -> None:
    c_root, c_main, c_tip, c_merge, c_branch, c_after = (
        "0" * 40,
        "1" * 40,
        "2" * 40,
        "3" * 40,
        "4" * 40,
        "5" * 40,
    )
    commits = [
        _c(c_after, [c_merge], ts=6),
        _c(c_branch, [c_merge], ts=5),
        _c(c_merge, [c_main, c_tip], ts=4),
        _c(c_tip, [c_root], ts=3),
        _c(c_main, [c_root], ts=2),
        _c(c_root, ts=1),
    ]
    branches = [_b("main", c_main, is_head=True), _b("feature-x", c_branch)]
    layout = build_graph(commits, branches)

    merge_node = next(n for n in layout.nodes if n.commit and n.commit.sha == c_merge)
    branch_node = next(n for n in layout.nodes if n.commit and n.commit.sha == c_branch)
    tip_node = next(n for n in layout.nodes if n.commit and n.commit.sha == c_tip)

    assert branch_node.lane == tip_node.lane
    cross = merge_node.cells[branch_node.lane * 2]
    assert cross.cell_type == CellType.CROSS
    assert cross.color_index == tip_node.color_index
    assert cross.pipe_color_index == branch_node.color_index


def test_cross_cell_carries_horizontal_direction() -> None:
    c_main, c_tip, c_merge = "1" * 40, "2" * 40, "3" * 40
    c_ch0, c_ch1, c_ch2 = "4" * 40, "5" * 40, "6" * 40
    commits = [
        _c(c_ch0, [c_merge], ts=7),
        _c(c_ch1, [c_merge], ts=6),
        _c(c_ch2, [c_merge], ts=5),
        _c(c_merge, [c_main, c_tip], ts=4),
        _c(c_tip, [], ts=3),
        _c(c_main, [], ts=2),
    ]
    layout = build_graph(commits, [])
    merge_node = next(n for n in layout.nodes if n.commit and n.commit.sha == c_merge)
    cross_cells = [
        (ci, c) for ci, c in enumerate(merge_node.cells) if c.cell_type == CellType.CROSS
    ]
    assert cross_cells
    for ci, c in cross_cells:
        lane = ci // 2
        if lane < merge_node.lane:
            assert c.direction == 1
        elif lane > merge_node.lane:
            assert c.direction == -1
        assert c.to_dict().get("d") == c.direction


def test_cross_cell_direction_default_is_zero() -> None:
    cell = CellInfo.cross(h_color=2, p_color=3)
    assert cell.direction == 0
    assert "d" not in cell.to_dict()


def test_fork_keeps_horizontal_connector_when_cross_cell_present() -> None:
    c_main, c_tip, c_merge = "1" * 40, "2" * 40, "3" * 40
    c_ch0, c_ch1, c_ch2 = "4" * 40, "5" * 40, "6" * 40
    commits = [
        _c(c_ch0, [c_merge], ts=7),
        _c(c_ch2, [c_merge], ts=6),
        _c(c_ch1, [c_merge], ts=5),
        _c(c_merge, [c_main, c_tip], ts=4),
        _c(c_tip, [], ts=3),
        _c(c_main, [], ts=2),
    ]
    layout = build_graph(commits, [])
    merge_node = next(n for n in layout.nodes if n.commit and n.commit.sha == c_merge)
    assert any(c.cell_type == CellType.CROSS for c in merge_node.cells)
    assert any(
        c.cell_type in (CellType.HORIZONTAL, CellType.HORIZONTAL_PIPE) for c in merge_node.cells
    )
    assert any(
        c.cell_type in (CellType.TEE_UP, CellType.MERGE_LEFT, CellType.BRANCH_LEFT)
        for c in merge_node.cells
    )


def test_fork_connector_multiple_merges_priority_relay() -> None:
    cells = _build_fork_connector_cells(
        main_lane=0,
        main_color=1,
        merging_lanes=[(2, 2), (4, 3)],
        active_lanes=["root", None, "m1", None, "m2"],
        oid_color_index={"root": 1, "m1": 2, "m2": 3},
        lane_color_index={0: 1, 1: 1, 2: 2, 3: 1, 4: 3},
        max_lane=4,
    )
    assert cells[0].cell_type == CellType.TEE_RIGHT
    assert cells[0].color_index == 2
    assert cells[0].pipe_color_index == 1
    assert cells[4].cell_type == CellType.TEE_UP
    assert cells[4].color_index == 3
    assert cells[4].pipe_color_index == 2
    assert cells[6].cell_type == CellType.HORIZONTAL
    assert cells[6].color_index == 3
    assert cells[8].cell_type == CellType.MERGE_LEFT
    assert cells[8].color_index == 3


def test_merge_connector_owns_trunk_left_of_fork_corridor() -> None:
    m = "m0" + "0" * 38
    p2 = "p2" + "0" * 38
    cf = "cf" + "0" * 38
    commits = [
        _c("cm" + "0" * 38, parents=[m], ts=11),
        _c("t1" + "0" * 38, parents=["b0" + "0" * 38], ts=10),
        _c("t2" + "0" * 38, parents=["b0" + "0" * 38], ts=9),
        _c("t3" + "0" * 38, parents=["b0" + "0" * 38], ts=8),
        _c("t4" + "0" * 38, parents=["b0" + "0" * 38], ts=7),
        _c("t5" + "0" * 38, parents=["b0" + "0" * 38], ts=6),
        _c(cf, parents=[m], ts=5),
        _c("b0" + "0" * 38, parents=["r0" + "0" * 38], ts=4),
        _c(m, parents=["p1" + "0" * 38, p2], ts=3),
        _c("p1" + "0" * 38, parents=["r0" + "0" * 38], ts=2),
        _c(p2, parents=["r0" + "0" * 38], ts=1),
        _c("r0" + "0" * 38, ts=0),
    ]
    layout = build_graph(commits, [_b("main", "cm" + "0" * 38, is_head=True)])
    nodes = {n.commit.sha[:2]: n for n in layout.nodes}
    m_node, p2_node, cf_node = nodes["m0"], nodes["p2"], nodes["cf"]
    bend_col = p2_node.lane * 2
    bend = m_node.cells[bend_col]
    assert bend.cell_type == CellType.BRANCH_LEFT
    assert bend.pipe_color_index == p2_node.color_index
    assert bend.color_index == cf_node.color_index
    d = bend.to_dict()
    assert d["c"] == cf_node.color_index
    assert d["p"] == p2_node.color_index
    assert "p" not in CellInfo.branch_left(5).to_dict()


def test_fork_commit_with_left_merge_keeps_connector() -> None:
    a, b, c, d = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    p, t, n1, m, s = "e" * 40, "f" * 40, "0" * 40, "1" * 40, "2" * 40
    commits = [
        _c(d, parents=[c], ts=10),
        _c(p, parents=[b], ts=9),
        _c(t, parents=[m], ts=8),
        _c(n1, parents=[m], ts=7),
        _c(m, parents=[s, c], ts=6),
        _c(s, parents=[a], ts=5),
        _c(c, parents=[b], ts=4),
        _c(b, parents=[a], ts=3),
        _c(a, ts=2),
    ]
    branches = [_b("main", d, is_head=True), _b("parallel", p), _b("topic", t), _b("side", n1)]
    layout = build_graph(commits, branches)
    nodes = {n.commit.sha: n for n in layout.nodes}
    m_node = nodes[m]
    main_color = nodes[d].color_index
    p_color = nodes[p].color_index
    assert m_node.lane == 2
    cells = m_node.cells
    assert cells[0].cell_type == CellType.TEE_RIGHT and cells[0].color_index == main_color
    assert cells[1].cell_type == CellType.HORIZONTAL and cells[1].color_index == main_color
    assert cells[2].cell_type == CellType.HORIZONTAL_PIPE
    assert cells[2].color_index == main_color
    assert cells[2].pipe_color_index == p_color
    assert cells[3].cell_type == CellType.HORIZONTAL and cells[3].color_index == main_color
    assert cells[4].cell_type == CellType.TEE_RIGHT


def test_no_gap_between_cross_and_next_fork_bend() -> None:
    commits = [
        _c("cm", parents=["d"]),
        _c("o1", parents=["o0"]),
        _c("cs", parents=["d"]),
        _c("cf", parents=["d"]),
        _c("d", parents=["p1", "p2"]),
        _c("p1", parents=["o0"]),
        _c("p2", parents=["o0"]),
        _c("o0", parents=[]),
    ]
    layout = build_graph(commits, [_b("main", "cm", is_head=True), _b("side", "cs")])
    d_node = next(n for n in layout.nodes if n.commit and n.commit.sha == "d")
    cross_col = next(i for i, c in enumerate(d_node.cells) if c.cell_type == CellType.CROSS)
    merge_left_col = next(
        i for i, c in enumerate(d_node.cells) if c.cell_type == CellType.MERGE_LEFT
    )
    assert merge_left_col > cross_col
    last = d_node.cells[merge_left_col - 1]
    assert last.cell_type in (CellType.HORIZONTAL, CellType.HORIZONTAL_PIPE)
    assert last.direction == -1
    assert last.to_dict().get("d") == -1


# ---- uncommitted changes & stash routing ---------------------------------


def test_uncommitted_node_inserted() -> None:
    c1 = "a" * 40
    layout = build_graph([_c(c1, ts=1)], [_b("main", c1, is_head=True)], 3, c1)
    assert len(layout.nodes) == 2
    assert layout.nodes[0].is_uncommitted
    assert layout.nodes[0].uncommitted_count == 3
    assert layout.nodes[0].color_index == UNCOMMITTED_COLOR_INDEX


def test_uncommitted_no_head_commit_skip() -> None:
    layout = build_graph([_c("a" * 40, ts=1)], [], uncommitted_count=3, head_commit_sha="b" * 40)
    assert len(layout.nodes) == 1
    assert not layout.nodes[0].is_uncommitted


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("uncommitted_count", [None, 2])
@pytest.mark.parametrize("stash_count", [1, 2])
def test_stash_connections_span_intervening_branch_commits(
    detached: bool,
    uncommitted_count: int | None,
    stash_count: int,
) -> None:
    head = "a" * 40
    stashes = [
        _c(str(i) * 40, parents=[head], kind="stash", ts=10 - i) for i in range(stash_count)
    ]
    commits = [
        *stashes,
        _c("d" * 40, parents=["c" * 40], ts=5),
        _c("c" * 40, parents=["b" * 40], ts=4),
        _c("b" * 40, parents=[head], ts=3),
        _c(head, parents=["e" * 40], ts=2),
        _c("e" * 40, ts=1),
    ]
    branches = [_b("dev", "d" * 40)]
    if not detached:
        branches.append(_b("main", head, is_head=True))
    layout = build_graph(commits, branches, uncommitted_count, head)
    head_idx = next(i for i, n in enumerate(layout.nodes) if n.is_head)
    head_node = layout.nodes[head_idx]
    stash_nodes = [n for n in layout.nodes if n.commit and n.commit.kind == "stash"]
    if uncommitted_count is None:
        assert stash_nodes[0].lane == head_node.lane
        assert not any(n.is_uncommitted for n in layout.nodes)
    else:
        assert layout.nodes[0].is_uncommitted
        assert layout.nodes[0].lane == head_node.lane
        assert all(n.lane != head_node.lane for n in stash_nodes)

    for stash in stash_nodes:
        stash_idx = layout.nodes.index(stash)
        col = stash.lane * 2
        assert stash.cells[col].cell_type == CellType.COMMIT
        for row in layout.nodes[stash_idx + 1 : head_idx]:
            assert row.cells[col].cell_type == CellType.PIPE
            assert row.cells[col].color_index == stash.color_index
        if stash.lane != head_node.lane:
            assert head_node.cells[col].cell_type in (CellType.MERGE_LEFT, CellType.TEE_UP)


def test_wip_sits_on_main_lane_above_stash() -> None:
    c1, c0, s1 = "a" * 40, "b" * 40, "s" * 40
    commits = [
        _c(s1, parents=[c1], ts=3, kind="stash"),
        _c(c1, parents=[c0], ts=2),
        _c(c0, ts=1),
    ]
    layout = build_graph(commits, [_b("main", c1, is_head=True)], 2, c1)
    wip, stash, head, _parent = layout.nodes
    assert wip.is_uncommitted and wip.lane == 0
    assert stash.commit.kind == "stash" and stash.lane == 1
    assert stash.cells[0].cell_type == CellType.PIPE
    assert head.lane == 0
    assert head.cells[0].cell_type == CellType.TEE_RIGHT
    assert head.cells[2].cell_type == CellType.MERGE_LEFT


def test_topmost_stash_has_no_orphan_pipe_at_head_lane() -> None:
    c1, c0, s1 = "a" * 40, "b" * 40, "s" * 40
    commits = [_c(s1, parents=[c1], ts=3, kind="stash"), _c(c1, parents=[c0], ts=2), _c(c0, ts=1)]
    layout = build_graph(commits, [_b("main", c1, is_head=True)], None, c1)
    stash, head, _parent = layout.nodes
    assert stash.lane == head.lane == 0
    assert stash.cells[0].cell_type == CellType.COMMIT


# ---- WIP regressions (from test_wip_graph_regression.py) -----------------


def _crossing_history(*, detached: bool = False, marker_kind: str | None = None):
    commits = [
        _commit_short("merge-head", "merge-side", "head"),
        _commit_short("merge-side", "trunk", "side"),
        _commit_short("head", "head-parent"),
        _commit_short("head-parent", "root"),
        _commit_short("side", "root"),
        _commit_short("trunk", "root"),
        _commit_short("root"),
    ]
    if marker_kind:
        commits.insert(2, _commit_short("marker", "side", kind=marker_kind))
    branches = [
        BranchInfo("dev", target_sha="merge-head"),
        BranchInfo("feature", target_sha="head", is_head=not detached),
        BranchInfo("main", target_sha="side"),
    ]
    return commits, branches


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("marker_kind", [None, "stash", "wip"])
def test_wip_continues_head_lane_through_merge_crossing(
    detached: bool, marker_kind: str | None
) -> None:
    commits, branches = _crossing_history(detached=detached, marker_kind=marker_kind)
    clean = build_graph(commits, branches, head_commit_sha="head")
    dirty = build_graph(commits, branches, uncommitted_count=12, head_commit_sha="head")
    before = {n.commit.sha: n for n in clean.nodes if n.commit}
    after = {n.commit.sha: n for n in dirty.nodes if n.commit}
    lane = before["head"].lane
    col = lane * 2
    assert before["merge-side"].cells[col].cell_type == CellType.HORIZONTAL_PIPE
    assert dirty.nodes[0].is_uncommitted
    assert dirty.nodes[0].lane == lane == after["head"].lane
    assert dirty.max_lane == clean.max_lane
    assert after["merge-head"].cells[col].cell_type == CellType.TEE_LEFT


def test_offset_fallback_checks_later_rows_and_keeps_crossed_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commits, branches = _crossing_history()
    clean = build_graph(commits, branches)
    monkeypatch.setattr(graph_v2, "_is_wip_compatible", lambda *args: False)
    dirty = build_graph(commits, branches, uncommitted_count=1)
    wip = dirty.nodes[0]
    head_idx = next(i for i, n in enumerate(clean.nodes) if n.is_head)
    head = dirty.nodes[head_idx + 1]
    assert wip.lane == 3
    original_pipe = clean.nodes[head_idx].cells[4]
    assert original_pipe.cell_type == CellType.PIPE
    assert head.cells[4] == CellInfo.horizontal_pipe(
        UNCOMMITTED_COLOR_INDEX, original_pipe.color_index
    )
    assert head.cells[wip.lane * 2] == CellInfo.merge_left(UNCOMMITTED_COLOR_INDEX)


def test_true_obstruction_still_uses_free_lane_without_erasing_branches() -> None:
    parents = [
        [1, 6],
        [6, 3],
        [11],
        [9],
        [7],
        [7, 11, 10],
        [9, 10, 7],
        [11, 9, 10],
        [9],
        [11, 10],
        [11],
        [],
    ]
    prototype = _crossing_history()[0][0]
    commits = [
        replace(prototype, sha=str(i), parents=list(map(str, p))) for i, p in enumerate(parents)
    ]
    branches = [
        BranchInfo("dev", target_sha="0"),
        BranchInfo("feature", target_sha="8", is_head=True),
    ]
    clean = build_graph(commits, branches)
    dirty = build_graph(commits, branches, uncommitted_count=1)
    head_idx = next(i for i, n in enumerate(clean.nodes) if n.is_head)
    head = clean.nodes[head_idx]
    assert clean.nodes[head_idx - 1].cells[head.lane * 2].cell_type == CellType.HORIZONTAL
    assert dirty.nodes[0].lane == clean.max_lane + 1


def test_compound_relay_bend_is_not_replaced_with_simple_tee() -> None:
    relay = CellInfo(CellType.BRANCH_LEFT, color_index=7, pipe_color_index=0)
    nodes = [graph_v2.GraphNode(cells=[relay]), graph_v2.GraphNode()]
    assert not graph_v2._is_wip_compatible(nodes, 1, 0)
    nodes[0].cells[0] = CellInfo.branch_left(7)
    assert graph_v2._is_wip_compatible(nodes, 1, 0)


# ---- branch colour continuity (from test_branch_color_continuity.py) -----


@pytest.mark.parametrize("branch_name", ["dev", "integration"])
@pytest.mark.parametrize("marker_kind", [None, "stash", "wip"])
@pytest.mark.parametrize("reverse_refs", [False, True])
@pytest.mark.parametrize("remote_tip", ["new", "previous"])
def test_ancestor_branch_label_preserves_continuing_history(
    branch_name: str,
    marker_kind: str | None,
    reverse_refs: bool,
    remote_tip: str,
) -> None:
    commits = [
        _commit_short("new", "previous"),
        _commit_short("previous", "base"),
        _commit_short("base", "root"),
        _commit_short("root"),
    ]
    if marker_kind:
        commits.insert(1, _commit_short("marker", "base", kind=marker_kind))
    branches = [
        BranchInfo(branch_name, target_sha="new"),
        BranchInfo("redesign", target_sha="base"),
        BranchInfo(f"origin/{branch_name}", target_sha=remote_tip, is_remote=True),
    ]
    if reverse_refs:
        branches.reverse()

    for head_name in (branch_name, "redesign"):
        for branch in branches:
            branch.is_head = branch.name == head_name
        for wip_count in (None, 2):
            layout = build_graph(commits, branches, uncommitted_count=wip_count)
            nodes = {n.commit.sha: n for n in layout.nodes if n.commit}
            for sha in ("new", "previous", "base", "root"):
                assert nodes[sha].color_index == _pick_branch_color(branch_name), sha
            if marker_kind == "wip":
                assert nodes["marker"].color_index == UNCOMMITTED_COLOR_INDEX


@pytest.mark.parametrize("head_name", ["dev", "redesign"])
def test_new_branch_at_same_tip_does_not_recolor_dev(head_name: str) -> None:
    branches = [
        BranchInfo(name, target_sha="base", is_head=name == head_name)
        for name in ("redesign", "dev")
    ]
    layout = build_graph([_commit_short("base", "root"), _commit_short("root")], branches)
    assert all(node.color_index == _pick_branch_color("dev") for node in layout.nodes)


@pytest.mark.parametrize("head_name", ["main", "dev"])
@pytest.mark.parametrize("marker_kind", [None, "stash", "wip"])
@pytest.mark.parametrize("with_merge", [False, True])
def test_main_fork_keeps_blue_trunk_and_green_dev(
    head_name: str, marker_kind: str | None, with_merge: bool
) -> None:
    commits = [
        _commit_short("dev-tip", "dev-old"),
        _commit_short("dev-old", "fork"),
        _commit_short("main-tip", "fork"),
        _commit_short("fork", "older"),
        _commit_short("older", "root"),
        _commit_short("root"),
    ]
    main_tip = "main-tip"
    if with_merge:
        commits.remove(next(c for c in commits if c.sha == "main-tip"))
        commits.insert(0, _commit_short("merge", "fork", "dev-tip"))
        main_tip = "merge"
    if marker_kind:
        commits.insert(2, _commit_short("marker", "fork", kind=marker_kind))
    branches = [
        BranchInfo("dev", target_sha="dev-tip", is_head=head_name == "dev"),
        BranchInfo("main", target_sha=main_tip, is_head=head_name == "main"),
        BranchInfo("redesign", target_sha="dev-old"),
    ]
    layout = build_graph(commits, branches)
    nodes = {n.commit.sha: n for n in layout.nodes}
    blue, green = _pick_branch_color("main"), _pick_branch_color("dev")
    for sha in (main_tip, "fork", "older", "root"):
        assert nodes[sha].color_index == blue, sha
    for sha in ("dev-tip", "dev-old"):
        assert nodes[sha].color_index == green, sha


def test_merge_preserves_named_first_parent_behind_unlabelled_commits() -> None:
    layout = build_graph(
        [
            _commit_short("merge", "unlabelled", "other"),
            _commit_short("unlabelled", "side"),
            _commit_short("other", "root"),
            _commit_short("side", "root"),
            _commit_short("root"),
        ],
        [BranchInfo("main", target_sha="merge"), BranchInfo("redesign", target_sha="side")],
    )
    nodes = {n.commit.sha: n for n in layout.nodes}
    assert nodes["side"].color_index == _pick_branch_color("redesign")


# ---- serialisation, ColorAssigner, refs maps, off-window parents ---------


def test_graph_to_dicts_roundtrip_and_pipe_color_zero() -> None:
    c1, c2 = "a" * 40, "b" * 40
    layout = build_graph([_c(c2, parents=[c1], ts=2), _c(c1, ts=1)], [])
    rows = graph_to_dicts(layout)
    assert len(rows) == 2
    assert rows[0]["cells"][0] == {"t": int(CellType.COMMIT), "c": 1}

    for ctype in (
        CellType.HORIZONTAL_PIPE,
        CellType.TEE_RIGHT,
        CellType.TEE_LEFT,
        CellType.TEE_UP,
        CellType.CROSS,
    ):
        d = CellInfo(ctype, color_index=15, pipe_color_index=0).to_dict()
        assert d["p"] == 0
        assert d["c"] == 15


def test_palette_and_deterministic_branch_color() -> None:
    assert len(BRANCH_PALETTE) == 40
    assert UNCOMMITTED_COLOR_INDEX == 40
    assert _pick_branch_color("main") == 1
    assert _pick_branch_color("dev") == 0

    names = ["main-content", "feature/login", "release/1.2", "Bugfix/Auth", "main"]
    expected = [_pick_branch_color(n) for n in names]
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from git_py_cli.core.graph_v2 import _pick_branch_color as f;"
            "print(','.join(str(f(n)) for n in "
            "['main-content','feature/login','release/1.2','Bugfix/Auth','main']))",
        ],
        text=True,
    ).strip()
    assert out == ",".join(str(i) for i in expected)


def test_nameless_second_parent_colour_seeded_by_sha() -> None:
    assigner = ColorAssigner()
    lane_a = assigner.assign_fork_sibling_color(5, None, seed=_sha_color_seed("a" * 40))
    assert lane_a == _sha_color_seed("a" * 40)
    lane_b = assigner.assign_fork_sibling_color(6, None, seed=_sha_color_seed("a" * 40))
    assert lane_b == (_sha_color_seed("a" * 40) + 1) % len(BRANCH_PALETTE)
    lane_c = assigner.assign_fork_sibling_color(5, None, seed=_sha_color_seed("b" * 40))
    assert lane_c == _sha_color_seed("b" * 40)


def test_off_window_parent_lane_continues_to_bottom() -> None:
    ext = "e" * 40
    commits = [
        _c("c3" + "0" * 38, parents=["c2" + "0" * 38], ts=4),
        _c("c2" + "0" * 38, parents=["c1" + "0" * 38], ts=3),
        _c("c1" + "0" * 38, parents=[ext], ts=2),
        _c("z0" + "0" * 38, ts=1),
    ]
    layout = build_graph(commits, [])
    nodes = {n.commit.sha[:2]: n for n in layout.nodes}
    assert nodes["z0"].cells[nodes["c1"].lane * 2].cell_type == CellType.PIPE


def test_build_refs_and_branch_refs_maps() -> None:
    sha = "a" * 40
    branches_list = [
        BranchInfo(name="main", is_head=True, is_remote=False, target_sha=sha),
        BranchInfo(name="origin/main", is_head=False, is_remote=True, target_sha=sha),
        BranchInfo(
            name="origin/HEAD",
            is_head=False,
            is_remote=True,
            target_sha="refs/remotes/origin/main",
        ),
        BranchInfo(name="broken", is_head=False, is_remote=False, target_sha=None),
    ]
    branch_map = _build_branch_refs_map(branches_list)
    assert list(branch_map.keys()) == [sha]
    assert len(branch_map[sha]) == 2

    refs_map = _build_refs_map([TagInfo(name="v1.0", target_sha=sha)], head_target_sha=sha)
    assert refs_map[sha] == ["HEAD", "v1.0"]


# ---- 5 000-commit benchmark (< 1.0 s) ------------------------------------


def test_performance_5000_commits_under_one_second() -> None:
    """Synthetic 5 000-commit DAG with branching, merges, and WIP finishes in < 1.0 s."""
    total = 5000
    commits: list[CommitInfo] = []
    # Build oldest-first so parent SHAs exist, then reverse to newest-first.
    main_tip: str | None = None
    feature_tip: str | None = None
    for i in range(total):
        sha = f"{i:040x}"
        if i == 0:
            parents: list[str] = []
            main_tip = sha
        elif i % 25 == 5:
            # Fork a short-lived feature branch off main
            parents = [main_tip]  # type: ignore[list-item]
            feature_tip = sha
        elif feature_tip is not None and i % 25 in (6, 7, 8):
            parents = [feature_tip]
            feature_tip = sha
        elif feature_tip is not None and i % 25 == 9:
            # Merge feature branch back into main
            parents = [main_tip, feature_tip]  # type: ignore[list-item]
            main_tip = sha
            feature_tip = None
        else:
            parents = [main_tip]  # type: ignore[list-item]
            main_tip = sha
        commits.append(_c(sha, parents=parents, message=f"commit {i}", ts=i))

    commits.reverse()
    assert main_tip is not None
    branches = [
        _b("main", main_tip, is_head=True),
        _b("dev", commits[10].sha),
        _b("feature/bench", commits[30].sha),
    ]

    t0 = time.perf_counter()
    layout = build_graph(commits, branches, uncommitted_count=3, head_commit_sha=main_tip)
    elapsed = time.perf_counter() - t0

    assert len(layout.nodes) == total + 1
    assert layout.nodes[0].is_uncommitted
    assert elapsed < 1.0, f"5 000-commit build_graph took {elapsed:.3f}s (budget < 1.0s)"
