# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
import json
import os
import stat

import pytest

from smartlinux.engine import jobs

DISK = jobs.DiskIdentity(1000, "SER1", "Model X")


def make(tmp_path, kind="scan", serial="SER1", when=1_000_000.0, device="/dev/sdb"):
    return jobs.create_job(kind, device, jobs.DiskIdentity(1000, serial, "M"), {"a": 1}, str(tmp_path), lambda: when)


def test_identity_needs_every_field_and_a_serial():
    assert DISK.matches(jobs.DiskIdentity(1000, "SER1", "Model X"))
    for other in ((999, "SER1", "Model X"), (1000, "SER2", "Model X"), (1000, "SER1", "Other")):
        assert not DISK.matches(jobs.DiskIdentity(*other))
    blank = jobs.DiskIdentity(1000, "", "Model X")
    assert not blank.matches(blank)


def test_job_round_trip_and_private_folder(tmp_path):
    job = make(tmp_path)
    assert job.job_id.endswith("-scan-SER1")
    assert stat.S_IMODE(os.stat(job.folder).st_mode) == 0o700
    assert jobs.load_job(job.folder) == job


def test_hostile_serial_cannot_leave_the_jobs_folder(tmp_path):
    job = make(tmp_path, serial="../../etc/x y")
    assert os.path.dirname(job.folder) == str(tmp_path)
    assert "/" not in job.job_id and " " not in job.job_id


def test_missing_serial_uses_the_device_name(tmp_path):
    assert make(tmp_path, serial="").job_id.endswith("-scan-sdb")


def test_same_second_gets_a_new_folder(tmp_path):
    a, b = make(tmp_path), make(tmp_path)
    assert b.job_id == a.job_id + "-2" and jobs.load_job(a.folder).job_id == a.job_id


def test_unknown_kind_is_refused(tmp_path):
    with pytest.raises(ValueError):
        make(tmp_path, kind="wipe")


def test_list_is_newest_first_and_skips_corrupt(tmp_path):
    old, new = make(tmp_path, when=1e6), make(tmp_path, when=2e6)
    (tmp_path / "junk").mkdir()
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "job.json").write_text('{"job_id": "x"}')
    assert [j.job_id for j in jobs.list_jobs(str(tmp_path))] == [new.job_id, old.job_id]
    assert jobs.list_jobs(str(tmp_path / "nope")) == []


def test_moved_folder_still_loads(tmp_path):
    job = make(tmp_path / "a")
    os.rename(tmp_path / "a", tmp_path / "b")
    moved = str(tmp_path / "b" / job.job_id)
    assert jobs.load_job(moved).folder == moved


def test_failed_write_keeps_the_old_file(tmp_path):
    path = str(tmp_path / "x.json")
    jobs.write_json(path, {"v": 1})
    with pytest.raises(TypeError):
        jobs.write_json(path, {"v": object()})
    assert json.load(open(path)) == {"v": 1}
    assert os.listdir(tmp_path) == ["x.json"]


def test_read_json_returns_none_on_garbage(tmp_path):
    p = tmp_path / "x.json"
    assert jobs.read_json(str(p)) is None
    p.write_text("{half")
    assert jobs.read_json(str(p)) is None
    p.write_text("[1]")
    assert jobs.read_json(str(p)) is None


@pytest.mark.parametrize("serial", ["N/A", "  ", "0000000000", "unknown"])
def test_placeholder_serials_do_not_identify_a_disk(serial):
    disk = jobs.DiskIdentity(1000, serial, "M")
    assert not disk.matches(disk)
