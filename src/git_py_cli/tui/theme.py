"""High-contrast terminal colour palettes and Rich style mappings for the TUI.

``core/graph_v2.py`` produces deterministic palette indices ``0..39`` (for
branches) plus :data:`UNCOMMITTED_COLOR_INDEX` (``40``, for WIP nodes).
Because the desktop ``BRANCH_PALETTE`` uses dark muted fills designed for
wide GUI lines and badges, this module maps the same indices onto crisp,
high-contrast terminal hex colours optimised for thin Unicode box-drawing
characters (``│``, ``●``, ``╭``, ``╮``, ``╰``, ``╯``) on both dark and light
terminal themes.
"""
from __future__ import annotations

from git_py_cli.core.graph_v2 import UNCOMMITTED_COLOR_INDEX
from git_py_cli.core.models import FileStatus

# 40 high-contrast colours for dark terminal backgrounds (indices 0..39).
# Preserves the semantic hue assignment of ``core.graph_v2.BRANCH_PALETTE``:
# index 0 = green (dev/develop), index 1 = blue (main/master), index 2 = red,
# index 3 = amber, index 4 = violet, etc.
TUI_BRANCH_PALETTE_DARK: tuple[str, ...] = (
    "#4ADE80",  # 0   green       (dev / develop)
    "#60A5FA",  # 1   blue        (main / master)
    "#F87171",  # 2   red
    "#FBBF24",  # 3   amber
    "#A78BFA",  # 4   violet
    "#2DD4BF",  # 5   teal
    "#F472B6",  # 6   pink
    "#6EE7B7",  # 7   mint
    "#FB923C",  # 8   orange
    "#9CA3AF",  # 9   grey
    "#C4B5FD",  # 10  lavender
    "#A3E635",  # 11  lime
    "#BEF264",  # 12  olive
    "#7DD3FC",  # 13  steel
    "#FCA5A5",  # 14  rust
    "#FDE047",  # 15  gold
    "#C084FC",  # 16  plum
    "#22D3EE",  # 17  cyan
    "#FB7185",  # 18  rose
    "#86EFAC",  # 19  sage
    "#FDBA74",  # 20  copper
    "#94A3B8",  # 21  slate
    "#D8B4FE",  # 22  lilac
    "#34D399",  # 23  pine
    "#5EEAD4",  # 24  sea
    "#FF8A7A",  # 25  coral
    "#E0B066",  # 26  bronze
    "#818CF8",  # 27  indigo
    "#38BDF8",  # 28  sky
    "#E6CFA0",  # 29  sand
    "#F48FB1",  # 30  burgundy
    "#FFAB91",  # 31  peach
    "#D4D47A",  # 32  khaki
    "#4ECDC4",  # 33  jade
    "#E879F9",  # 34  fuchsia
    "#D99B78",  # 35  chestnut
    "#66B2FF",  # 36  cerulean
    "#B8A2E8",  # 37  wisteria
    "#E5A97C",  # 38  sandalwood
    "#9CCC65",  # 39  moss
)

# Colour index 40 (UNCOMMITTED_COLOR_INDEX) on dark backgrounds.
TUI_WIP_COLOR_DARK: str = "#D8DEE9"

# 40 legible saturated colours for light terminal backgrounds (indices 0..39).
# Every entry meets WCAG AA contrast (>= 4.5:1) against white (#FFFFFF).
TUI_BRANCH_PALETTE_LIGHT: tuple[str, ...] = (
    "#15803D",  # 0   green       (dev / develop)
    "#1D4ED8",  # 1   blue        (main / master)
    "#B91C1C",  # 2   red
    "#B45309",  # 3   amber
    "#6D28D9",  # 4   violet
    "#0F766E",  # 5   teal
    "#BE185D",  # 6   pink
    "#047857",  # 7   mint
    "#C2410C",  # 8   orange
    "#4B5563",  # 9   grey
    "#5B21B6",  # 10  lavender
    "#4D7C0F",  # 11  lime
    "#3F6212",  # 12  olive
    "#0369A1",  # 13  steel
    "#991B1B",  # 14  rust
    "#A16207",  # 15  gold
    "#7E22CE",  # 16  plum
    "#0E7490",  # 17  cyan
    "#BE123C",  # 18  rose
    "#166534",  # 19  sage
    "#9A3412",  # 20  copper
    "#334155",  # 21  slate
    "#6B21A8",  # 22  lilac
    "#065F46",  # 23  pine
    "#115E59",  # 24  sea
    "#C0392B",  # 25  coral
    "#854D0E",  # 26  bronze
    "#3730A3",  # 27  indigo
    "#0274B3",  # 28  sky
    "#785A28",  # 29  sand
    "#881337",  # 30  burgundy
    "#B84A27",  # 31  peach
    "#6B6520",  # 32  khaki
    "#0B6E68",  # 33  jade
    "#A21CAF",  # 34  fuchsia
    "#7C3F23",  # 35  chestnut
    "#1E5AA8",  # 36  cerulean
    "#5E4699",  # 37  wisteria
    "#8A4E27",  # 38  sandalwood
    "#4E6E24",  # 39  moss
)

# Colour index 40 (UNCOMMITTED_COLOR_INDEX) on light backgrounds.
TUI_WIP_COLOR_LIGHT: str = "#475569"

# Default palette alias (dark theme).
TUI_BRANCH_PALETTE: tuple[str, ...] = TUI_BRANCH_PALETTE_DARK

# Semantic badge & metadata styles for graph rows.
TAG_BADGE_STYLE_DARK: str = "bold #FACC15"
TAG_BADGE_STYLE_LIGHT: str = "bold #92400E"
DETACHED_HEAD_STYLE_DARK: str = "bold #F87171"
DETACHED_HEAD_STYLE_LIGHT: str = "bold #B91C1C"
OVERFLOW_BADGE_STYLE_DARK: str = "dim #94A3B8"
OVERFLOW_BADGE_STYLE_LIGHT: str = "dim #64748B"
SHORT_SHA_STYLE_DARK: str = "dim #94A3B8"
SHORT_SHA_STYLE_LIGHT: str = "dim #64748B"
WIP_SUMMARY_STYLE_DARK: str = "italic #D8DEE9"
WIP_SUMMARY_STYLE_LIGHT: str = "italic #475569"
STASH_SUMMARY_STYLE_DARK: str = "italic #FBBF24"
STASH_SUMMARY_STYLE_LIGHT: str = "italic #B45309"


def branch_color(color_index: int, *, light: bool = False) -> str:
    """Resolve a ``graph_v2`` palette index to a terminal hex colour string.

    Index :data:`UNCOMMITTED_COLOR_INDEX` (``40``) resolves to the dedicated
    WIP colour; indices ``0..39`` index directly into the 40-colour palette,
    and any other integer wraps safely modulo the palette length.
    """
    if color_index == UNCOMMITTED_COLOR_INDEX:
        return TUI_WIP_COLOR_LIGHT if light else TUI_WIP_COLOR_DARK
    palette = TUI_BRANCH_PALETTE_LIGHT if light else TUI_BRANCH_PALETTE_DARK
    return palette[color_index % len(palette)]


# Single-character status codes and Rich styles for working-tree / commit files.
FILE_STATUS_CODE: dict[FileStatus, str] = {
    FileStatus.NEW: "A",
    FileStatus.MODIFIED: "M",
    FileStatus.DELETED: "D",
    FileStatus.RENAMED: "R",
    FileStatus.COPIED: "C",
    FileStatus.UNTRACKED: "?",
    FileStatus.IGNORED: "I",
    FileStatus.CONFLICTED: "!",
    FileStatus.TYPE_CHANGED: "T",
}

FILE_STATUS_STYLE: dict[FileStatus, str] = {
    FileStatus.NEW: "bold green",
    FileStatus.MODIFIED: "bold yellow",
    FileStatus.DELETED: "bold red",
    FileStatus.RENAMED: "bold cyan",
    FileStatus.COPIED: "bold cyan",
    FileStatus.UNTRACKED: "bright_magenta",
    FileStatus.IGNORED: "dim",
    FileStatus.CONFLICTED: "bold red reverse",
    FileStatus.TYPE_CHANGED: "bold blue",
}


def file_status_display(status: FileStatus) -> tuple[str, str]:
    """Return ``(short_code, rich_style)`` for *status*."""
    return FILE_STATUS_CODE[status], FILE_STATUS_STYLE[status]


__all__ = [
    "DETACHED_HEAD_STYLE_DARK",
    "DETACHED_HEAD_STYLE_LIGHT",
    "FILE_STATUS_CODE",
    "FILE_STATUS_STYLE",
    "OVERFLOW_BADGE_STYLE_DARK",
    "OVERFLOW_BADGE_STYLE_LIGHT",
    "SHORT_SHA_STYLE_DARK",
    "SHORT_SHA_STYLE_LIGHT",
    "STASH_SUMMARY_STYLE_DARK",
    "STASH_SUMMARY_STYLE_LIGHT",
    "TAG_BADGE_STYLE_DARK",
    "TAG_BADGE_STYLE_LIGHT",
    "TUI_BRANCH_PALETTE",
    "TUI_BRANCH_PALETTE_DARK",
    "TUI_BRANCH_PALETTE_LIGHT",
    "TUI_WIP_COLOR_DARK",
    "TUI_WIP_COLOR_LIGHT",
    "WIP_SUMMARY_STYLE_DARK",
    "WIP_SUMMARY_STYLE_LIGHT",
    "branch_color",
    "file_status_display",
]
