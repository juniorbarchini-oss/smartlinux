# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Tests for smartlinux.engine.verdict."""

import pytest

from smartlinux.core.models import DiskInfo, HealthStatus, SmartAttribute
from smartlinux.engine.mapfile import MapSummary
from smartlinux.engine import verdict


MIB = 1024 * 1024


def _disk(
    serial="ABC123",
    health=HealthStatus.HEALTHY,
    attrs=None,
    vendor_media_errors=None,
):
    smart_attrs = [
        SmartAttribute(id=i, name=name, current="100", worst="100", threshold="0", raw=str(raw), status="OK")
        for i, (name, raw) in enumerate((attrs or {}).items(), start=1)
    ]
    return DiskInfo(
        device_path="/dev/sdb",
        name="sdb",
        serial=serial,
        health_status=health,
        attributes=smart_attrs,
        vendor_media_errors=vendor_media_errors,
    )


def _clean_scan(bytes_read=1000 * MIB, slow_count=0, chunk_bytes=MIB, size_bytes=None):
    return {
        "status": "completed",
        "bytes_read": bytes_read,
        "size_bytes": bytes_read if size_bytes is None else size_bytes,
        "chunk_bytes": chunk_bytes,
        "bad_blocks": [],
        "slow_ranges": [],
        "slow_count": slow_count,
    }


def test_should_rescue_first_triggers():
    assert verdict.should_rescue_first(None) is False
    assert verdict.should_rescue_first(_disk(attrs={"Reallocated_Sector_Ct": 5})) is False
    assert verdict.should_rescue_first(_disk(attrs={"Current_Pending_Sector": 1})) is True
    assert verdict.should_rescue_first(_disk(attrs={"Offline_Uncorrectable": 1})) is True
    assert verdict.should_rescue_first(_disk(attrs={"Reported_Uncorrect": 2})) is True
    assert verdict.should_rescue_first(_disk(attrs={"Media and Data Integrity Errors": 1})) is True
    assert verdict.should_rescue_first(_disk(vendor_media_errors=1)) is True
    assert verdict.should_rescue_first(_disk(attrs={"Read Errors Uncorrected": "1,234"})) is True
    assert verdict.should_rescue_first(_disk(health=HealthStatus.FAILED)) is True


def test_serial_change_wins_over_everything_else():
    before = _disk(serial="SER1", health=HealthStatus.FAILED, attrs={"Current_Pending_Sector": 10})
    after = _disk(serial="SER2", health=HealthStatus.FAILED, attrs={"Current_Pending_Sector": 20})
    result = verdict.evaluate(before, after, scan={"status": "stopped_errors", "bad_blocks": [0]})
    assert result.level == "unknown"
    assert "serial" in result.headline.lower()


def test_failing_on_health_failed():
    d = _disk(health=HealthStatus.FAILED)
    result = verdict.evaluate(d, d, scan=_clean_scan())
    assert result.level == "failing"
    assert result.reasons


@pytest.mark.parametrize(
    "attr_name",
    [
        "Reallocated_Sector_Ct",
        "Current_Pending_Sector",
        "Offline_Uncorrectable",
        "Reported_Uncorrect",
        "Media and Data Integrity Errors",
        "Grown Defect List",
        "Read Errors Uncorrected",
        "Write Errors Uncorrected",
        "Verify Errors Uncorrected",
    ],
)
def test_failing_when_error_counter_grows(attr_name):
    before = _disk(attrs={attr_name: 1})
    after = _disk(attrs={attr_name: 2})
    result = verdict.evaluate(before, after, scan=_clean_scan())
    assert result.level == "failing"
    assert any(attr_name in r for r in result.reasons)


def test_failing_when_vendor_media_errors_grow():
    before = _disk(vendor_media_errors=0)
    after = _disk(vendor_media_errors=3)
    result = verdict.evaluate(before, after, scan=_clean_scan())
    assert result.level == "failing"


def test_rescue_first_on_should_rescue_first_unchanged():
    d = _disk(attrs={"Current_Pending_Sector": 2})
    result = verdict.evaluate(d, d, scan=_clean_scan())
    assert result.level == "rescue_first"


def test_rescue_first_on_bad_block_or_stopped_errors():
    d = _disk(attrs={"Reallocated_Sector_Ct": 0})
    scan_bad = _clean_scan()
    scan_bad["bad_blocks"] = [4096]
    assert verdict.evaluate(d, d, scan=scan_bad).level == "rescue_first"

    scan_stopped = {"status": "stopped_errors", "bad_blocks": [], "bytes_read": MIB}
    assert verdict.evaluate(d, d, scan=scan_stopped).level == "rescue_first"


def test_rescue_first_on_rescue_bad_bytes():
    d = _disk()
    rescue = MapSummary(
        current_pos=0,
        current_status="+",
        blocks=((0, 1024, "+"), (1024, 512, "-")),
        rescued=1024,
        non_tried=0,
        non_trimmed=0,
        non_scraped=0,
        bad=512,
        finished=True,
    )
    assert verdict.evaluate(d, d, scan=_clean_scan(), rescue=rescue).level == "rescue_first"


def test_unknown_on_missing_smart_or_incomplete_scan():
    d = _disk()
    assert verdict.evaluate(None, None, scan=_clean_scan()).level == "unknown"
    assert verdict.evaluate(d, None, scan=_clean_scan()).level == "unknown"
    assert verdict.evaluate(None, d, scan=_clean_scan()).level == "unknown"
    assert verdict.evaluate(d, d, scan=None).level == "unknown"
    assert verdict.evaluate(d, _disk(health=HealthStatus.UNKNOWN), scan=_clean_scan()).level == "unknown"

    for status in ("running", "paused", "cancelled", "device_lost", "error"):
        assert verdict.evaluate(d, d, scan={"status": status, "bad_blocks": []}).level == "unknown"


def test_watch_on_unchanged_reallocated():
    d = _disk(attrs={"Reallocated_Sector_Ct": 4})
    result = verdict.evaluate(d, d, scan=_clean_scan())
    assert result.level == "watch"
    assert any("Reallocated_Sector_Ct" in r for r in result.reasons)


def test_watch_on_slow_chunks_over_point_one_percent():
    d = _disk()
    # Exactly 0.1% (1 / 1000) is NOT over 0.1% -> usable.
    assert verdict.evaluate(d, d, scan=_clean_scan(bytes_read=1000 * MIB, slow_count=1)).level == "usable"
    # Over 0.1% (2 / 1000) -> watch.
    result = verdict.evaluate(d, d, scan=_clean_scan(bytes_read=1000 * MIB, slow_count=2))
    assert result.level == "watch"
    assert any("slow" in r.lower() for r in result.reasons)


def test_usable_when_all_clean():
    d = _disk(
        attrs={
            "Reallocated_Sector_Ct": 0,
            "Current_Pending_Sector": 0,
            "Offline_Uncorrectable": 0,
            "Reported_Uncorrect": 0,
        }
    )
    result = verdict.evaluate(d, d, scan=_clean_scan())
    assert result.level == "usable"


def test_smart_warning_is_never_plain_usable():
    disk = _disk(health=HealthStatus.WARNING)
    assert verdict.evaluate(disk, disk, _clean_scan()).level == "watch"


@pytest.mark.parametrize("non_tried,level", [(0, "usable"), (4096, "unknown")])
def test_full_rescue_counts_as_a_read_of_the_whole_disk(non_tried, level):
    summary = MapSummary(0, "+", (), MIB, non_tried, 0, 0, 0, True)
    assert verdict.evaluate(_disk(), _disk(), None, summary).level == level


def test_clean_surface_without_smart_says_so():
    found = verdict.evaluate(None, None, _clean_scan())
    assert found.level == "unknown" and "could be read" in found.headline
    assert "could be read" not in verdict.evaluate(None, None, {"status": "cancelled"}).headline
