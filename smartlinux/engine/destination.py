# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Safety checks for GNU ddrescue destination image and map paths."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from typing import Any, Callable, Optional

from smartlinux.engine.guards import DEVICE_RE

GIB = 1024**3
FAT32_MAX_BYTES = 4 * GIB - 1  # FAT32 cannot store a file of 4 GiB or larger.

NETWORK_FSTYPES = frozenset(
    ("nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "sshfs")
)
MEMORY_FSTYPES = frozenset(("tmpfs", "ramfs", "devtmpfs"))
VFAT_FSTYPES = frozenset(("vfat", "fat", "fat32", "msdos"))

_SUBVOL_SUFFIX_RE = re.compile(r"\[.*\]\Z")
_BTRFS_SYS_DIR = "/sys/fs/btrfs"


def _strip_subvol(source: str) -> str:
    return _SUBVOL_SUFFIX_RE.sub("", source).strip()


def _normalize_dev(path: str) -> str:
    if not path:
        return ""
    if not path.startswith("/"):
        return f"/dev/{path}"
    return os.path.normpath(path)


def _real_findmnt(path: str) -> Optional[dict]:
    """Return ``{"source", "target", "fstype", "uuid"}`` for the mount hosting ``path``."""
    try:
        res = subprocess.run(
            ["findmnt", "-J", "-T", path, "-o", "SOURCE,TARGET,FSTYPE,UUID"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return None
    filesystems = data.get("filesystems") or []
    if not filesystems or not isinstance(filesystems[0], dict):
        return None
    return filesystems[0]


def _collect_lsblk_nodes(nodes: list[dict], paths: set[str], btrfs_uuids: set[str]) -> None:
    for node in nodes:
        if not isinstance(node, dict):
            continue
        dev_path = node.get("path") or node.get("name")
        if dev_path:
            paths.add(_normalize_dev(str(dev_path)))
        if str(node.get("fstype") or "").lower() == "btrfs" and node.get("uuid"):
            btrfs_uuids.add(str(node["uuid"]))
        children = node.get("children") or []
        if isinstance(children, list):
            _collect_lsblk_nodes(children, paths, btrfs_uuids)


def _run_lsblk_parents(device_path: str, with_fs: bool = False) -> tuple[set[str], set[str]]:
    cols = "NAME,PATH,TYPE,FSTYPE,UUID" if with_fs else "NAME,PATH,TYPE"
    try:
        res = subprocess.run(
            ["lsblk", "-J", "-s", "-o", cols, device_path],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return set(), set()
    if res.returncode != 0 or not res.stdout.strip():
        return set(), set()
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return set(), set()
    paths: set[str] = set()
    btrfs_uuids: set[str] = set()
    _collect_lsblk_nodes(data.get("blockdevices") or [], paths, btrfs_uuids)
    return paths, btrfs_uuids


def _real_lsblk_parents(source: str) -> list[str]:
    """Return all ancestor block devices of ``source``, expanding multi-device btrfs."""
    clean = _strip_subvol(source)
    if not clean or not clean.startswith("/dev/"):
        return []

    paths, btrfs_uuids = _run_lsblk_parents(clean, with_fs=True)
    # Multi-device btrfs mounts only report one member device in findmnt.
    for uuid in btrfs_uuids:
        devices_dir = os.path.join(_BTRFS_SYS_DIR, uuid, "devices")
        try:
            members = os.listdir(devices_dir)
        except OSError:
            return []  # unknown members: the caller refuses when it cannot tell
        for member in members:
            member_dev = _normalize_dev(member)
            member_paths, _ = _run_lsblk_parents(member_dev, with_fs=False)
            if not member_paths:
                return []
            paths.update(member_paths)
    return sorted(paths)


def _inspect_target_file(
    path: str,
    label: str,
    exists_fn: Callable[[str], bool],
    reasons: list[str],
) -> tuple[bool, Optional[Any]]:
    """Return ``(present, lstat_result)`` and append a refusal if not a regular file."""
    present = bool(exists_fn(path))
    st = None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if present and exists_fn is os.path.exists:
            reasons.append(f"could not inspect {label} file {path!r}")
    except OSError as exc:
        reasons.append(f"cannot inspect {label} file {path!r}: {exc.strerror or exc}")
        return present, None

    if st is not None and not stat.S_ISREG(st.st_mode):
        reasons.append(
            f"{label} {path!r} is not a regular file (symlinks, directories and devices are refused)"
        )
    return present, st


def _check_mount(
    folder: str,
    label: str,
    source_device: str,
    source_size: int,
    findmnt_fn: Callable[[str], Optional[dict]],
    parents_fn: Callable[[str], list[str]],
    reasons: list[str],
) -> None:
    mount = findmnt_fn(folder)
    if not isinstance(mount, dict):
        reasons.append(f"could not determine filesystem mount for {label} folder {folder!r}")
        return

    fstype = str(mount.get("fstype") or "").strip().lower()
    raw_source = str(mount.get("source") or "").strip()
    if not fstype or not raw_source:
        reasons.append(f"incomplete mount information for {label} folder {folder!r}")
        return

    if fstype in MEMORY_FSTYPES:
        reasons.append(f"{label} folder {folder!r} is on {fstype} (in-memory filesystem)")
        return

    if fstype in VFAT_FSTYPES and source_size > FAT32_MAX_BYTES:
        reasons.append(
            f"{label} folder {folder!r} is on {fstype}, which cannot store files of 4 GiB or larger"
        )

    if fstype in NETWORK_FSTYPES:
        return

    clean_source = _strip_subvol(raw_source)
    parents = parents_fn(clean_source)
    norm_parents = {_normalize_dev(str(p)) for p in (parents or []) if str(p).strip()}
    if not norm_parents:
        reasons.append(
            f"could not determine ancestor disk(s) for local filesystem {raw_source!r} ({folder!r})"
        )
        return

    norm_src_dev = _normalize_dev(source_device)
    if norm_src_dev in norm_parents:
        reasons.append(
            f"{label} folder {folder!r} is on the source disk {source_device}"
        )


def folder_reasons(folder: str, source_device: str) -> list[str]:
    """Why `folder` must not hold the records of a job on `source_device` (empty = fine)."""
    reasons: list[str] = []
    _check_mount(folder, "jobs", source_device, 0, _real_findmnt, _real_lsblk_parents, reasons)
    return reasons


def check(
    image_path: str,
    map_path: str,
    source_device: str,
    source_size: int,
    *,
    findmnt: Optional[Callable[[str], Optional[dict]]] = None,
    lsblk_parents: Optional[Callable[[str], list[str]]] = None,
    statvfs: Optional[Callable[[str], Any]] = None,
    exists: Optional[Callable[[str], bool]] = None,
) -> list[str]:
    """Return refusal reasons for rescuing ``source_device`` to ``image_path``/``map_path``.

    An empty list means the destination passed all safety checks.
    """
    findmnt_fn = _real_findmnt if findmnt is None else findmnt
    parents_fn = _real_lsblk_parents if lsblk_parents is None else lsblk_parents
    statvfs_fn = os.statvfs if statvfs is None else statvfs
    exists_fn = os.path.exists if exists is None else exists

    reasons: list[str] = []

    if not isinstance(source_device, str) or not DEVICE_RE.match(source_device):
        reasons.append(f"{source_device!r} is not a valid whole physical disk")
    if isinstance(source_size, bool) or not isinstance(source_size, int) or source_size <= 0:
        reasons.append("source disk size is unknown or invalid")

    if not isinstance(image_path, str) or not image_path or not os.path.isabs(image_path):
        reasons.append(f"image path must be absolute: {image_path!r}")
    if not isinstance(map_path, str) or not map_path or not os.path.isabs(map_path):
        reasons.append(f"map path must be absolute: {map_path!r}")
    if reasons:
        return reasons

    if os.path.normpath(image_path) == os.path.normpath(map_path):
        reasons.append("image path and map path must be different files")

    image_dir = os.path.dirname(image_path)
    map_dir = os.path.dirname(map_path)

    checked_folders: list[tuple[str, str]] = [("image", image_dir)]
    if map_dir != image_dir:
        checked_folders.append(("map", map_dir))

    missing_image_dir = False
    for label, folder in checked_folders:
        if not exists_fn(folder):
            reasons.append(f"{label} destination folder does not exist: {folder!r}")
            if label == "image":
                missing_image_dir = True
            continue
        try:
            dir_st = os.stat(folder)
        except FileNotFoundError:
            if exists_fn is os.path.exists:
                reasons.append(f"{label} destination folder does not exist: {folder!r}")
                if label == "image":
                    missing_image_dir = True
        except OSError as exc:
            reasons.append(f"cannot inspect {label} destination folder {folder!r}: {exc.strerror or exc}")
            if label == "image":
                missing_image_dir = True
        else:
            if not stat.S_ISDIR(dir_st.st_mode):
                reasons.append(f"{label} destination folder is not a directory: {folder!r}")
                if label == "image":
                    missing_image_dir = True

    img_exists, img_stat = _inspect_target_file(image_path, "image", exists_fn, reasons)
    map_exists, _map_stat = _inspect_target_file(map_path, "map", exists_fn, reasons)

    if img_exists and not map_exists:
        reasons.append(
            f"image file {image_path!r} already exists without its map file {map_path!r}"
        )
    elif map_exists and not img_exists:
        reasons.append(
            f"map file {map_path!r} already exists without its image file {image_path!r}"
        )

    for label, folder in checked_folders:
        if label == "image" and missing_image_dir:
            continue
        if label == "map" and not exists_fn(folder):
            continue
        _check_mount(folder, label, source_device, source_size, findmnt_fn, parents_fn, reasons)

    if not missing_image_dir:
        try:
            vfs = statvfs_fn(image_dir)
        except OSError as exc:
            reasons.append(f"cannot check free space on {image_dir!r}: {exc.strerror or exc}")
        else:
            available = int(vfs.f_bavail) * int(vfs.f_frsize)
            allocated = 0
            if img_stat is not None and stat.S_ISREG(img_stat.st_mode):
                allocated = min(int(getattr(img_stat, "st_blocks", 0)) * 512, source_size)
            remaining = max(0, source_size - allocated)
            if available < remaining:
                reasons.append(
                    f"insufficient free space in {image_dir!r}: "
                    f"{available / GIB:.2f} GiB available, {remaining / GIB:.2f} GiB needed"
                )

    return reasons
