"""Unit tests for :mod:`git_py_cli.tui.theme` and :mod:`git_py_cli.tui.graph_renderer`."""
from __future__ import annotations

import pytest
from rich.cells import cell_len
from rich.text import Text

from git_py_cli.core.graph_v2 import (
    UNCOMMITTED_COLOR_INDEX,
    CellInfo,
    CellType,
    build_graph,
    graph_to_dicts,
)
from git_py_cli.core.models import BranchInfo, CommitInfo, FileStatus
from git_py_cli.tui.graph_renderer import (
    render_graph_cells,
    render_graph_row,
    render_ref_badges,
)
from git_py_cli.tui.theme import (
    FILE_STATUS_CODE,
    FILE_STATUS_STYLE,
    TUI_BRANCH_PALETTE_DARK,
    TUI_BRANCH_PALETTE_LIGHT,
    TUI_WIP_COLOR_DARK,
    TUI_WIP_COLOR_LIGHT,
    branch_color,
    file_status_display,
)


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


def _char_styles(text: Text) -> list[str]:
    """Return the effective style string for each character index in *text*."""
    styles = [""] * len(text.plain)
    for span in text.spans:
        for i in range(span.start, min(span.end, len(styles))):
            styles[i] = str(span.style)
    return styles


# ---- theme palettes & file status styles ---------------------------------


def test_theme_palettes_have_40_unique_hex_colors_plus_wip() -> None:
    assert len(TUI_BRANCH_PALETTE_DARK) == 40
    assert len(TUI_BRANCH_PALETTE_LIGHT) == 40
    assert len(set(TUI_BRANCH_PALETTE_DARK)) == 40
    assert len(set(TUI_BRANCH_PALETTE_LIGHT)) == 40

    for palette in (TUI_BRANCH_PALETTE_DARK, TUI_BRANCH_PALETTE_LIGHT):
        for hex_color in palette:
            assert hex_color.startswith("#") and len(hex_color) == 7
            int(hex_color[1:], 16)

    assert branch_color(0, light=False) == TUI_BRANCH_PALETTE_DARK[0]
    assert branch_color(1, light=False) == TUI_BRANCH_PALETTE_DARK[1]
    assert branch_color(0, light=True) == TUI_BRANCH_PALETTE_LIGHT[0]
    assert branch_color(1, light=True) == TUI_BRANCH_PALETTE_LIGHT[1]
    assert branch_color(0, light=False) != branch_color(0, light=True)
    assert branch_color(UNCOMMITTED_COLOR_INDEX, light=False) == TUI_WIP_COLOR_DARK
    assert branch_color(UNCOMMITTED_COLOR_INDEX, light=True) == TUI_WIP_COLOR_LIGHT
    # Out-of-range indices wrap cleanly without raising.
    assert branch_color(41, light=False) == TUI_BRANCH_PALETTE_DARK[1]


def test_file_status_mappings_cover_all_enum_members() -> None:
    for status in FileStatus:
        code, style = file_status_display(status)
        assert FILE_STATUS_CODE[status] == code
        assert FILE_STATUS_STYLE[status] == style
        assert cell_len(code) == 1
        assert style

    assert file_status_display(FileStatus.NEW) == ("A", "bold green")
    assert file_status_display(FileStatus.MODIFIED) == ("M", "bold yellow")
    assert file_status_display(FileStatus.DELETED) == ("D", "bold red")
    assert file_status_display(FileStatus.RENAMED) == ("R", "bold cyan")
    assert file_status_display(FileStatus.COPIED) == ("C", "bold cyan")
    assert file_status_display(FileStatus.UNTRACKED) == ("?", "bright_magenta")
    assert file_status_display(FileStatus.IGNORED) == ("I", "dim")
    assert file_status_display(FileStatus.CONFLICTED) == ("!", "bold red reverse")
    assert file_status_display(FileStatus.TYPE_CHANGED) == ("T", "bold blue")


# ---- all 13 CellType values & 2-column cell_len invariant ----------------


@pytest.mark.parametrize("ascii_mode", [False, True])
@pytest.mark.parametrize("cell_type", list(CellType))
def test_every_cell_type_renders_as_exactly_two_columns(
    cell_type: CellType, ascii_mode: bool
) -> None:
    cell = CellInfo(cell_type, color_index=2, pipe_color_index=1)
    rendered = render_graph_cells([cell], ascii_mode=ascii_mode)
    assert cell_len(rendered.plain) == 2, (
        f"{cell_type.name} (ascii={ascii_mode}) rendered {rendered.plain!r} "
        f"with cell_len={cell_len(rendered.plain)}"
    )
    if ascii_mode:
        assert rendered.plain.isascii()


@pytest.mark.parametrize("ascii_mode", [False, True])
def test_all_13_cell_types_in_one_sequence_keep_width_invariant(ascii_mode: bool) -> None:
    cells = [CellInfo(ct, color_index=3, pipe_color_index=1) for ct in CellType]
    rendered = render_graph_cells(cells, ascii_mode=ascii_mode)
    assert cell_len(rendered.plain) == 2 * len(cells)
    if ascii_mode:
        assert rendered.plain.isascii()


def test_unicode_and_ascii_glyphs_for_all_13_cell_types() -> None:
    expected_unicode = {
        CellType.EMPTY: "  ",
        CellType.PIPE: "│ ",
        CellType.COMMIT: "● ",
        CellType.BRANCH_RIGHT: "╭─",
        CellType.BRANCH_LEFT: "╮ ",
        CellType.MERGE_RIGHT: "╰─",
        CellType.MERGE_LEFT: "╯ ",
        CellType.HORIZONTAL: "──",
        CellType.HORIZONTAL_PIPE: "┼─",
        CellType.TEE_RIGHT: "├─",
        CellType.TEE_LEFT: "─┤",
        CellType.TEE_UP: "┴─",
        CellType.CROSS: "┼ ",
    }
    expected_ascii = {
        CellType.EMPTY: "  ",
        CellType.PIPE: "| ",
        CellType.COMMIT: "* ",
        CellType.BRANCH_RIGHT: "/-",
        CellType.BRANCH_LEFT: "\\ ",
        CellType.MERGE_RIGHT: "\\-",
        CellType.MERGE_LEFT: "/ ",
        CellType.HORIZONTAL: "--",
        CellType.HORIZONTAL_PIPE: "+-",
        CellType.TEE_RIGHT: "+-",
        CellType.TEE_LEFT: "-+",
        CellType.TEE_UP: "+-",
        CellType.CROSS: "+ ",
    }

    for ct in CellType:
        # Use matching color/pipe on BRANCH_LEFT so this checks plain (non-relay) bend.
        cell = CellInfo(ct, color_index=1, pipe_color_index=1)
        assert render_graph_cells([cell], ascii_mode=False).plain == expected_unicode[ct]
        assert render_graph_cells([cell], ascii_mode=True).plain == expected_ascii[ct]


# ---- HEAD / WIP / stash / normal commit glyphs ---------------------------


@pytest.mark.parametrize(
    ("kind", "is_head", "expected_unicode", "expected_ascii"),
    [
        ("commit", False, "● ", "* "),
        ("commit", True, "◉ ", "@ "),
        ("wip", False, "○ ", "o "),
        ("stash", False, "◆ ", "# "),
    ],
)
def test_commit_node_symbols(
    kind: str, is_head: bool, expected_unicode: str, expected_ascii: str
) -> None:
    cell = CellInfo.commit(1)
    u = render_graph_cells([cell], kind=kind, is_head=is_head, ascii_mode=False)
    a = render_graph_cells([cell], kind=kind, is_head=is_head, ascii_mode=True)
    assert u.plain == expected_unicode
    assert a.plain == expected_ascii
    assert cell_len(u.plain) == 2
    assert cell_len(a.plain) == 2


# ---- direction variants (-1, 0, +1) --------------------------------------


@pytest.mark.parametrize("ascii_mode", [False, True])
@pytest.mark.parametrize(
    "cell_type",
    [CellType.HORIZONTAL, CellType.HORIZONTAL_PIPE, CellType.CROSS],
)
def test_direction_variants_are_distinct_and_two_columns(
    cell_type: CellType, ascii_mode: bool
) -> None:
    outputs = {}
    for d in (-1, 0, 1):
        cell = CellInfo(cell_type, color_index=2, pipe_color_index=0, direction=d)
        rendered = render_graph_cells([cell], ascii_mode=ascii_mode)
        assert cell_len(rendered.plain) == 2
        outputs[d] = rendered.plain
    # All three directions must produce distinct renderings.
    assert len(set(outputs.values())) == 3, (
        f"{cell_type.name} (ascii={ascii_mode}) collapsed directions: {outputs}"
    )


# ---- two-color cells (CellInfo & dict forms, including pipe_color=0) -----


@pytest.mark.parametrize("light_theme", [False, True])
@pytest.mark.parametrize("as_dict", [False, True])
@pytest.mark.parametrize(
    ("cell", "slot0_idx", "slot1_idx"),
    [
        # HORIZONTAL_PIPE: pipe=0 (GREEN) at slot 0, horiz=2 (RED) at slot 1
        (CellInfo.horizontal_pipe(2, 0), 0, 2),
        (CellInfo.horizontal_pipe(2, 0, direction=-1), 2, 0),
        (CellInfo.horizontal_pipe(2, 0, direction=1), 0, 2),
        # TEE_RIGHT: pipe=0 at slot 0, horiz=3 at slot 1
        (CellInfo(CellType.TEE_RIGHT, color_index=3, pipe_color_index=0), 0, 3),
        # TEE_LEFT: horiz=3 at slot 0, pipe=0 at slot 1
        (CellInfo(CellType.TEE_LEFT, color_index=3, pipe_color_index=0), 3, 0),
        # TEE_UP: own child pipe=0 at slot 0, next child horiz=4 at slot 1
        (CellInfo(CellType.TEE_UP, color_index=4, pipe_color_index=0), 0, 4),
        # CROSS: direction=+1 (pipe=0, horiz=2) and direction=-1 (horiz=2, pipe=0)
        (CellInfo.cross(2, 0, direction=1), 0, 2),
        (CellInfo.cross(2, 0, direction=-1), 2, 0),
        # Relay-split BRANCH_LEFT: bend pipe=0 at slot 0, corridor horiz=5 at slot 1
        (CellInfo(CellType.BRANCH_LEFT, color_index=5, pipe_color_index=0), 0, 5),
    ],
)
def test_two_color_cells_apply_both_colors_including_index_zero(
    cell: CellInfo,
    slot0_idx: int,
    slot1_idx: int,
    as_dict: bool,
    light_theme: bool,
) -> None:
    payload = cell.to_dict() if as_dict else cell
    rendered = render_graph_cells([payload], light_theme=light_theme)
    assert cell_len(rendered.plain) == 2
    styles = _char_styles(rendered)
    assert styles[0] == branch_color(slot0_idx, light=light_theme)
    assert styles[1] == branch_color(slot1_idx, light=light_theme)


def test_relay_split_branch_left_differs_from_plain_branch_left() -> None:
    plain = render_graph_cells([CellInfo.branch_left(2)])
    relay = render_graph_cells([CellInfo(CellType.BRANCH_LEFT, color_index=5, pipe_color_index=2)])
    assert plain.plain == "╮ "
    assert relay.plain == "╮─"
    relay_styles = _char_styles(relay)
    assert relay_styles == [branch_color(2), branch_color(5)]


def test_cellinfo_and_dict_forms_render_identically() -> None:
    r, m1, f1, m2 = "0" * 40, "1" * 40, "2" * 40, "3" * 40
    commits = [
        _c(m2, [m1, f1], "merge", ts=4),
        _c(f1, [r], "feat", ts=3),
        _c(m1, [r], "main", ts=2),
        _c(r, [], "root", ts=1),
    ]
    layout = build_graph(commits, [BranchInfo("main", is_head=True, target_sha=m2)], 2, m2)
    rows = graph_to_dicts(layout)
    for node, row in zip(layout.nodes, rows, strict=True):
        t_obj = render_graph_cells(node.cells, is_head=node.is_head)
        t_dict = render_graph_cells(row["cells"], is_head=row["is_head"])
        assert t_obj.plain == t_dict.plain
        assert _char_styles(t_obj) == _char_styles(t_dict)
        assert cell_len(t_obj.plain) == 2 * len(node.cells)


def test_odd_empty_gap_cell_bridges_adjacent_connectors() -> None:
    cells = [
        CellInfo(CellType.TEE_RIGHT, color_index=2, pipe_color_index=1),
        CellInfo.empty(),
        CellInfo.merge_left(2),
        CellInfo.empty(),
    ]
    u = render_graph_cells(cells, ascii_mode=False)
    a = render_graph_cells(cells, ascii_mode=True)
    assert u.plain == "├───╯   "
    assert a.plain == "+---/   "
    assert cell_len(u.plain) == 2 * len(cells)
    assert cell_len(a.plain) == 2 * len(cells)
    # Trailing EMPTY outside a connector stays blank.
    assert u.plain[-2:] == "  "


def test_max_lanes_truncates_wide_cell_sequences() -> None:
    cells = [CellInfo.pipe(i % 10) for i in range(10)]  # 5 lanes = 10 cells
    capped = render_graph_cells(cells, max_lanes=2)
    assert cell_len(capped.plain) == 8  # 2 lanes * 2 cells * 2 cols
    zero = render_graph_cells(cells, max_lanes=0)
    assert zero.plain == ""


# ---- ref badges & overflow collapse +N -----------------------------------


def test_render_ref_badges_suppresses_origin_head_and_duplicate_remotes() -> None:
    branch_refs = [
        {"name": "main", "is_head": True, "is_remote": False},
        {"name": "origin/main", "is_head": False, "is_remote": True},
        {"name": "origin/HEAD", "is_head": False, "is_remote": True},
        {"name": "origin/release", "is_head": False, "is_remote": True},
    ]
    badges = render_ref_badges(branch_refs, [], head_branch="main", max_visible=5)
    assert "[main]" in badges.plain
    assert "[origin/release]" in badges.plain
    assert "origin/main" not in badges.plain
    assert "origin/HEAD" not in badges.plain


def test_render_ref_badges_prioritises_head_and_collapses_overflow() -> None:
    branch_refs = [
        {"name": "feat/a", "is_head": False, "is_remote": False},
        {"name": "feat/b", "is_head": False, "is_remote": False},
        {"name": "main", "is_head": True, "is_remote": False},
    ]
    tags = ["v1.0", "v1.1"]
    badges = render_ref_badges(branch_refs, tags, head_branch="main", max_visible=2)
    # 5 visible refs total -> 2 shown ([main] first) + "+3"
    assert badges.plain.startswith("[main] ")
    assert badges.plain.endswith(" +3")
    assert "v1.0" not in badges.plain
    assert "v1.1" not in badges.plain


def test_render_ref_badges_empty_returns_empty_text() -> None:
    assert render_ref_badges([], []).plain == ""


# ---- full render_graph_row -----------------------------------------------


def test_render_graph_row_composes_and_pads_consistently() -> None:
    r, m1, f1, m2 = "0" * 40, "1" * 40, "2" * 40, "3" * 40
    commits = [
        _c(m2, [m1, f1], "Merge feat into main", ts=4),
        _c(f1, [r], "feat: add renderer", ts=3),
        _c(m1, [r], "main: init core", ts=2),
        _c(r, [], "initial commit", ts=1),
    ]
    branches = [
        BranchInfo("main", is_head=True, target_sha=m2),
        BranchInfo("feat", target_sha=f1),
    ]
    layout = build_graph(commits, branches, uncommitted_count=2, head_commit_sha=m2)
    rows = graph_to_dicts(layout)
    # Attach enriched metadata similar to GraphViewModel
    rows[1]["branch_refs"] = [
        {"name": "main", "is_head": True, "is_remote": False},
        {"name": "origin/main", "is_head": False, "is_remote": True},
    ]
    rows[1]["refs"] = ["HEAD", "v0.1.0"]

    width_lanes = layout.max_lane + 1
    rendered_unicode = [
        render_graph_row(
            row,
            head_sha=m2,
            head_branch="main",
            ascii_mode=False,
            graph_width_lanes=width_lanes,
        )
        for row in rows
    ]
    rendered_ascii = [
        render_graph_row(
            row,
            head_sha=m2,
            head_branch="main",
            ascii_mode=True,
            graph_width_lanes=width_lanes,
        )
        for row in rows
    ]

    # WIP row starts with ○ / o and mentions the uncommitted count
    assert rendered_unicode[0].plain.startswith("○ ")
    assert "WIP (2 changes)" in rendered_unicode[0].plain
    assert rendered_ascii[0].plain.startswith("o ")

    # HEAD row has [main] and [v0.1.0] (origin/main and redundant HEAD suppressed) + short sha
    head_plain = rendered_unicode[1].plain
    assert "[main]" in head_plain
    assert "[v0.1.0]" in head_plain
    assert "origin/main" not in head_plain
    assert "[HEAD]" not in head_plain
    assert "Merge feat into main" in head_plain
    assert m2[:7] in head_plain

    # Verify all ASCII rows are strictly ASCII
    for line in rendered_ascii:
        assert line.plain.isascii()

    # Verify padding: a shorter-cell row padded to graph_width_lanes aligns with wider rows.
    short_row = {
        "commit": {"sha": r, "short_sha": r[:7], "subject": "short", "kind": "commit"},
        "cells": [CellInfo.commit(1).to_dict(), CellInfo.empty().to_dict()],
        "is_head": True,
        "branch_refs": [],
        "refs": [],
    }
    padded = render_graph_row(short_row, head_sha=r, graph_width_lanes=3)
    # 3 lanes * 4 cols = 12 cols graph + 1 space = summary starts at col 13
    assert padded.plain.index("short") == 13
    assert padded.plain.startswith("◉ ")
    assert r[:7] in padded.plain
