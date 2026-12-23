# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Read-only surface scan: read the whole disk, time every chunk and record what cannot be read.

Nothing here can write to the disk: it is opened O_RDONLY. A sick disk suffers from being read too,
so the scan gives up at `max_bad_blocks` and leaves the job to a rescue copy.
"""

from __future__ import annotations

import errno
import mmap
import os
import stat
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

from smartlinux.engine.jobs import DiskIdentity
from smartlinux.engine.guards import DEVICE_RE

UNREAD, OK, SLOW, BAD = 0, 1, 2, 3
MAX_SLOW_RANGES = 1000
STATUSES = ("running", "paused", "completed", "stopped_errors", "cancelled", "device_lost", "error")

# What the block layer returns for a sector the drive could not deliver. ENODATA is the kernel's
# "critical medium error"; with direct I/O it reaches us as is instead of as EIO.
MEDIA_ERRNOS = frozenset({errno.EIO, errno.ENODATA, errno.EILSEQ, errno.EREMOTEIO, errno.ETIMEDOUT})
LOST_ERRNOS = frozenset({errno.ENXIO, errno.ENODEV, errno.ENOMEDIUM, errno.ENOLINK, errno.ESHUTDOWN})


@dataclass(frozen=True)
class ScanOptions:
    chunk_bytes: int = 2**20
    sector_bytes: int = 4096
    slow_ms: float = 500
    max_bad_blocks: int = 100
    zones: int = 1000
    checkpoint_seconds: float = 5

    def __post_init__(self):
        if self.sector_bytes <= 0 or self.chunk_bytes < self.sector_bytes or self.chunk_bytes % self.sector_bytes:
            raise ValueError("chunk_bytes must be a multiple of sector_bytes")
        if self.max_bad_blocks < 1 or self.zones < 1:
            raise ValueError("max_bad_blocks and zones must be at least 1")


@dataclass
class ScanState:
    size_bytes: int
    offset: int = 0  # everything before it has been examined
    bad_blocks: list = field(default_factory=list)  # byte offset of each unreadable sector_bytes block
    slow_ranges: list = field(default_factory=list)  # [offset, ms], first MAX_SLOW_RANGES only
    slow_count: int = 0
    chunks_read: int = 0
    zones: list = field(default_factory=list)
    bytes_read: int = 0
    elapsed: float = 0.0  # active time: pauses are not counted
    status: str = "running"
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ScanState":
        try:
            state = cls(**data)
            valid = (0 <= state.offset <= state.size_bytes and state.size_bytes > 0
                     and state.status in STATUSES
                     and all(isinstance(v, list) for v in (state.bad_blocks, state.slow_ranges, state.zones))
                     and all(z in (UNREAD, OK, SLOW, BAD) for z in state.zones))
        except TypeError as exc:
            raise ValueError("corrupt scan checkpoint") from exc
        if not valid:
            raise ValueError("corrupt scan checkpoint")
        return state


class _Stop(Exception):
    def __init__(self, status: str, error: str = ""):
        super().__init__(status)
        self.status, self.error = status, error


def _mark(state: ScanState, start: int, end: int, value: int) -> None:
    count = len(state.zones)
    for z in range(start * count // state.size_bytes, (end - 1) * count // state.size_bytes + 1):
        state.zones[z] = max(state.zones[z], value)


def _read_range(read_at, start: int, end: int) -> bool:
    """True if [start, end) was read, False on a media error. Anything else ends the scan."""
    pos = start
    while pos < end:
        try:
            got = len(read_at(pos, end - pos))
        except OSError as exc:
            if exc.errno in MEDIA_ERRNOS:
                return False
            raise _Stop("device_lost" if exc.errno in LOST_ERRNOS else "error", str(exc)) from exc
        if got == 0:
            raise _Stop("device_lost", f"the disk returned no data at byte {pos}")
        pos += got
    return True


def run_scan(read_at: Callable[[int, int], bytes], state: ScanState, options: ScanOptions,
             checkpoint: Callable[[ScanState], None], should_stop: Callable[[], bool],
             wait_if_paused: Callable[[], None], clock: Callable[[], float] = time.monotonic) -> ScanState:
    """Scan from state.offset to the end. `checkpoint` is called periodically and on every way out."""
    if state.size_bytes <= 0:
        raise ValueError("disk size is unknown")
    if not state.zones and state.offset == 0:
        state.zones = [UNREAD] * min(options.zones, state.size_bytes)
    _check_consistent(state, options)
    state.status, state.error = "running", ""
    last_checkpoint = active_since = clock()

    def tick() -> None:
        nonlocal last_checkpoint, active_since
        now = clock()
        state.elapsed += now - active_since
        active_since = now
        if now - last_checkpoint >= options.checkpoint_seconds:
            checkpoint(state)
            last_checkpoint = now

    warm = False  # the first read may include spin-up time: do not call it slow
    try:
        while state.offset < state.size_bytes:
            if len(state.bad_blocks) >= options.max_bad_blocks:
                raise _Stop("stopped_errors", f"stopped after {len(state.bad_blocks)} unreadable blocks")
            before_pause = clock()
            wait_if_paused()
            active_since = started = clock()
            if started - before_pause > 1:
                warm = False
            if should_stop():
                raise _Stop("cancelled")
            start = state.offset
            end = min(start + options.chunk_bytes, state.size_bytes)
            if _read_range(read_at, start, end):
                ms = (clock() - started) * 1000
                slow = warm and ms >= options.slow_ms
                if slow:
                    state.slow_count += 1
                    if len(state.slow_ranges) < MAX_SLOW_RANGES:
                        state.slow_ranges.append([start, round(ms, 1)])
                _mark(state, start, end, SLOW if slow else OK)
                state.bytes_read += end - start
                state.offset = end
            else:
                _scan_pieces(read_at, state, options, end, should_stop, tick)
            state.chunks_read += 1
            warm = True
            tick()
        state.status = "completed"
    except _Stop as stop:
        state.elapsed += clock() - active_since
        state.status, state.error = stop.status, stop.error
    checkpoint(state)
    return state


def _check_consistent(state: ScanState, options: ScanOptions) -> None:
    """A checkpoint that claims more than its own evidence must not end up as a clean disk."""
    bad = state.bad_blocks
    missing = sum(min(options.sector_bytes, state.size_bytes - b) for b in bad)
    examined = (state.offset - 1) * len(state.zones) // state.size_bytes + 1 if state.offset else 0
    if (state.offset != state.bytes_read + missing or not state.zones
            or any(not 0 <= b < state.offset for b in bad) or len(set(bad)) != len(bad)
            or UNREAD in state.zones[:examined] or any(state.zones[examined:])):
        raise ValueError("corrupt scan checkpoint")


def _scan_pieces(read_at, state: ScanState, options: ScanOptions, end: int, should_stop, tick) -> None:
    """Re-read a failed chunk piece by piece. Progress is kept per piece: on a sick disk each one
    can take many seconds, so cancelling and checkpoints must not wait for the whole chunk."""
    while state.offset < end and len(state.bad_blocks) < options.max_bad_blocks:
        if should_stop():
            raise _Stop("cancelled")
        pos = state.offset
        piece_end = min(pos + options.sector_bytes, end)
        readable = _read_range(read_at, pos, piece_end)
        _mark(state, pos, piece_end, OK if readable else BAD)
        state.offset = piece_end
        if readable:
            state.bytes_read += piece_end - pos
        else:
            state.bad_blocks.append(pos)
        tick()


def _still_there(fd: int, device_path: str, sys_root: str = "/sys/dev/block") -> bool:
    """An unplugged disk usually answers EIO, just like a bad sector. Ask sysfs which one it was."""
    info = os.fstat(fd)
    if not stat.S_ISBLK(info.st_mode):
        return True
    try:
        if os.stat(device_path).st_rdev != info.st_rdev:
            return False
        node = os.path.join(sys_root, f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}")
        with open(os.path.join(node, "size"), encoding="ascii") as fh:
            if int(fh.read()) == 0:
                return False
    except (OSError, ValueError):
        return False
    try:
        with open(os.path.join(node, "device", "state"), encoding="ascii") as fh:
            return fh.read().strip() not in ("offline", "transport-offline", "deleted", "cancel", "dead")
    except OSError:
        return True  # not every driver has a state file


def open_reader(device_path: str, max_length: int = 2**20, *,
                expected: Optional[DiskIdentity] = None,
                identify: Optional[Callable[[str], DiskIdentity]] = None,
                still_there: Callable[[int, str], bool] = _still_there, allow_file: bool = False) -> tuple:
    """(read_at, close). Direct I/O, so the timing and the errors come from the disk, not from RAM.

    `expected` and `identify` go together: the disk is identified again AFTER opening it, so another
    disk that took the same /dev name in between is refused. `allow_file` is only for tests."""
    if (expected is None) != (identify is None):
        raise ValueError("expected and identify go together")
    if not allow_file and not DEVICE_RE.match(device_path):
        raise ValueError(f"{device_path!r} is not a whole physical disk")
    flags = os.O_RDONLY | os.O_CLOEXEC
    try:
        fd, direct = os.open(device_path, flags | os.O_DIRECT), True
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
        fd, direct = os.open(device_path, flags), False
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    try:
        if not allow_file and not stat.S_ISBLK(os.fstat(fd).st_mode):
            raise ValueError(f"{device_path!r} is not a block device")
        if expected is not None and (
                identify(device_path) != expected or os.lseek(fd, 0, os.SEEK_END) != expected.size_bytes
                or not still_there(fd, device_path)):
            raise OSError(errno.ENODEV, "this is not the disk that was selected", device_path)
    except BaseException:
        os.close(fd)
        raise
    page = mmap.PAGESIZE
    buffer = mmap.mmap(-1, (max_length + page - 1) // page * page)

    def read_at(offset: int, length: int) -> bytes:
        if not 0 < length <= max_length:
            raise ValueError("invalid read length")
        # Disk lengths are already whole sectors: rounding those up would read a neighbour and could
        # blame it on this block. Only the odd tail of a regular file needs rounding for direct I/O.
        ask = min(len(buffer), (length + 4095) // 4096 * 4096) if direct and length % 512 else length
        with memoryview(buffer) as whole, whole[:ask] as view:
            try:
                got = os.preadv(fd, [view], offset)
            except OSError as exc:
                if exc.errno in MEDIA_ERRNOS and not still_there(fd, device_path):
                    raise OSError(errno.ENODEV, "the disk disappeared", device_path) from exc
                raise
            data = bytes(view[:min(got, length)])
        if not direct:
            os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
        return data

    def close() -> None:
        os.close(fd)
        buffer.close()

    return read_at, close
