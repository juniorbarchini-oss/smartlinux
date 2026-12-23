# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Tests for smartlinux.engine.ddrescue."""

import pytest

from smartlinux.engine import ddrescue


def test_rescue_commands_default_retries():
    cmds = ddrescue.rescue_commands("/dev/sdb", "/mnt/backup/sdb.img", "/mnt/backup/sdb.map")
    assert cmds == [
        ["ddrescue", "-d", "-n", "/dev/sdb", "/mnt/backup/sdb.img", "/mnt/backup/sdb.map"],
        ["ddrescue", "-d", "-r3", "/dev/sdb", "/mnt/backup/sdb.img", "/mnt/backup/sdb.map"],
    ]


def test_rescue_commands_never_includes_force():
    for retries in (0, 3, 10):
        cmds = ddrescue.rescue_commands(
            "/dev/nvme0n1", "/mnt/backup/nvme.img", "/mnt/backup/nvme.map", retries=retries
        )
        for cmd in cmds:
            assert "-f" not in cmd
            assert "--force" not in cmd
            assert all(not arg.startswith("--force=") for arg in cmd)


def test_rescue_commands_custom_retries_boundaries():
    cmds_zero = ddrescue.rescue_commands("/dev/sda", "/tmp/a.img", "/tmp/a.map", retries=0)
    assert cmds_zero[1] == ["ddrescue", "-d", "-r0", "/dev/sda", "/tmp/a.img", "/tmp/a.map"]

    cmds_ten = ddrescue.rescue_commands("/dev/mmcblk0", "/tmp/a.img", "/tmp/a.map", retries=10)
    assert cmds_ten[1] == ["ddrescue", "-d", "-r10", "/dev/mmcblk0", "/tmp/a.img", "/tmp/a.map"]


def test_docstring_cites_official_gnu_manual():
    assert "https://www.gnu.org/software/ddrescue/manual/ddrescue_manual.html" in (ddrescue.__doc__ or "")


@pytest.mark.parametrize(
    "device",
    [
        "/dev/sda1",  # partition
        "/dev/nvme0n1p1",  # partition
        "/dev/mapper/vg-lv",  # device-mapper
        "/dev/loop0",  # loop
        "/dev/bus/0",  # controller passthrough
        "/dev/sdb\n",  # trailing newline
        "sdb",  # missing /dev/
        "",
    ],
)
def test_rejects_non_whole_disk(device):
    with pytest.raises(ValueError):
        ddrescue.rescue_commands(device, "/mnt/backup/x.img", "/mnt/backup/x.map")


@pytest.mark.parametrize("retries", [-1, 11, 100, True, False, 1.5, "3"])
def test_rejects_invalid_retries(retries):
    with pytest.raises(ValueError):
        ddrescue.rescue_commands("/dev/sdb", "/mnt/backup/x.img", "/mnt/backup/x.map", retries=retries)


@pytest.mark.parametrize(
    "img,mp",
    [
        ("relative.img", "/mnt/backup/x.map"),
        ("/mnt/backup/x.img", "relative.map"),
        ("", "/mnt/backup/x.map"),
        ("/mnt/backup/x.img", ""),
        ("/mnt/backup/same", "/mnt/backup/same"),
        ("/mnt/backup/a/../same", "/mnt/backup/same"),
        ("/mnt/backup/bad\x00.img", "/mnt/backup/x.map"),
    ],
)
def test_rejects_invalid_image_or_map_paths(img, mp):
    with pytest.raises(ValueError):
        ddrescue.rescue_commands("/dev/sdb", img, mp)


def test_optional_flags():
    first, second = ddrescue.rescue_commands("/dev/sdb", "/m/a.img", "/m/a.map", sector_size=4096,
                                    try_again=True, continue_on_errno=True)
    assert first == ["ddrescue", "-d", "-b4096", "--continue-on-errno=61,84,121,110", "-n", "-A", "-M",
                     "/dev/sdb", "/m/a.img", "/m/a.map"]
    assert second == ["ddrescue", "-d", "-b4096", "--continue-on-errno=61,84,121,110", "-r3",
                      "/dev/sdb", "/m/a.img", "/m/a.map"]
    with pytest.raises(ValueError):
        ddrescue.rescue_commands("/dev/sdb", "/m/a.img", "/m/a.map", sector_size=100)


def test_try_again_always_has_a_retry_pass():
    commands = ddrescue.rescue_commands("/dev/sdb", "/m/a.img", "/m/a.map", 0, try_again=True)
    assert "-r1" in commands[1]
