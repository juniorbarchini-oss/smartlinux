# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Read-only checks shared by every disk operation: what a disk is, and whether something uses it.

Nothing in this module can change a disk.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Callable, Optional

# Only whole physical disks. Partitions, device-mapper, loop, RAID-controller passthrough
# ("/dev/bus/0") and anything else are refused. \Z: a trailing newline must NOT match.
DEVICE_RE = re.compile(r"^/dev/(sd[a-z]{1,2}|vd[a-z]{1,2}|hd[a-z]|nvme\d+n\d+|mmcblk\d+)\Z")
# lsblk node types that mean "something is stacked on this disk and active".
STACKED_TYPES = ("lvm", "crypt", "dm", "mpath", "md")


class DiskError(RuntimeError):
    pass


@dataclass(frozen=True)
class Layout:
    device_path: str
    node_type: str
    size_bytes: int
    lines: tuple  # human readable tree of what is on the disk
    mountpoints: tuple  # every mountpoint found on the disk or anything on it (incl. [SWAP])
    stacked: tuple  # active lvm/crypt/md/... devices on top of it
    serial: str = ""
    model: str = ""
    active_members: tuple = ()  # active btrfs / zfs pools this disk belongs to (not visible as mounts)

    def identity(self) -> tuple:
        return (self.size_bytes, self.serial, self.model)


_COLUMNS = "NAME,PATH,TYPE,SIZE,FSTYPE,LABEL,UUID,SERIAL,MODEL"


def _run_lsblk(device_path: str) -> dict:
    last = None
    for mp_col in ("MOUNTPOINTS", "MOUNTPOINT"):  # older util-linux only has MOUNTPOINT
        try:
            res = subprocess.run(
                ["lsblk", "-J", "-b", "-o", f"{_COLUMNS},{mp_col}", device_path],
                capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise DiskError(f"lsblk timed out describing {device_path}") from exc
        if res.returncode == 0 and res.stdout.strip():
            try:
                return json.loads(res.stdout)
            except ValueError as exc:
                raise DiskError(f"lsblk printed invalid JSON for {device_path}") from exc
        last = res.stderr.strip()
    raise DiskError(f"lsblk could not describe {device_path}: {last}")


def _mounts(node: dict) -> list:
    values = node.get("mountpoints")
    if values is None:
        values = [node.get("mountpoint")]
    return [m for m in values if m]


def inspect(device_path: str, lsblk: Callable[[str], dict] = _run_lsblk,
            sys_exists: Callable[[str], bool] = os.path.exists) -> Layout:
    """Describe what is on `device_path` (read-only)."""
    data = lsblk(device_path)
    nodes = data.get("blockdevices") or []
    if len(nodes) != 1:
        raise DiskError(f"expected exactly one block device for {device_path}")
    root = nodes[0]
    lines, mounts, stacked, members = [], [], [], []

    def walk(node: dict, depth: int) -> None:
        mp = _mounts(node)
        mounts.extend(mp)
        ntype = str(node.get("type", ""))
        if depth and (ntype in STACKED_TYPES or ntype.startswith("raid")):
            stacked.append(node.get("path") or node.get("name"))
        fstype, uuid, label = node.get("fstype"), node.get("uuid"), node.get("label")
        # A multi-device btrfs / a ZFS pool does not show up as a mount of every member disk.
        if fstype == "btrfs" and uuid and sys_exists(f"/sys/fs/btrfs/{uuid}"):
            members.append(f"btrfs filesystem {uuid} (active)")
        if fstype == "zfs_member" and label and sys_exists(f"/proc/spl/kstat/zfs/{label}"):
            members.append(f"zfs pool {label} (imported)")
        bits = [node.get("path") or node.get("name", "?"), f"({node.get('type', '?')})"]
        if node.get("size"):
            bits.append(f"{int(node['size']) / 1e9:.1f} GB")
        if fstype:
            bits.append(str(fstype))
        if label:
            bits.append(f"label={label}")
        if mp:
            bits.append("mounted at " + ", ".join(mp))
        lines.append("  " * depth + " ".join(bits))
        for child in node.get("children") or []:
            walk(child, depth + 1)

    walk(root, 0)
    return Layout(
        device_path=device_path,
        node_type=str(root.get("type", "")),
        size_bytes=int(root.get("size") or 0),
        lines=tuple(lines),
        mountpoints=tuple(mounts),
        stacked=tuple(stacked),
        serial=str(root.get("serial") or "").strip(),
        model=str(root.get("model") or "").strip(),
        active_members=tuple(members),
    )


def refusal_reasons(device_path: str, layout: Optional[Layout]) -> list:
    """Why this disk must NOT be written. Empty list = allowed. The user fixes these by hand."""
    reasons = []
    if not DEVICE_RE.match(device_path or ""):
        reasons.append(f"{device_path!r} is not a whole physical disk (partitions, mapper, loop and controller slots are refused)")
    if layout is None:
        reasons.append("could not read the disk layout")
        return reasons
    if layout.node_type != "disk":
        reasons.append(f"{layout.device_path} is a '{layout.node_type}', not a disk")
    if layout.size_bytes <= 0:
        reasons.append("disk size is unknown")
    for mp in layout.mountpoints:
        reasons.append(f"in use: mounted at {mp}")
    for dev in layout.stacked:
        reasons.append(f"in use: active device {dev} is built on this disk")
    for member in layout.active_members:
        reasons.append(f"in use: member of {member}")
    return reasons


def with_sudo(argv: list) -> list:
    """`sudo -n`: never prompts; it only works after the user authenticated (see sudo_ready)."""
    return argv if os.geteuid() == 0 else ["sudo", "-n", *argv]


def sudo_ready(runner: Callable = subprocess.run) -> bool:
    """True when sudo will not ask for a password (the user typed it in the real terminal first)."""
    if os.geteuid() == 0:
        return True
    return runner(["sudo", "-n", "true"], capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0


def _tail(log_path: str, size: int = 4096) -> str:
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _lines(tail: str) -> list:
    return [p.strip() for p in re.split(r"[\r\n\b]+", tail) if p.strip()]


def last_log_line(log_path: str) -> str:
    parts = _lines(_tail(log_path))
    return parts[-1] if parts else ""


def wipe_running(device_path: str, state_dir: str = os.path.expanduser("~/.local/share/smartlinux/wipe"),
                 proc_root: str = "/proc") -> bool:
    """True while a zero fill started by smartlinux-tui is writing to this disk."""
    try:
        with open(os.path.join(state_dir, os.path.basename(device_path) + ".json"), encoding="utf-8") as fh:
            pid = int(json.load(fh)["pid"])
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
            args = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    names = [os.path.basename(a) for a in args]
    return ("badblocks" in names and device_path in args) or ("dd" in names and f"of={device_path}" in args)


# ---------------------------------------------------------------- before/after report

_WATCH = ("Reallocated_Sector_Ct", "Current_Pending_Sector", "Offline_Uncorrectable", "Reported_Uncorrect",
          "Reallocated_Event_Count", "UDMA_CRC_Error_Count",
          "Critical Warning", "Media and Data Integrity Errors", "Available Spare")  # last 3: NVMe


def _num(raw) -> Optional[int]:
    m = re.match(r"\s*(\d+)", str(raw))
    return int(m.group(1)) if m else None


def summarize(before, after) -> list:
    """Lines comparing the sector-health attributes of two DiskInfo readings (before / after)."""
    def table(disk):
        return {a.name: _num(a.raw) for a in (getattr(disk, "attributes", None) or [])}

    lines = []
    sb, sa = getattr(before, "serial", "N/A"), getattr(after, "serial", "N/A")
    if "N/A" not in (sb, sa) and sb != sa:
        lines.append(f"WARNING: serial changed ({sb} -> {sa}); these are not the same disk")
    b, a = table(before), table(after)
    for name in _WATCH:
        if name in b or name in a:
            lines.append(f"{name}: {b.get(name, '-')} -> {a.get(name, '-')}")
    lines.append(f"Health: {before.health_status.label} -> {after.health_status.label}")
    return lines
