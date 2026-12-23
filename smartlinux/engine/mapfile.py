# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Parser for GNU ddrescue mapfiles.

Format reference (GNU ddrescue manual, "Mapfile structure"):
https://www.gnu.org/software/ddrescue/manual/ddrescue_manual.html#Mapfile-structure

The file has optional '#' comments, a single status line (either the modern
3-field ``current_pos current_status current_pass`` form or the legacy 2-field
``current_pos current_status`` form), and a contiguous, non-overlapping list of
data blocks ``pos size status``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Status characters allowed on the status line (manual: Mapfile structure).
STATUS_LINE_CHARS = frozenset(("?", "*", "%", "/", "-", "F", "G", "+"))
# Status characters allowed on data block lines.
BLOCK_STATUS_CHARS = frozenset(("?", "*", "/", "-", "+"))

# Non-negative integer in decimal or hex (no sign, no Python underscores).
_NONNEG_INT_RE = re.compile(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)\Z")
# Positive decimal integer for current_pass.
_DECIMAL_INT_RE = re.compile(r"[0-9]+\Z")


@dataclass(frozen=True)
class MapSummary:
    current_pos: int
    current_status: str
    blocks: tuple[tuple[int, int, str], ...]
    rescued: int
    non_tried: int
    non_trimmed: int
    non_scraped: int
    bad: int
    finished: bool


def _parse_nonneg_int(token: str, label: str, lineno: int) -> int:
    if not _NONNEG_INT_RE.match(token):
        raise ValueError(f"line {lineno}: invalid {label} {token!r}")
    try:
        value = int(token, 0)
    except ValueError as exc:
        raise ValueError(f"line {lineno}: invalid {label} {token!r}") from exc
    if value < 0:
        raise ValueError(f"line {lineno}: negative {label} {token!r}")
    return value


def parse(text: str) -> MapSummary:
    """Parse a GNU ddrescue mapfile into a MapSummary.

    Raises ValueError on malformed lines, invalid status characters, missing
    blocks, gaps (including a first block not starting at 0), or overlaps.
    """
    if not isinstance(text, str):
        raise ValueError("mapfile text must be a string")

    entries: list[tuple[int, list[str]]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        entries.append((lineno, line.split()))

    if not entries:
        raise ValueError("mapfile is empty (missing status line and data blocks)")

    # First non-comment line is the status line (2 or 3 fields).
    status_lineno, status_parts = entries[0]
    if len(status_parts) not in (2, 3):
        raise ValueError(
            f"line {status_lineno}: status line must have 2 or 3 fields, got {len(status_parts)}"
        )
    current_pos = _parse_nonneg_int(status_parts[0], "current_pos", status_lineno)
    current_status = status_parts[1]
    if current_status not in STATUS_LINE_CHARS:
        raise ValueError(
            f"line {status_lineno}: invalid status character {current_status!r}"
        )
    if len(status_parts) == 3:
        pass_token = status_parts[2]
        if not _DECIMAL_INT_RE.match(pass_token):
            raise ValueError(
                f"line {status_lineno}: current_pass must be a positive decimal integer, got {pass_token!r}"
            )
        current_pass = int(pass_token, 10)
        if current_pass < 1:
            raise ValueError(
                f"line {status_lineno}: current_pass must be >= 1, got {current_pass}"
            )

    block_entries = entries[1:]
    if not block_entries:
        raise ValueError("mapfile has no data blocks")

    blocks: list[tuple[int, int, str]] = []
    totals = {"+": 0, "?": 0, "*": 0, "/": 0, "-": 0}
    expected_pos = 0

    for lineno, parts in block_entries:
        if len(parts) != 3:
            raise ValueError(
                f"line {lineno}: data block line must have 3 fields, got {len(parts)}"
            )
        pos = _parse_nonneg_int(parts[0], "block position", lineno)
        size = _parse_nonneg_int(parts[1], "block size", lineno)
        status = parts[2]
        if size <= 0:
            raise ValueError(f"line {lineno}: block size must be positive, got {size}")
        if status not in BLOCK_STATUS_CHARS:
            raise ValueError(
                f"line {lineno}: invalid block status character {status!r}"
            )
        if pos < expected_pos:
            raise ValueError(
                f"line {lineno}: overlapping block at {pos:#x} (expected {expected_pos:#x})"
            )
        if pos > expected_pos:
            raise ValueError(
                f"line {lineno}: gap before block at {pos:#x} (expected {expected_pos:#x})"
            )
        blocks.append((pos, size, status))
        totals[status] += size
        expected_pos = pos + size

    return MapSummary(
        current_pos=current_pos,
        current_status=current_status,
        blocks=tuple(blocks),
        rescued=totals["+"],
        non_tried=totals["?"],
        non_trimmed=totals["*"],
        non_scraped=totals["/"],
        bad=totals["-"],
        finished=(current_status == "+"),
    )


def bad_ranges(summary: MapSummary) -> list[tuple[int, int]]:
    """Return ``(pos, size)`` tuples for all bad-sector (``-``) blocks."""
    return [(pos, size) for pos, size, status in summary.blocks if status == "-"]
