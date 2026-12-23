# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Tests for smartlinux.engine.mapfile."""

import pytest

from smartlinux.engine import mapfile


SAMPLE_3_FIELD = """\
# Mapfile. Created by GNU ddrescue version 1.27
# Command line: ddrescue -d -n /dev/sdb /mnt/backup/sdb.img /mnt/backup/sdb.map
# Start time:   2026-12-22 10:00:00
# current_pos  current_status  current_pass
0x00003000     ?               1
#      pos        size  status
0x00000000  0x00001000  +
0x00001000  0x00000200  -
0x00001200  0x00000E00  /
0x00002000  0x00001000  *
0x00003000  0x00002000  ?
"""

SAMPLE_2_FIELD = """\
# Older ddrescue format (no current_pass column)
0x00002000  +
0x00000000  0x00001000  +
0x00001000  0x00001000  -
"""


def test_parse_three_field_status_and_totals():
    summary = mapfile.parse(SAMPLE_3_FIELD)
    assert summary.current_pos == 0x3000
    assert summary.current_status == "?"
    assert summary.finished is False
    assert summary.rescued == 0x1000
    assert summary.bad == 0x0200
    assert summary.non_scraped == 0x0E00
    assert summary.non_trimmed == 0x1000
    assert summary.non_tried == 0x2000
    assert len(summary.blocks) == 5
    assert summary.blocks[0] == (0x0, 0x1000, "+")
    assert summary.blocks[1] == (0x1000, 0x200, "-")


def test_parse_two_field_status_finished():
    summary = mapfile.parse(SAMPLE_2_FIELD)
    assert summary.current_pos == 0x2000
    assert summary.current_status == "+"
    assert summary.finished is True
    assert summary.rescued == 0x1000
    assert summary.bad == 0x1000
    assert summary.non_tried == 0
    assert summary.non_trimmed == 0
    assert summary.non_scraped == 0


def test_parse_decimal_and_inline_comments():
    text = """\
0 + 1  # finished
0 512 +  # first sector
512 1024 -
1536 512 +
"""
    summary = mapfile.parse(text)
    assert summary.finished is True
    assert summary.rescued == 1024
    assert summary.bad == 1024
    assert mapfile.bad_ranges(summary) == [(512, 1024)]


def test_parse_accepts_sweep_status_char_on_status_line():
    text = "0x0 % 1\n0x0 0x1000 ?\n"
    summary = mapfile.parse(text)
    assert summary.current_status == "%"
    assert summary.finished is False


def test_parse_accepts_fill_and_generate_status_lines():
    for status in ("F", "G"):
        summary = mapfile.parse(f"0x0 {status} 1\n0x0 0x1000 +\n")
        assert summary.current_status == status
        assert summary.finished is False


def test_bad_ranges_lists_only_minus_blocks():
    text = """\
0x0 + 1
0x0000 0x1000 +
0x1000 0x0200 -
0x1200 0x0E00 +
0x2000 0x0400 -
0x2400 0x0C00 *
"""
    summary = mapfile.parse(text)
    assert mapfile.bad_ranges(summary) == [(0x1000, 0x0200), (0x2000, 0x0400)]


def test_bad_ranges_empty_when_no_bad_blocks():
    summary = mapfile.parse("0x0 + 1\n0x0 0x1000 +\n")
    assert mapfile.bad_ranges(summary) == []


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n# comment only\n",
        "0x0 + 1\n",  # no data blocks
        "0x0 + 1 99\n0x0 0x1000 +\n",  # 4-field status line
        "0x0\n0x0 0x1000 +\n",  # 1-field status line
        "0x0 X 1\n0x0 0x1000 +\n",  # invalid status char
        "0x0 + 0\n0x0 0x1000 +\n",  # pass must be >= 1
        "0x0 + abc\n0x0 0x1000 +\n",  # non-numeric pass
        "0x0 + 0x1\n0x0 0x1000 +\n",  # pass must be decimal per manual
        "-1 + 1\n0x0 0x1000 +\n",  # negative pos
        "0x0 + 1\n0x0 0x1000\n",  # 2-field block line
        "0x0 + 1\n0x0 0x1000 + extra\n",  # 4-field block line
        "0x0 + 1\n0x0 0x1000 F\n",  # F is status-line only, not valid for blocks
        "0x0 + 1\n0x0 0x1000 %\n",  # % is status-line only, not valid for blocks
        "0x0 + 1\n0x0 0x0 +\n",  # zero-size block
        "0x0 + 1\n0x0 0x1000 +\n0x0800 0x1000 +\n",  # overlapping blocks
        "0x0 + 1\n0x0 0x1000 +\n0x2000 0x1000 +\n",  # gap between blocks
        "0x0 + 1\n0x1000 0x1000 +\n",  # gap before first block (does not start at 0)
        "0x0 + 1\n0x1000 0x1000 +\n0x0 0x1000 +\n",  # out of order
        "0x0 + 1\n0x0 1_000 +\n",  # Python underscore int syntax rejected
    ],
)
def test_parse_rejects_malformed_overlapping_or_gapped(text):
    with pytest.raises(ValueError):
        mapfile.parse(text)
