# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Disk usability verdict from before/after SMART readings, scan state, and rescue map."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Optional

from smartlinux.core.models import DiskInfo, HealthStatus
from smartlinux.engine.mapfile import MapSummary

DEFAULT_CHUNK_BYTES = 1024 * 1024  # Matches ScanOptions.chunk_bytes (1 MiB).

# Attribute names matched case-insensitively (SmartParser reuses ATA IDs for NVMe).
_REALLOCATED_NAMES = ("Reallocated_Sector_Ct", "Grown Defect List")
_PENDING_NAMES = ("Current_Pending_Sector",)
_UNCORRECTABLE_NAMES = (
    "Offline_Uncorrectable",
    "Reported_Uncorrect",
    "Read Errors Uncorrected",
    "Write Errors Uncorrected",
    "Verify Errors Uncorrected",
)
_MEDIA_ERROR_NAMES = ("Media and Data Integrity Errors",)

_RESCUE_FIRST_NAMES = _PENDING_NAMES + _UNCORRECTABLE_NAMES + _MEDIA_ERROR_NAMES
_WATCH_GROWTH_NAMES = _REALLOCATED_NAMES + _RESCUE_FIRST_NAMES

_NUM_RE = re.compile(r"\s*([\d,]+)")


@dataclass(frozen=True)
class Verdict:
    level: str  # "failing" | "rescue_first" | "unknown" | "watch" | "usable"
    headline: str
    reasons: tuple[str, ...] = ()


def _parse_int(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    match = _NUM_RE.match(str(raw))
    if not match:
        return None
    digits = match.group(1).replace(",", "")
    return int(digits) if digits else None


def _attr_table(disk: Optional[DiskInfo]) -> dict[str, int]:
    """Map lower-cased attribute name -> parsed integer raw value."""
    if disk is None:
        return {}
    table: dict[str, int] = {}
    for attr in getattr(disk, "attributes", None) or ():
        value = _parse_int(getattr(attr, "raw", None))
        if value is not None:
            table[attr.name.lower()] = value
    return table


def _serial(disk: Optional[DiskInfo]) -> str:
    if disk is None:
        return ""
    value = str(getattr(disk, "serial", "") or "").strip()
    return "" if value.upper() == "N/A" else value


def _health(disk: Optional[DiskInfo]) -> HealthStatus:
    if disk is None:
        return HealthStatus.UNKNOWN
    return getattr(disk, "health_status", HealthStatus.UNKNOWN)


def should_rescue_first(disk: Optional[DiskInfo]) -> bool:
    """Return True if SMART shows immediate data-loss risk before doing a full scan."""
    if disk is None:
        return False
    if _health(disk) == HealthStatus.FAILED:
        return True
    vendor_media = getattr(disk, "vendor_media_errors", None)
    if vendor_media is not None and vendor_media > 0:
        return True
    table = _attr_table(disk)
    return any(table.get(name.lower(), 0) > 0 for name in _RESCUE_FIRST_NAMES)


def _rescue_reasons(disk: Optional[DiskInfo], tag: str) -> list[str]:
    if disk is None:
        return []
    found: list[str] = []
    if _health(disk) == HealthStatus.FAILED:
        found.append(f"SMART health FAILED ({tag})")
    vendor_media = getattr(disk, "vendor_media_errors", None)
    if vendor_media is not None and vendor_media > 0:
        found.append(f"vendor media errors = {vendor_media} ({tag})")
    table = _attr_table(disk)
    for name in _RESCUE_FIRST_NAMES:
        val = table.get(name.lower())
        if val is not None and val > 0:
            found.append(f"{name} = {val} ({tag})")
    return found


def evaluate(
    before: Optional[DiskInfo],
    after: Optional[DiskInfo],
    scan: Optional[dict[str, Any]] = None,
    rescue: Optional[MapSummary] = None,
) -> Verdict:
    """Combine SMART readings, surface scan state, and rescue map into a Verdict.

    Precedence (first match wins):
    0. Serial changed between before and after -> ``unknown``
    1. ``failing``: health FAILED or watched error counters grew
    2. ``rescue_first``: ``should_rescue_first``, any bad block/sector, or ``stopped_errors``
    3. ``unknown``: missing SMART reading or scan not ``completed`` (or rescue unfinished)
    4. ``watch``: reallocated > 0 unchanged, or slow chunks > 0.1% of chunks read
    5. ``usable``: everything else (never returned when data is missing)
    """
    # 0. Serial identity check wins over every other rule.
    sb, sa = _serial(before), _serial(after)
    if sb and sa and sb != sa:
        return Verdict(
            level="unknown",
            headline="Serial number changed between readings",
            reasons=(f"before serial {sb} != after serial {sa}",),
        )

    # 1. failing
    failing: list[str] = []
    if _health(before) == HealthStatus.FAILED:
        failing.append("SMART health FAILED before")
    if _health(after) == HealthStatus.FAILED:
        failing.append("SMART health FAILED after")

    if before is not None and after is not None:
        tb, ta = _attr_table(before), _attr_table(after)
        for name in _WATCH_GROWTH_NAMES:
            key = name.lower()
            if key in tb and key in ta and ta[key] > tb[key]:
                failing.append(f"{name} grew from {tb[key]} to {ta[key]}")
        vb = getattr(before, "vendor_media_errors", None)
        va = getattr(after, "vendor_media_errors", None)
        if vb is not None and va is not None and va > vb:
            failing.append(f"vendor media errors grew from {vb} to {va}")

    if failing:
        return Verdict(
            level="failing",
            headline="Disk is failing",
            reasons=tuple(failing),
        )

    # 2. rescue_first
    rescue_reasons: list[str] = []
    rescue_reasons.extend(_rescue_reasons(before, "before"))
    for reason in _rescue_reasons(after, "after"):
        if reason.replace(" (after)", " (before)") not in rescue_reasons:
            rescue_reasons.append(reason)

    if isinstance(scan, dict):
        bad_blocks = scan.get("bad_blocks") or []
        if bad_blocks:
            rescue_reasons.append(f"scan found {len(bad_blocks)} bad block(s)")
        if scan.get("status") == "stopped_errors":
            rescue_reasons.append("scan stopped at the bad-block error limit")

    if rescue is not None:
        if rescue.bad > 0:
            rescue_reasons.append(f"rescue map contains {rescue.bad} bad byte(s)")
        if rescue.non_trimmed > 0:
            rescue_reasons.append(f"rescue map contains {rescue.non_trimmed} non-trimmed byte(s)")
        if rescue.non_scraped > 0:
            rescue_reasons.append(f"rescue map contains {rescue.non_scraped} non-scraped byte(s)")

    if rescue_reasons:
        headline = "Rescue data before trusting or reusing this disk"
        if rescue is not None and rescue.finished:
            headline = "The rescue ended; do not trust or reuse this disk without checking it"
        return Verdict(
            level="rescue_first",
            headline=headline,
            reasons=tuple(rescue_reasons),
        )

    # 3. unknown (missing data never yields usable)
    unknown: list[str] = []
    if before is None:
        unknown.append("missing SMART reading before")
    elif _health(before) == HealthStatus.UNKNOWN:
        unknown.append("SMART health status unknown before")
    if after is None:
        unknown.append("missing SMART reading after")
    elif _health(after) == HealthStatus.UNKNOWN:
        unknown.append("SMART health status unknown after")

    # A rescue that copied every byte has read the whole disk, just like a scan.
    full_rescue = rescue is not None and rescue.finished and rescue.rescued > 0 and not (
        rescue.non_tried or rescue.non_trimmed or rescue.non_scraped or rescue.bad)
    if not isinstance(scan, dict):
        if not full_rescue:
            unknown.append("no surface scan result")
    else:
        status = scan.get("status")
        if status != "completed":
            unknown.append(f"scan status is {status!r} (not completed)")
        elif (scan.get("size_bytes") or 0) > 0 and (scan.get("bytes_read") or 0) == 0:
            unknown.append("scan reported zero bytes read")

    if rescue is not None and not rescue.finished:
        unknown.append("rescue map is not finished")

    if unknown:
        read_all = full_rescue or (isinstance(scan, dict) and scan.get("status") == "completed")
        only_smart = read_all and all("SMART" in reason for reason in unknown)
        return Verdict(
            level="unknown",
            headline=("The whole disk could be read, but it gives no SMART health data" if only_smart
                      else "Disk state is unknown"),
            reasons=tuple(unknown),
        )

    # 4. watch
    watch: list[str] = []
    tb, ta = _attr_table(before), _attr_table(after)
    for name in _REALLOCATED_NAMES:
        key = name.lower()
        val = ta.get(key) if key in ta else tb.get(key)
        if val is not None and val > 0:
            watch.append(f"{name} = {val} (unchanged)")

    for when, disk in (("before", before), ("after", after)):
        if _health(disk) == HealthStatus.WARNING:
            watch.append(f"SMART health is WARNING ({when}): {disk.health_summary}")

    scan = scan or {}
    slow_count = scan.get("slow_count")
    if slow_count is None:
        slow_count = len(scan.get("slow_ranges") or [])
    bytes_read = int(scan.get("bytes_read") or 0)
    chunk_bytes = int(scan.get("chunk_bytes") or DEFAULT_CHUNK_BYTES)
    if chunk_bytes <= 0:
        chunk_bytes = DEFAULT_CHUNK_BYTES
    chunks_read = int(scan.get("chunks_read") or math.ceil(bytes_read / chunk_bytes))
    if slow_count > 0 and (chunks_read == 0 or slow_count * 1000 > chunks_read):
        if chunks_read > 0:
            pct = (slow_count / chunks_read) * 100.0
            watch.append(f"{slow_count} slow chunk(s) out of {chunks_read} ({pct:.2f}%)")
        else:
            watch.append(f"{slow_count} slow chunk(s) recorded")

    if watch:
        return Verdict(
            level="watch",
            headline="Disk is usable with warnings; watch closely",
            reasons=tuple(watch),
        )

    # 5. usable
    return Verdict(
        level="usable",
        headline="Disk appears usable",
        reasons=("SMART passed with no error growth and surface scan completed cleanly",),
    )
