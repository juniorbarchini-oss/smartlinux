# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
import copy
import errno
import json
import os

import pytest

from smartlinux.engine import scan
from smartlinux.engine.scan import ScanOptions, ScanState

K = 4096
OPTS = ScanOptions(chunk_bytes=4 * K, zones=10, checkpoint_seconds=5)


class Disk:
    """A fake disk: `fail` maps a 4 KiB block offset to an errno."""

    def __init__(self, size, fail=None, delay=None):
        self.size, self.fail, self.delay = size, fail or {}, delay or {}
        self.now, self.reads = 0.0, []

    def clock(self):
        return self.now

    def read_at(self, offset, length):
        self.reads.append((offset, length))
        self.now += self.delay.get(offset, 0.001)
        for block, code in self.fail.items():
            if block < offset + length and offset < block + K:
                raise OSError(code, os.strerror(code))
        return b"\0" * min(length, self.size - offset)


def run(disk, state=None, options=OPTS, should_stop=lambda: False, pause=lambda: None):
    saved = []
    state = state or ScanState(disk.size)
    out = scan.run_scan(disk.read_at, state, options, lambda s: saved.append(copy.deepcopy(s)),
                        should_stop, pause, disk.clock)
    assert saved and saved[-1] == out  # every way out leaves a final checkpoint
    return out


@pytest.mark.parametrize("size", [40 * K, 41 * K, 40 * K + 512, 100])
def test_clean_disk(size):
    out = run(Disk(size))
    assert out.status == "completed" and out.offset == out.bytes_read == size
    assert out.bad_blocks == [] and out.slow_count == 0
    if size >= 40 * K:
        assert out.zones == [scan.OK] * 10


@pytest.mark.parametrize("code", [errno.EIO, errno.ENODATA, errno.EILSEQ])
def test_only_the_failing_blocks_are_bad(code):
    out = run(Disk(40 * K, {5 * K: code, 7 * K: code}))
    assert out.status == "completed" and out.bad_blocks == [5 * K, 7 * K]
    assert out.bytes_read == 38 * K
    assert out.zones[1] == scan.BAD and out.zones[0] == out.zones[2] == scan.OK


def test_too_many_errors_stop_the_scan():
    out = run(Disk(40 * K, {b * K: errno.EIO for b in range(4, 40)}),
              options=ScanOptions(chunk_bytes=4 * K, zones=10, max_bad_blocks=3))
    assert out.status == "stopped_errors" and out.bad_blocks == [4 * K, 5 * K, 6 * K]
    assert out.offset == 7 * K


@pytest.mark.parametrize("code", [errno.ENXIO, errno.ENODEV, errno.ENOMEDIUM])
def test_lost_disk_is_never_clean(code):
    out = run(Disk(40 * K, {8 * K: code}))
    assert out.status == "device_lost" and out.offset == 8 * K and out.bad_blocks == []


def test_empty_read_before_the_end_is_a_lost_disk():
    disk = Disk(40 * K)
    out = run(disk, ScanState(80 * K), ScanOptions(chunk_bytes=4 * K, zones=10))
    assert out.status == "device_lost" and out.offset == 40 * K


def test_other_errors_are_reported_as_errors():
    out = run(Disk(40 * K, {0: errno.EACCES}))
    assert out.status == "error" and out.offset == 0 and out.error


def test_resume_keeps_findings_and_does_not_reread():
    first = run(Disk(40 * K, {5 * K: errno.EIO, 20 * K: errno.ENODEV}))
    assert first.status == "device_lost"
    state = ScanState.from_dict(json.loads(json.dumps(first.to_dict())))
    disk = Disk(40 * K)
    out = run(disk, state)
    assert out.status == "completed" and out.bad_blocks == [5 * K]
    assert min(o for o, _ in disk.reads) == first.offset
    assert out.bytes_read == 39 * K


def test_slow_chunk_but_not_the_spin_up():
    out = run(Disk(40 * K, delay={0: 9.0, 8 * K: 0.6}))
    assert out.slow_ranges == [[8 * K, 600.0]] and out.slow_count == 1
    assert out.zones[2] == scan.SLOW


def test_slow_list_is_capped_but_the_count_is_not(monkeypatch):
    monkeypatch.setattr(scan, "MAX_SLOW_RANGES", 2)
    out = run(Disk(40 * K, delay={b * K: 1.0 for b in range(0, 40, 4)}))
    assert len(out.slow_ranges) == 2 and out.slow_count == 9


def test_paused_time_is_not_elapsed_and_is_not_slow():
    disk = Disk(40 * K)
    pauses = iter([0, 0, 3600])

    def pause():
        disk.now += next(pauses, 0)

    out = run(disk, pause=pause)
    assert out.status == "completed" and out.elapsed < 1 and out.slow_count == 0


def test_cancel_between_chunks_and_inside_a_failed_chunk():
    disk = Disk(40 * K)
    out = run(disk, should_stop=lambda: len(disk.reads) >= 2)
    assert out.status == "cancelled" and out.offset == 8 * K
    sick = Disk(40 * K, {b * K: errno.EIO for b in range(4)})
    out = run(sick, should_stop=lambda: len(sick.reads) >= 3)
    assert out.status == "cancelled" and out.offset == 2 * K and out.bad_blocks == [0, K]


def test_short_reads_are_continued():
    disk = Disk(8 * K)
    whole = disk.read_at
    disk.read_at = lambda o, n: whole(o, min(n, K))
    assert run(disk).bytes_read == 8 * K


def test_periodic_checkpoints():
    saved = []
    disk = Disk(40 * K, delay={b * K: 2.0 for b in range(0, 40, 4)})
    scan.run_scan(disk.read_at, ScanState(40 * K), OPTS, lambda s: saved.append(s.offset),
                  lambda: False, lambda: None, disk.clock)
    assert saved == [12 * K, 24 * K, 36 * K, 40 * K]


@pytest.mark.parametrize("change", [{"offset": -1}, {"offset": 41 * K}, {"zones": [7]}, {"status": "?"},
                                    {"size_bytes": 0}, {"zones": None}, {"surprise": 1}, {"offset": "x"}])
def test_corrupt_checkpoint_is_refused(change):
    with pytest.raises(ValueError):
        ScanState.from_dict({**ScanState(40 * K).to_dict(), **change})


def test_bad_options_and_unknown_size():
    with pytest.raises(ValueError):
        ScanOptions(chunk_bytes=5000)
    with pytest.raises(ValueError):
        run(Disk(0))


def test_reader_on_a_real_file(tmp_path):
    data = os.urandom(3 * K + 700)
    path = tmp_path / "disk.img"
    path.write_bytes(data)
    before = path.stat().st_mtime_ns
    read_at, close = scan.open_reader(str(path), 4 * K, allow_file=True)
    try:
        assert read_at(0, 4 * K) == data
        assert read_at(K, 100) == data[K:K + 100]
        assert read_at(4 * K, K) == b""
        with pytest.raises(ValueError):
            read_at(0, 5 * K)
    finally:
        close()
    assert path.read_bytes() == data and path.stat().st_mtime_ns == before


@pytest.mark.parametrize("present,expected", [(True, errno.EIO), (False, errno.ENODEV)])
def test_reader_tells_a_bad_sector_from_an_unplugged_disk(tmp_path, monkeypatch, present, expected):
    path = tmp_path / "disk.img"
    path.write_bytes(b"x" * K)
    read_at, close = scan.open_reader(str(path), K, still_there=lambda fd, p: present, allow_file=True)

    def fail(*_a):
        raise OSError(errno.EIO, "boom")

    monkeypatch.setattr(scan.os, "preadv", fail)
    try:
        with pytest.raises(OSError) as info:
            read_at(0, K)
        assert info.value.errno == expected
    finally:
        close()


def test_reader_falls_back_when_direct_io_is_not_supported(tmp_path, monkeypatch):
    path = tmp_path / "disk.img"
    path.write_bytes(b"x" * 5000)
    real = os.open

    def fake(p, flags, *a, **k):
        if flags & os.O_DIRECT:
            raise OSError(errno.EINVAL, "no direct I/O")
        return real(p, flags, *a, **k)

    monkeypatch.setattr(scan.os, "open", fake)
    read_at, close = scan.open_reader(str(path), 2 * K, allow_file=True)
    try:
        assert read_at(0, 5000) == b"x" * 5000
    finally:
        close()


@pytest.mark.parametrize("change", [
    {"offset": 40 * K},                                             # claims the end, read nothing
    {"offset": 40 * K, "bytes_read": 40 * K},                       # no zone was marked
    {"offset": 8 * K, "bytes_read": 8 * K, "zones": [1] * 10},      # zones beyond the offset
    {"offset": 8 * K, "bytes_read": 7 * K, "zones": [1, 1] + [0] * 8},  # one block unaccounted for
    {"offset": 8 * K, "bytes_read": 7 * K, "bad_blocks": [9 * K], "zones": [1, 3] + [0] * 8},
])
def test_contradictory_checkpoint_never_reads_as_clean(change):
    state = ScanState.from_dict({**ScanState(40 * K).to_dict(), **change})
    disk = Disk(40 * K)
    with pytest.raises(ValueError):
        scan.run_scan(disk.read_at, state, OPTS, lambda s: None, lambda: False, lambda: None, disk.clock)
    assert disk.reads == []


def test_resume_at_the_error_limit_reads_nothing_until_it_is_raised():
    fail = {b * K: errno.EIO for b in (4, 5)}
    first = run(Disk(40 * K, fail), options=ScanOptions(chunk_bytes=4 * K, zones=10, max_bad_blocks=2))
    assert first.status == "stopped_errors" and first.offset == 6 * K
    disk = Disk(40 * K)
    again = run(disk, first, ScanOptions(chunk_bytes=4 * K, zones=10, max_bad_blocks=2))
    assert again.status == "stopped_errors" and disk.reads == []
    done = run(disk, again, ScanOptions(chunk_bytes=4 * K, zones=10, max_bad_blocks=50))
    assert done.status == "completed" and done.bad_blocks == [4 * K, 5 * K]


def test_checkpoints_continue_inside_a_failed_chunk():
    saved = []
    disk = Disk(4 * K, {b * K: errno.EIO for b in range(4)}, {b * K: 6.0 for b in range(4)})
    out = scan.run_scan(disk.read_at, ScanState(4 * K), OPTS, lambda s: saved.append((s.offset, s.elapsed)),
                        lambda: False, lambda: None, disk.clock)
    assert [o for o, _ in saved] == [K, 2 * K, 3 * K, 4 * K, 4 * K]
    assert out.elapsed == saved[-1][1] == 30.0


def test_reader_never_asks_for_a_neighbouring_sector(tmp_path, monkeypatch):
    path = tmp_path / "disk.img"
    path.write_bytes(b"x" * K)
    asked = []
    real = os.preadv
    monkeypatch.setattr(scan.os, "preadv", lambda fd, v, o: (asked.append(len(v[0])), real(fd, v, o))[1])
    read_at, close = scan.open_reader(str(path), K, allow_file=True, still_there=lambda *a: True)
    try:
        try:
            read_at(512, 512)
        except OSError:
            pass  # the filesystem under tmp_path may need 4 KiB alignment
    finally:
        close()
    assert asked == [512]


def test_reader_refuses_anything_but_a_whole_disk(tmp_path):
    for path in (str(tmp_path / "x.img"), "/dev/sda1", "/dev/mapper/x"):
        with pytest.raises(ValueError):
            scan.open_reader(path)


def test_reader_refuses_a_swapped_disk(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(b"x" * K)
    good = scan.DiskIdentity(K, "A", "M")

    def attempt(found, expected=good, there=True):
        _, close = scan.open_reader(str(path), K, expected=expected, identify=lambda p: found,
                                    still_there=lambda *a: there, allow_file=True)
        close()

    attempt(good)
    other_size = scan.DiskIdentity(2 * K, "A", "M")
    for args in ((scan.DiskIdentity(K, "B", "M"),), (other_size, other_size), (good, good, False)):
        with pytest.raises(OSError) as info:
            attempt(*args)
        assert info.value.errno == errno.ENODEV
    with pytest.raises(ValueError):
        scan.open_reader(str(path), K, expected=good, allow_file=True)
