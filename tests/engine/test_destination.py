# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Tests for smartlinux.engine.destination."""

import os
import stat
from types import SimpleNamespace

import pytest

from smartlinux.engine import destination


GIB = 1024**3


def _vfs(free_bytes: int, frsize: int = 4096):
    return SimpleNamespace(f_bavail=free_bytes // frsize, f_frsize=frsize)


def _ok_findmnt(source="/dev/sdc1", fstype="ext4", target="/mnt/backup"):
    return lambda _path: {"source": source, "target": target, "fstype": fstype}


def _ok_parents(parents=None):
    return lambda _src: list(parents if parents is not None else ["/dev/sdc1", "/dev/sdc"])


def test_allowed_local_destination(tmp_path):
    img = str(tmp_path / "sdb.img")
    mp = str(tmp_path / "sdb.map")
    reasons = destination.check(
        img,
        mp,
        "/dev/sdb",
        10 * GIB,
        findmnt=_ok_findmnt("/dev/sdc1", "ext4"),
        lsblk_parents=_ok_parents(["/dev/sdc1", "/dev/sdc"]),
        statvfs=lambda _p: _vfs(20 * GIB),
        exists=os.path.exists,
    )
    assert reasons == []


def test_refuses_missing_folder(tmp_path):
    img = str(tmp_path / "missing" / "sdb.img")
    mp = str(tmp_path / "missing" / "sdb.map")
    reasons = destination.check(
        img,
        mp,
        "/dev/sdb",
        1 * GIB,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert any("folder" in r.lower() or "exist" in r.lower() for r in reasons)


def test_refuses_non_regular_image_or_map(tmp_path):
    real_file = tmp_path / "real.img"
    real_file.write_bytes(b"abc")
    sym_img = tmp_path / "link.img"
    sym_img.symlink_to(real_file)
    dir_map = tmp_path / "dir.map"
    dir_map.mkdir()

    reasons = destination.check(
        str(sym_img),
        str(dir_map),
        "/dev/sdb",
        1024,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(1 * GIB),
        exists=os.path.exists,
    )
    assert len(reasons) >= 2
    assert any("image" in r.lower() and "regular" in r.lower() for r in reasons)
    assert any("map" in r.lower() and "regular" in r.lower() for r in reasons)


def test_refuses_broken_symlink_image(tmp_path):
    sym_img = tmp_path / "broken.img"
    sym_img.symlink_to(tmp_path / "nonexistent")
    mp = tmp_path / "ok.map"

    reasons = destination.check(
        str(sym_img),
        str(mp),
        "/dev/sdb",
        1024,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(1 * GIB),
        exists=os.path.exists,
    )
    assert any("regular" in r.lower() for r in reasons)


def test_refuses_block_device_destination(monkeypatch):
    fake_stat = SimpleNamespace(st_mode=stat.S_IFBLK | 0o660, st_blocks=0)
    monkeypatch.setattr(os, "lstat", lambda p: fake_stat if p == "/dev/sdc" else os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 0, 0, 0, 0, 0, 0, 0)))

    reasons = destination.check(
        "/dev/sdc",
        "/tmp/x.map",
        "/dev/sdb",
        1024,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(1 * GIB),
        exists=lambda p: p in {"/dev", "/tmp", "/dev/sdc"},
    )
    assert any("regular" in r.lower() for r in reasons)


def test_refuses_image_without_map(tmp_path):
    img = tmp_path / "sdb.img"
    img.write_bytes(b"data")
    mp = tmp_path / "sdb.map"

    reasons = destination.check(
        str(img),
        str(mp),
        "/dev/sdb",
        1024,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(1 * GIB),
        exists=os.path.exists,
    )
    assert any("without" in r.lower() and "map" in r.lower() for r in reasons)


def test_refuses_map_without_image(tmp_path):
    img = tmp_path / "sdb.img"
    mp = tmp_path / "sdb.map"
    mp.write_text("0x0 + 1\n0x0 0x400 +\n", encoding="utf-8")

    reasons = destination.check(
        str(img),
        str(mp),
        "/dev/sdb",
        1024,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(1 * GIB),
        exists=os.path.exists,
    )
    assert any("without" in r.lower() and "image" in r.lower() for r in reasons)


def test_refuses_destination_on_source_disk_direct_and_stacked(tmp_path):
    img = str(tmp_path / "sdb.img")
    mp = str(tmp_path / "sdb.map")
    seen_sources = []

    def fake_parents(src):
        seen_sources.append(src)
        return ["/dev/mapper/vg-data", "/dev/mapper/crypt_sdb", "/dev/sdb1", "/dev/sdb"]

    reasons = destination.check(
        img,
        mp,
        "/dev/sdb",
        1 * GIB,
        findmnt=_ok_findmnt("/dev/mapper/vg-data[/@subvol]", "btrfs"),
        lsblk_parents=fake_parents,
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert seen_sources[0] == "/dev/mapper/vg-data"
    assert any("/dev/sdb" in r and "source" in r.lower() for r in reasons)


def test_refuses_map_on_source_disk(tmp_path):
    map_dir = tmp_path / "maps"
    map_dir.mkdir()
    img = str(tmp_path / "sdb.img")
    mp = str(map_dir / "sdb.map")

    def fake_findmnt(path):
        if path == str(map_dir):
            return {"source": "/dev/sdb1", "target": str(map_dir), "fstype": "ext4"}
        return {"source": "/dev/sdc1", "target": str(tmp_path), "fstype": "ext4"}

    def fake_parents(src):
        if src == "/dev/sdb1":
            return ["/dev/sdb1", "/dev/sdb"]
        return ["/dev/sdc1", "/dev/sdc"]

    reasons = destination.check(
        img,
        mp,
        "/dev/sdb",
        1 * GIB,
        findmnt=fake_findmnt,
        lsblk_parents=fake_parents,
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert any("/dev/sdb" in r and "source" in r.lower() for r in reasons)


def test_refuses_tmpfs_and_ramfs(tmp_path):
    for fstype in ("tmpfs", "ramfs"):
        reasons = destination.check(
            str(tmp_path / "sdb.img"),
            str(tmp_path / "sdb.map"),
            "/dev/sdb",
            1 * GIB,
            findmnt=_ok_findmnt(fstype, fstype),
            lsblk_parents=lambda _s: [],
            statvfs=lambda _p: _vfs(10 * GIB),
            exists=os.path.exists,
        )
        assert any(fstype in r.lower() for r in reasons)


def test_refuses_vfat_over_4gib_and_exactly_4gib(tmp_path):
    for size in (4 * GIB, 4 * GIB + 1, 10 * GIB):
        reasons = destination.check(
            str(tmp_path / "sdb.img"),
            str(tmp_path / "sdb.map"),
            "/dev/sdb",
            size,
            findmnt=_ok_findmnt("/dev/sdc1", "vfat"),
            lsblk_parents=_ok_parents(),
            statvfs=lambda _p: _vfs(20 * GIB),
            exists=os.path.exists,
        )
        assert any("vfat" in r.lower() or "fat" in r.lower() for r in reasons)

    allowed = destination.check(
        str(tmp_path / "sdb.img"),
        str(tmp_path / "sdb.map"),
        "/dev/sdb",
        4 * GIB - 1,
        findmnt=_ok_findmnt("/dev/sdc1", "vfat"),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(20 * GIB),
        exists=os.path.exists,
    )
    assert allowed == []


def test_refuses_insufficient_free_space_and_accounts_for_allocated_blocks(tmp_path):
    img = tmp_path / "sdb.img"
    mp = tmp_path / "sdb.map"
    # Allocate 1 MiB of real blocks in the image file.
    chunk = b"\x01" * (1024 * 1024)
    img.write_bytes(chunk)
    mp.write_text("0x0 ? 1\n0x0 0x200000 ?\n", encoding="utf-8")

    # Source is 2 MiB; 1 MiB already allocated -> only 1 MiB remaining needed.
    allocated = os.lstat(img).st_blocks * 512
    source_size = 2 * 1024 * 1024
    remaining = max(0, source_size - allocated)

    # Slightly below remaining -> refused.
    reasons = destination.check(
        str(img),
        str(mp),
        "/dev/sdb",
        source_size,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(max(0, remaining - 4096)),
        exists=os.path.exists,
    )
    assert any("space" in r.lower() for r in reasons)

    # Enough for remaining (even though less than total source_size) -> allowed.
    allowed = destination.check(
        str(img),
        str(mp),
        "/dev/sdb",
        source_size,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(remaining + 4096),
        exists=os.path.exists,
    )
    assert allowed == []


def test_sparse_image_uses_allocated_blocks_not_apparent_size(tmp_path):
    img = tmp_path / "sparse.img"
    mp = tmp_path / "sparse.map"
    with open(img, "wb") as fh:
        fh.truncate(10 * 1024 * 1024)  # 10 MiB apparent size, 0 allocated blocks
    mp.write_text("0x0 ? 1\n0x0 0xA00000 ?\n", encoding="utf-8")

    reasons = destination.check(
        str(img),
        str(mp),
        "/dev/sdb",
        10 * 1024 * 1024,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(1 * 1024 * 1024),
        exists=os.path.exists,
    )
    assert any("space" in r.lower() for r in reasons)


def test_refuses_when_local_ancestors_cannot_be_determined(tmp_path):
    reasons = destination.check(
        str(tmp_path / "sdb.img"),
        str(tmp_path / "sdb.map"),
        "/dev/sdb",
        1 * GIB,
        findmnt=_ok_findmnt("/dev/sdc1", "ext4"),
        lsblk_parents=lambda _s: [],
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert any("ancestor" in r.lower() or "disk" in r.lower() for r in reasons)


def test_refuses_when_findmnt_returns_none(tmp_path):
    reasons = destination.check(
        str(tmp_path / "sdb.img"),
        str(tmp_path / "sdb.map"),
        "/dev/sdb",
        1 * GIB,
        findmnt=lambda _p: None,
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert any("filesystem" in r.lower() or "mount" in r.lower() for r in reasons)


@pytest.mark.parametrize(
    "source,fstype",
    [
        ("nas:/exports/backup", "nfs"),
        ("nas:/exports/backup", "nfs4"),
        ("//nas/backup", "cifs"),
        ("user@nas:/backup", "fuse.sshfs"),
    ],
)
def test_allows_network_filesystems_without_local_ancestors(tmp_path, source, fstype):
    reasons = destination.check(
        str(tmp_path / "sdb.img"),
        str(tmp_path / "sdb.map"),
        "/dev/sdb",
        1 * GIB,
        findmnt=_ok_findmnt(source, fstype),
        lsblk_parents=lambda _s: [],
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert reasons == []


def test_real_lsblk_parents_collects_btrfs_multidevice_members(monkeypatch, tmp_path):
    # Fake sysfs btrfs UUID directory with two member devices: sda2 and sdb2.
    uuid = "11111111-2222-3333-4444-555555555555"
    btrfs_dir = tmp_path / uuid / "devices"
    btrfs_dir.mkdir(parents=True)
    (btrfs_dir / "sda2").symlink_to("/sys/class/block/sda2")
    (btrfs_dir / "sdb2").symlink_to("/sys/class/block/sdb2")

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        dev = argv[-1]
        if dev == "/dev/sda2":
            out = f'{{"blockdevices": [{{"name": "sda", "path": "/dev/sda", "type": "disk"}}, {{"name": "sda2", "path": "/dev/sda2", "type": "part", "fstype": "btrfs", "uuid": "{uuid}"}}]}}'
        elif dev == "/dev/sdb2":
            out = '{"blockdevices": [{"name": "sdb", "path": "/dev/sdb", "type": "disk"}, {"name": "sdb2", "path": "/dev/sdb2", "type": "part"}]}'
        else:
            out = '{"blockdevices": []}'
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(destination.subprocess, "run", fake_run)
    monkeypatch.setattr(destination, "_BTRFS_SYS_DIR", str(tmp_path))

    parents = destination._real_lsblk_parents("/dev/sda2[/@home]")
    assert "/dev/sda" in parents
    assert "/dev/sdb" in parents
    assert any(c[-1] == "/dev/sdb2" for c in calls)


def test_refuses_invalid_source_device_or_size(tmp_path):
    reasons = destination.check(
        str(tmp_path / "sdb.img"),
        str(tmp_path / "sdb.map"),
        "/dev/sdb1",
        0,
        findmnt=_ok_findmnt(),
        lsblk_parents=_ok_parents(),
        statvfs=lambda _p: _vfs(10 * GIB),
        exists=os.path.exists,
    )
    assert len(reasons) >= 2


def test_unreadable_btrfs_members_are_unknown_not_safe(monkeypatch, tmp_path):
    out = '{"blockdevices": [{"path": "/dev/sda2", "type": "part", "fstype": "btrfs", "uuid": "u-1"}]}'
    monkeypatch.setattr(destination.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=out, stderr=""))
    monkeypatch.setattr(destination, "_BTRFS_SYS_DIR", str(tmp_path / "missing"))
    assert destination._real_lsblk_parents("/dev/sda2") == []
