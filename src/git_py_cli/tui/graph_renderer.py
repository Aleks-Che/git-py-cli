"""Terminal graph renderer translating ``core.graph_v2`` cells into ``rich.text.Text``.

Every graph cell is rendered as **strictly 2 terminal columns** (verified with
:func:`rich.cells.cell_len`) in both Unicode box-drawing mode and ``--ascii``
fallback mode so lane columns never drift across rows.
"""
from __future__ import annotations

from collections.abc import Sequence

from rich.cells import cell_len
from rich.text import Text

from git_py_cli.core.graph_v2 import BranchRef, CellInfo, CellType, _pick_branch_color
from git_py_cli.tui.theme import (
    DETACHED_HEAD_STYLE_DARK,
    DETACHED_HEAD_STYLE_LIGHT,
    OVERFLOW_BADGE_STYLE_DARK,
    OVERFLOW_BADGE_STYLE_LIGHT,
    SHORT_SHA_STYLE_DARK,
    SHORT_SHA_STYLE_LIGHT,
    STASH_SUMMARY_STYLE_DARK,
    STASH_SUMMARY_STYLE_LIGHT,
    TAG_BADGE_STYLE_DARK,
    TAG_BADGE_STYLE_LIGHT,
    WIP_SUMMARY_STYLE_DARK,
    WIP_SUMMARY_STYLE_LIGHT,
    branch_color,
)

# Cell types that always carry both a horizontal/primary colour (``color_index``)
# and a vertical pipe colour (``pipe_color_index``).
_PIPE_AWARE_TYPES: frozenset[CellType] = frozenset(
    {
        CellType.HORIZONTAL_PIPE,
        CellType.TEE_RIGHT,
        CellType.TEE_LEFT,
        CellType.TEE_UP,
        CellType.CROSS,
    }
)

# Parsed cell tuple: (cell_type, color_index, pipe_color_index, has_pipe_color, direction)
_ParsedCell = tuple[CellType, int, int, bool, int]


def _parse_cell(cell: CellInfo | dict) -> _ParsedCell:
    """Normalise a :class:`CellInfo` or its serialised ``dict`` representation."""
    if isinstance(cell, CellInfo):
        ct = cell.cell_type
        c = cell.color_index
        d = cell.direction
        if ct in _PIPE_AWARE_TYPES:
            return (ct, c, cell.pipe_color_index, True, d)
        if ct == CellType.BRANCH_LEFT:
            is_split = cell.pipe_color_index != c
            return (ct, c, cell.pipe_color_index, is_split, d)
        return (ct, c, c, False, d)

    ct = CellType(int(cell.get("t", 0)))
    c = int(cell.get("c", 0))
    d = int(cell.get("d", 0))
    raw_p = cell.get("p")
    has_p = raw_p is not None
    p = int(raw_p) if has_p else c
    return (ct, c, p, has_p, d)


def _emits_right(parsed: _ParsedCell) -> bool:
    """Return ``True`` if *parsed* sends a horizontal wire out of its right edge."""
    ct, c, p, has_p, d = parsed
    if ct in (
        CellType.BRANCH_RIGHT,
        CellType.MERGE_RIGHT,
        CellType.TEE_RIGHT,
        CellType.TEE_UP,
    ):
        return True
    if ct in (CellType.HORIZONTAL, CellType.HORIZONTAL_PIPE):
        return d >= 0
    if ct == CellType.CROSS:
        return d > 0
    if ct == CellType.BRANCH_LEFT:
        return has_p and p != c
    return False


def _receives_left_color(parsed: _ParsedCell) -> int | None:
    """Return the incoming horizontal colour index if *parsed* accepts a wire on its left."""
    ct, c, p, has_p, d = parsed
    if ct == CellType.BRANCH_LEFT:
        return p if (has_p and p != c) else c
    if ct in (CellType.MERGE_LEFT, CellType.TEE_LEFT):
        return c
    if ct == CellType.TEE_UP:
        return p if has_p else c
    if ct in (CellType.HORIZONTAL, CellType.HORIZONTAL_PIPE):
        return c if d <= 0 else None
    if ct == CellType.CROSS:
        return c if d < 0 else None
    return None


def _render_single_cell(
    out: Text,
    parsed: _ParsedCell,
    *,
    kind: str,
    is_head: bool,
    ascii_mode: bool,
    light_theme: bool,
) -> None:
    """Append exactly 2 terminal columns representing *parsed* to *out*."""
    ct, c_idx, p_idx, has_p, direction = parsed
    c_main = branch_color(c_idx, light=light_theme)
    c_pipe = branch_color(p_idx, light=light_theme) if has_p else c_main

    if ct == CellType.EMPTY:
        out.append("  ")
        return

    if ct == CellType.PIPE:
        out.append("|" if ascii_mode else "│", style=c_main)
        out.append(" ")
        return

    if ct == CellType.COMMIT:
        if kind == "wip":
            glyph = "o" if ascii_mode else "○"
            style = c_main
        elif kind == "stash":
            glyph = "#" if ascii_mode else "◆"
            style = c_main
        elif is_head:
            glyph = "@" if ascii_mode else "◉"
            style = f"bold {c_main}"
        else:
            glyph = "*" if ascii_mode else "●"
            style = c_main
        out.append(glyph, style=style)
        out.append(" ")
        return

    if ct == CellType.BRANCH_RIGHT:
        out.append("/-" if ascii_mode else "╭─", style=c_main)
        return

    if ct == CellType.BRANCH_LEFT:
        if has_p and p_idx != c_idx:
            # Relay-split bend: 90-degree turn (left + down) in ``p_idx``;
            # rightward corridor continuation in ``c_idx``.
            out.append("\\" if ascii_mode else "╮", style=c_pipe)
            out.append("-" if ascii_mode else "─", style=c_main)
        else:
            out.append("\\" if ascii_mode else "╮", style=c_main)
            out.append(" ")
        return

    if ct == CellType.MERGE_RIGHT:
        out.append("\\-" if ascii_mode else "╰─", style=c_main)
        return

    if ct == CellType.MERGE_LEFT:
        out.append("/" if ascii_mode else "╯", style=c_main)
        out.append(" ")
        return

    if ct == CellType.HORIZONTAL:
        h_ch = "-" if ascii_mode else "─"
        if direction < 0:
            out.append(h_ch, style=c_main)
            out.append(" ")
        elif direction > 0:
            out.append(" ")
            out.append(h_ch, style=c_main)
        else:
            out.append(h_ch * 2, style=c_main)
        return

    if ct == CellType.HORIZONTAL_PIPE:
        h_ch = "-" if ascii_mode else "─"
        if direction < 0:
            out.append(h_ch, style=c_main)
            out.append("+" if ascii_mode else "┤", style=c_pipe)
        elif direction > 0:
            out.append("|" if ascii_mode else "├", style=c_pipe)
            out.append(h_ch, style=c_main)
        else:
            out.append("+" if ascii_mode else "┼", style=c_pipe)
            out.append(h_ch, style=c_main)
        return

    if ct == CellType.TEE_RIGHT:
        out.append("+" if ascii_mode else "├", style=c_pipe)
        out.append("-" if ascii_mode else "─", style=c_main)
        return

    if ct == CellType.TEE_LEFT:
        out.append("-" if ascii_mode else "─", style=c_main)
        out.append("+" if ascii_mode else "┤", style=c_pipe)
        return

    if ct == CellType.TEE_UP:
        out.append("+" if ascii_mode else "┴", style=c_pipe)
        out.append("-" if ascii_mode else "─", style=c_main)
        return

    if ct == CellType.CROSS:
        h_ch = "-" if ascii_mode else "─"
        x_ch = "+" if ascii_mode else "┼"
        if direction < 0:
            out.append(h_ch, style=c_main)
            out.append(x_ch, style=c_pipe)
        elif direction > 0:
            out.append(x_ch, style=c_pipe)
            out.append(h_ch, style=c_main)
        else:
            out.append(x_ch, style=c_pipe)
            out.append(" ")
        return

    # Defensive fallback for any unknown enum value: keep 2-column invariant.
    out.append("  ")


def render_graph_cells(
    cells: Sequence[CellInfo | dict],
    *,
    kind: str = "commit",
    is_head: bool = False,
    ascii_mode: bool = False,
    light_theme: bool = False,
    max_lanes: int | None = None,
) -> Text:
    """Render a row's ``graph_v2`` cell sequence into a styled :class:`rich.text.Text`.

    Every rendered cell occupies **exactly 2 terminal columns**
    (``cell_len(result.plain) == 2 * len(rendered_cells)``).  Odd-index
    :attr:`CellType.EMPTY` gap cells that sit directly between a right-emitting
    connector and a left-receiving corner/junction are automatically bridged
    horizontally so adjacent lane forks and merges draw continuous lines.
    """
    if max_lanes is not None:
        cells = cells[: max(0, max_lanes) * 2]

    parsed = [_parse_cell(cell) for cell in cells]
    out = Text()
    h_bridge = "--" if ascii_mode else "──"

    last_idx = len(parsed) - 1
    for idx, item in enumerate(parsed):
        if item[0] == CellType.EMPTY and idx % 2 == 1 and 0 < idx < last_idx:
            if _emits_right(parsed[idx - 1]):
                bridge_color_idx = _receives_left_color(parsed[idx + 1])
                if bridge_color_idx is not None:
                    out.append(h_bridge, style=branch_color(bridge_color_idx, light=light_theme))
                    continue

        _render_single_cell(
            out,
            item,
            kind=kind,
            is_head=is_head,
            ascii_mode=ascii_mode,
            light_theme=light_theme,
        )

    return out


def _branch_short_name(name: str, is_remote: bool) -> str:
    """Strip ``<remote>/`` prefix from remote branch names for duplicate detection."""
    if is_remote and "/" in name:
        return name.split("/", 1)[1]
    return name


def _suppress_duplicate_refs(
    branch_refs: Sequence[dict | BranchRef],
) -> list[tuple[str, bool, bool]]:
    """Filter out ``*/HEAD`` pseudo-refs and remotes duplicating a local branch."""
    normalised: list[tuple[str, bool, bool]] = []
    for ref in branch_refs:
        if isinstance(ref, BranchRef):
            name, is_head, is_remote = ref.name, ref.is_head, ref.is_remote
        else:
            name = str(ref.get("name", ""))
            is_head = bool(ref.get("is_head", False))
            is_remote = bool(ref.get("is_remote", False))
        if name:
            normalised.append((name, is_head, is_remote))

    local_names = {name for name, _is_head, is_remote in normalised if not is_remote}
    seen: set[tuple[str, bool]] = set()
    kept: list[tuple[str, bool, bool]] = []
    for name, is_head, is_remote in normalised:
        if name == "origin/HEAD" or (is_remote and name.split("/", 1)[-1] == "HEAD"):
            continue
        if is_remote and _branch_short_name(name, True) in local_names:
            continue
        key = (name, is_remote)
        if key in seen:
            continue
        seen.add(key)
        kept.append((name, is_head, is_remote))
    return kept


def _branch_badge_priority(
    name: str,
    is_head: bool,
    is_remote: bool,
    head_branch: str | None,
) -> int:
    """Sort bucket for ref badges (lower = shown first)."""
    if is_head or (not is_remote and head_branch is not None and name == head_branch):
        return 0
    if not is_remote:
        lower = name.lower()
        if lower in ("main", "master"):
            return 1
        if lower in ("dev", "develop"):
            return 2
        return 3
    return 4


def render_ref_badges(
    branch_refs: Sequence[dict],
    tags: Sequence[str],
    *,
    head_branch: str | None = None,
    light_theme: bool = False,
    max_visible: int = 2,
) -> Text:
    """Render compact coloured branch and tag badges with ``+N`` overflow collapse.

    Suppresses synthetic ``origin/HEAD`` (and any remote ``*/HEAD``) entries as
    well as remote branches whose short name matches a local branch on the same
    commit.
    """
    branches = _suppress_duplicate_refs(branch_refs)
    branches.sort(key=lambda b: _branch_badge_priority(b[0], b[1], b[2], head_branch))

    items: list[tuple[str, str]] = []
    for name, is_head, is_remote in branches:
        effective_head = is_head or (
            not is_remote and head_branch is not None and name == head_branch
        )
        color = branch_color(_pick_branch_color(name), light=light_theme)
        if effective_head:
            style = f"bold {color}"
        elif is_remote:
            style = f"italic {color}"
        else:
            style = color
        items.append((f"[{name}]", style))

    tag_style = TAG_BADGE_STYLE_LIGHT if light_theme else TAG_BADGE_STYLE_DARK
    detached_style = DETACHED_HEAD_STYLE_LIGHT if light_theme else DETACHED_HEAD_STYLE_DARK
    seen_tags: set[str] = set()
    for tag in tags:
        if not tag or tag in seen_tags:
            continue
        seen_tags.add(tag)
        style = detached_style if tag == "HEAD" else tag_style
        items.append((f"[{tag}]", style))

    if not items:
        return Text()

    limit = max(0, max_visible)
    shown = items[:limit]
    overflow = len(items) - len(shown)

    out = Text()
    for idx, (label, style) in enumerate(shown):
        if idx > 0:
            out.append(" ")
        out.append(label, style=style)

    if overflow > 0:
        if shown:
            out.append(" ")
        overflow_style = OVERFLOW_BADGE_STYLE_LIGHT if light_theme else OVERFLOW_BADGE_STYLE_DARK
        out.append(f"+{overflow}", style=overflow_style)

    return out


def _extract_row_fields(
    row: dict,
    *,
    head_sha: str | None,
    head_branch: str | None,
) -> tuple[str, str, str, bool, list[dict], list[str], str]:
    """Extract ``(kind, summary, short_sha, is_head, branch_refs, tags, sha)`` from *row*."""
    commit = row.get("commit")
    is_uncommitted = bool(row.get("is_uncommitted"))

    if is_uncommitted:
        kind = "wip"
    elif commit is not None:
        kind = str(commit.get("kind", "commit"))
    else:
        kind = str(row.get("kind", "commit"))

    if commit is not None:
        sha = str(commit.get("sha", ""))
        short_sha = str(commit.get("short_sha", "") or row.get("short_sha", ""))
        summary = str(commit.get("subject", "") or row.get("subject", ""))
    elif is_uncommitted:
        sha = str(row.get("sha", ""))
        short_sha = str(row.get("short_sha", ""))
        if short_sha == "WIP":
            short_sha = ""
        count = row.get("uncommitted_count")
        default_summary = (
            f"WIP ({count} changes)" if count is not None else "WIP: Uncommitted changes"
        )
        summary = str(row.get("subject") or default_summary)
    else:
        sha = str(row.get("sha", ""))
        short_sha = str(row.get("short_sha", ""))
        summary = str(row.get("subject", ""))

    is_head = False
    if kind == "commit":
        is_head = bool(row.get("is_head")) or (bool(head_sha) and bool(sha) and sha == head_sha)

    if "branch_refs" in row:
        branch_refs = list(row.get("branch_refs") or [])
    else:
        branch_refs = [
            {
                "name": name,
                "is_head": is_head and head_branch is not None and name == head_branch,
                "is_remote": False,
            }
            for name in (row.get("branch_names") or [])
        ]

    has_head_branch = any(
        (b.is_head if isinstance(b, BranchRef) else bool(b.get("is_head")))
        or (
            head_branch is not None
            and not (b.is_remote if isinstance(b, BranchRef) else bool(b.get("is_remote")))
            and (b.name if isinstance(b, BranchRef) else b.get("name")) == head_branch
        )
        for b in branch_refs
    )

    if "tags" in row:
        tags = [str(t) for t in (row.get("tags") or []) if t]
    else:
        raw_refs = [str(r) for r in (row.get("refs") or []) if r]
        tags = [r for r in raw_refs if not (r == "HEAD" and has_head_branch)]

    return kind, summary, short_sha, is_head, branch_refs, tags, sha


def render_graph_row(
    row: dict,
    *,
    head_sha: str | None = None,
    head_branch: str | None = None,
    ascii_mode: bool = False,
    light_theme: bool = False,
    graph_width_lanes: int = 0,
) -> Text:
    """Compose a complete commit graph row ``[graph] [badges] [summary] [short_sha]``.

    When *graph_width_lanes* is positive, the graph cell prefix is right-padded
    with spaces to ``graph_width_lanes * 4`` terminal columns (each lane spans
    two 2-column cells: lane centre + inter-lane gap) so badges and commit
    messages align vertically across all rows.
    """
    kind, summary, short_sha, is_head, branch_refs, tags, _sha = _extract_row_fields(
        row,
        head_sha=head_sha,
        head_branch=head_branch,
    )

    cells = row.get("cells") or []
    graph_text = render_graph_cells(
        cells,
        kind=kind,
        is_head=is_head,
        ascii_mode=ascii_mode,
        light_theme=light_theme,
    )
    if graph_width_lanes > 0:
        target_cols = graph_width_lanes * 4
        current_cols = cell_len(graph_text.plain)
        if current_cols < target_cols:
            graph_text.append(" " * (target_cols - current_cols))

    badges_text = render_ref_badges(
        branch_refs,
        tags,
        head_branch=head_branch,
        light_theme=light_theme,
    )

    result = Text()
    result.append_text(graph_text)

    has_trailing = bool(badges_text.plain or summary or short_sha)
    if graph_text.plain and has_trailing:
        result.append(" ")

    if badges_text.plain:
        result.append_text(badges_text)
        if summary or short_sha:
            result.append(" ")

    if summary:
        if kind == "wip":
            summary_style = WIP_SUMMARY_STYLE_LIGHT if light_theme else WIP_SUMMARY_STYLE_DARK
        elif kind == "stash":
            summary_style = STASH_SUMMARY_STYLE_LIGHT if light_theme else STASH_SUMMARY_STYLE_DARK
        elif is_head:
            summary_style = "bold"
        else:
            summary_style = ""
        result.append(summary, style=summary_style)

    if short_sha:
        if summary:
            result.append(" ")
        sha_style = SHORT_SHA_STYLE_LIGHT if light_theme else SHORT_SHA_STYLE_DARK
        result.append(short_sha, style=sha_style)

    return result


__all__ = [
    "render_graph_cells",
    "render_graph_row",
    "render_ref_badges",
]
