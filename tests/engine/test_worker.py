# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
import errno
import os
import signal
from types import SimpleNamespace

import pytest

from smartlinux.engine import guards, jobs, worker

SIZE = 8 * 2**20
DISK = jobs.DiskIdentity(SIZE, "SER1", "Model X")


def smart(pending=0, realloc=0, temp=35, passed=True, rotation=7200, serial="SER1"):
    def attr(num, name, raw):
        return {"id": num, "name": name, "value": 100, "worst": 100, "thresh": 0,
                "raw": {"value": raw, "string": str(raw)}, "flags": {"string": "-"}, "when_failed": ""}
    return {"model_name": "Model X", "serial_number": serial, "user_capacity": {"bytes": SIZE},
            "device": {"name": "/dev/sdz", "type": "sat", "protocol": "ATA"}, "rotation_rate": rotation,
            "smart_status": {"passed": passed}, "temperature": {"current": temp},
            "ata_smart_attributes": {"table": [attr(5, "Reallocated_Sector_Ct", realloc),
                                               attr(197, "Current_Pending_Sector", pending)]}}


class Proc:
    """A fake ddrescue: runs for `steps` polls, then writes its map and exits."""

    def __init__(self, map_path, text, steps=3, rc=0):
        self.map_path, self.text, self.steps, self.rc = map_path, text, steps, rc
        self.returncode, self.signals = None, []

    def poll(self):
        if self.returncode is None:
            self.steps -= 1
            if self.steps < 0:
                self.end(self.rc)
        return self.returncode

    def end(self, rc):
        with open(self.map_path, "w") as fh:
            fh.write(self.text)
        os.truncate(self.map_path[:-4], SIZE)
        self.returncode = rc

    def wait(self, timeout=None):
        return self.returncode


def full_map(status="+"):
    return f"0x0 + 1\n0x0 {SIZE - 4096} +\n{SIZE - 4096} 4096 {status}\n"


class FakeSystem:
    def __init__(self):
        self.time, self.smart, self.identity = 0.0, [smart()], DISK
        self.fail, self.gone, self.locked, self.reasons, self.on_source = {}, False, False, [], False
        self.maps, self.steps, self.rc, self.spawned, self.procs = [full_map()], 3, 0, [], []
        self.on_sleep = lambda: None
        self.closed = 0

    def clock(self):
        return self.time

    now = clock

    def sleep(self, seconds):
        self.time += seconds
        self.on_sleep()

    def layout(self, device):
        return guards.Layout(device, "disk", SIZE, (), (), (), DISK.serial, DISK.model)

    def identify(self, device):
        return self.identity

    def lock_disk(self, device, exclusive):
        self.exclusive = exclusive
        if self.locked:
            raise worker.Refused("another job is using it")
        return os.open(os.devnull, os.O_RDONLY)

    def present(self, fd, device):
        return not self.gone

    def read_smart(self, device, dev_type):
        raw = self.smart.pop(0) if len(self.smart) > 1 else self.smart[0]
        return worker.SmartParser.parse_smart_json(raw, device)

    def open_reader(self, device, expected, length):
        def read_at(offset, size):
            self.time += 0.01
            for bad, code in self.fail.items():
                if bad < offset + size and offset < bad + 4096:
                    raise OSError(code, "boom")
            return b"\0" * size

        def close():
            self.closed += 1
        return read_at, close

    def destination_reasons(self, *args):
        return self.reasons

    def on_source_disk(self, folder, device):
        return self.on_source

    def sector_size(self, device):
        return 4096

    def ddrescue_help(self):
        return "--continue-on-errno --mapfile-interval"

    def spawn(self, argv, log, device):
        self.spawned.append(argv)
        text = self.maps.pop(0) if len(self.maps) > 1 else self.maps[0]
        self.procs.append(Proc(argv[-1], text, self.steps, self.rc))
        return self.procs[-1]

    def signal(self, proc, number):
        proc.signals.append(number)
        if number == signal.SIGTERM:
            proc.end(-15)

    def kernel_log(self, since, device):
        return "sdz: I/O error\n"


@pytest.fixture
def system():
    return FakeSystem()


def make(tmp_path, kind="scan", **options):
    if kind == "rescue":
        options.setdefault("image", str(tmp_path / "out.img"))
    return jobs.create_job(kind, "/dev/sdz", DISK, options, str(tmp_path / "jobs"))


def run(job, system):
    status = worker.Worker(job, system).run()
    progress = jobs.read_json(job.path("progress.json"))
    assert progress["status"] == status
    return status, progress, jobs.read_json(job.path("result.json"))


def test_clean_scan_leaves_a_complete_folder(tmp_path, system):
    job = make(tmp_path)
    status, _, result = run(job, system)
    assert status == "completed" and result["verdict"] == "usable" and system.closed == 1
    assert {"job.json", "progress.json", "result.json", "smart-before.json", "smart-after.json",
            "kernel.log", "summary.md"} <= set(os.listdir(job.folder))
    text = open(job.path("summary.md")).read()
    assert "Verdict: usable" in text and "SER1" in text


def test_bad_block_means_rescue_first(tmp_path, system):
    system.fail = {4096: errno.EIO}
    status, _, result = run(make(tmp_path), system)
    assert status == "completed" and result["verdict"] == "rescue_first"


def test_growing_counters_mean_failing(tmp_path, system):
    system.smart = [smart(), smart(), smart(pending=8)]
    assert run(make(tmp_path), system)[2]["verdict"] == "failing"


def test_scan_of_a_sick_disk_needs_force(tmp_path, system):
    system.smart = [smart(pending=7)]
    status, progress, result = run(make(tmp_path), system)
    assert status == "refused" and "rescue" in progress["message"] and result is None and "scan" not in progress
    assert run(make(tmp_path, force=True), system)[0] == "completed"


def test_other_disk_or_busy_disk_is_refused(tmp_path, system):
    system.identity = jobs.DiskIdentity(SIZE, "OTHER", "Model X")
    assert run(make(tmp_path), system)[0] == "refused"
    system.identity, system.locked = DISK, True
    assert run(make(tmp_path), system)[0] == "refused"


def test_lost_disk_then_resume(tmp_path, system):
    system.fail = {5 * 2**20: errno.ENODEV}
    job = make(tmp_path)
    status, progress, result = run(job, system)
    assert status == "device_lost" and result["verdict"] == "unknown"
    assert progress["scan"]["offset"] == 5 * 2**20
    system.fail = {}
    status, progress, result = run(job, system)
    assert status == "completed" and result["verdict"] == "usable"
    assert progress["scan"]["bytes_read"] == SIZE


def test_resume_without_a_serial_is_refused(tmp_path, system):
    blank = system.identity = jobs.DiskIdentity(SIZE, "", "Model X")
    system.fail = {5 * 2**20: errno.ENODEV}
    job = jobs.create_job("scan", "/dev/sdz", blank, {}, str(tmp_path))
    assert run(job, system)[0] == "device_lost"
    assert run(job, system)[0] == "refused"


def test_cancel_file(tmp_path, system):
    job = make(tmp_path)
    open(job.path("cancel"), "w").close()
    assert run(job, system)[0] == "cancelled"


def test_hot_disk_pauses_until_it_cools(tmp_path, system):
    system.smart = [smart(), smart(temp=56), smart(temp=52), smart(temp=50)]
    seen = []
    job = make(tmp_path)
    system.on_sleep = lambda: seen.append(jobs.read_json(job.path("progress.json"))["status"])
    assert run(job, system)[0] == "completed"
    assert set(seen) == {"paused"} and 119 <= len(seen) <= 121


def test_only_a_declared_ssd_gets_the_higher_limit():
    def limit(raw):
        return worker.temp_limit(worker.SmartParser.parse_smart_json(raw, "/dev/sdz"))
    silent = smart()
    del silent["rotation_rate"]
    assert (limit(smart()), limit(smart(rotation=0)), limit(silent), worker.temp_limit(None)) == (55, 70, 55, 55)


def test_unknown_temperature_is_a_warning(tmp_path, system):
    raw = smart()
    del raw["temperature"]
    system.smart = [raw]
    status, progress, _ = run(make(tmp_path), system)
    assert status == "completed" and len(progress["warnings"]) == 1


def test_scan_warns_when_records_share_the_disk(tmp_path, system):
    system.on_source = True
    assert "scanned disk" in run(make(tmp_path), system)[1]["warnings"][0]


def test_clean_rescue(tmp_path, system):
    job = make(tmp_path, "rescue")
    status, progress, result = run(job, system)
    assert status == "completed" and result["verdict"] == "usable" and progress["rescue"]["rescued"] == SIZE
    first, second = system.spawned
    assert "-n" in first and "-b4096" in first and "-r3" in second and "-A" not in first
    assert not any(a in ("-f", "--force") for argv in system.spawned for a in argv)
    assert os.path.exists(job.path("rescue.map"))


def test_rescue_with_unreadable_areas(tmp_path, system):
    system.maps = [full_map("/"), full_map("-")]
    status, progress, result = run(make(tmp_path, "rescue"), system)
    assert status == "completed" and progress["rescue"]["bad"] == 4096 and result["verdict"] == "rescue_first"


def test_rescue_refuses_a_bad_destination(tmp_path, system):
    system.reasons = ["on the source disk"]
    status, progress, _ = run(make(tmp_path, "rescue"), system)
    assert status == "refused" and "source disk" in progress["message"] and system.spawned == []


def test_rescue_never_takes_over_a_foreign_image(tmp_path, system):
    (tmp_path / "out.img").write_text("x")
    (tmp_path / "out.img.map").write_text(full_map())
    assert run(make(tmp_path, "rescue"), system)[0] == "refused" and system.spawned == []


def test_unplugged_during_rescue_then_everything_failed_is_tried_again(tmp_path, system):
    system.steps = 100
    system.on_sleep = lambda: setattr(system, "gone", system.time > 5)
    job = make(tmp_path, "rescue")
    assert run(job, system)[0] == "device_lost"
    assert signal.SIGTERM in system.procs[0].signals and len(system.spawned) == 1
    system.on_sleep, system.gone, system.steps = (lambda: None), False, 2
    assert run(job, system)[0] == "completed"
    assert "-A" in system.spawned[1] and "-M" in system.spawned[1]


def test_rescue_cancel_and_heat(tmp_path, system):
    system.steps = 500
    system.smart = [smart(), smart(temp=60), smart(temp=40)]
    job = make(tmp_path, "rescue")

    def later():
        if system.time > 100:
            open(job.path("cancel"), "w").close()
    system.on_sleep = later
    assert run(job, system)[0] == "cancelled"
    assert system.procs[0].signals == [signal.SIGSTOP, signal.SIGCONT, signal.SIGTERM, signal.SIGCONT]


def test_ddrescue_failure_is_an_error(tmp_path, system):
    system.rc = 1
    status, progress, _ = run(make(tmp_path, "rescue"), system)
    assert status == "error" and "exited with 1" in progress["message"]


def test_map_that_does_not_cover_the_disk_is_an_error(tmp_path, system):
    system.maps = ["0x0 + 1\n0x0 4096 +\n"]
    assert run(make(tmp_path, "rescue"), system)[0] == "error"


def test_unexpected_exception_is_recorded(tmp_path, system):
    system.kernel_log = lambda *a: 1 / 0
    status, progress, _ = run(make(tmp_path), system)
    assert status == "error" and "ZeroDivisionError" in progress["message"]


def test_running_means_the_lock_is_held(tmp_path):
    import fcntl
    job = make(tmp_path)
    assert not worker.is_running(job)
    with open(job.path("worker.lock"), "ab") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert worker.is_running(job)
    assert not worker.is_running(job)


def test_only_a_rescue_claims_the_disk(tmp_path, system):
    run(make(tmp_path), system)
    assert system.exclusive is False
    run(make(tmp_path, "rescue"), system)
    assert system.exclusive is True


def test_two_rescues_cannot_share_an_image(tmp_path, system):
    import fcntl
    system.steps = 100
    system.on_sleep = lambda: setattr(system, "gone", True)
    job = make(tmp_path, "rescue")
    assert run(job, system)[0] == "device_lost"
    system.gone = False
    with open(tmp_path / "out.img", "rb") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        status, progress, _ = run(job, system)
    assert status == "refused" and "another job" in progress["message"] and len(system.spawned) == 1


@pytest.mark.parametrize("damage", ["replace", "remove"])
def test_resume_with_another_image_is_refused_and_recovery_flags_survive(tmp_path, system, damage):
    system.steps = 100
    system.on_sleep = lambda: setattr(system, "gone", True)
    job = make(tmp_path, "rescue")
    run(job, system)
    system.on_sleep, system.gone, system.steps = (lambda: None), False, 2
    image = tmp_path / "out.img"
    kept = image.rename(tmp_path / "kept.img")
    if damage == "replace":
        image.write_bytes(b"short")
    assert run(job, system)[0] == "refused" and len(system.spawned) == 1
    kept.rename(image)
    assert run(job, system)[0] == "completed"
    assert "-A" in system.spawned[1]
    assert "retry_failed" not in jobs.read_json(job.path("progress.json"))["rescue"]


def test_disk_swapped_between_passes(tmp_path, system):
    system.on_sleep = lambda: setattr(system, "identity", jobs.DiskIdentity(SIZE, "OTHER", "Model X"))
    assert run(make(tmp_path, "rescue"), system)[0] == "refused" and len(system.spawned) == 1


def test_failed_rescue_is_never_usable(tmp_path, system):
    system.rc = 1
    assert run(make(tmp_path, "rescue"), system)[2]["verdict"] == "unknown"


def test_a_rescue_that_never_started_copying_can_be_retried(tmp_path, system):
    job = make(tmp_path, "rescue")
    real, system.spawn = system.spawn, lambda *a: 1 / 0
    assert run(job, system)[0] == "error" and not (tmp_path / "out.img").exists()
    system.spawn = real
    assert run(job, system)[0] == "completed"


def test_job_folder_in_memory_is_not_on_the_source(monkeypatch):
    for reason, expected in (("x is on tmpfs (in-memory filesystem)", False), ("x is on the source disk", True)):
        monkeypatch.setattr(worker.destination, "folder_reasons", lambda *a, r=reason: [r])
        assert worker.System.on_source_disk(None, "/x", "/dev/sdz") is expected


def test_old_ddrescue_is_a_warning(tmp_path, system):
    system.ddrescue_help = lambda: ""
    assert "1.29" in run(make(tmp_path, "rescue"), system)[1]["warnings"][0]
    assert not any(a.startswith("--") for a in system.spawned[0])


def cut_power(job):
    """What a power cut leaves: no clean ending in the records, an empty ddrescue map."""
    data = jobs.read_json(job.path("progress.json"))
    data["status"] = "running"
    data["rescue"].pop("clean_stop")
    jobs.write_json(job.path("progress.json"), data)
    open(job.options["image"] + ".map", "w").close()


@pytest.mark.parametrize("copy_exists", [True, False])
def test_rescue_survives_a_power_cut_that_empties_the_map(tmp_path, system, copy_exists):
    half = f"0x0 ? 1\n0x0 4096 +\n4096 {SIZE - 4096} ?\n"
    system.steps, system.maps = 100, [half, full_map()]
    job = make(tmp_path, "rescue")
    system.on_sleep = lambda: setattr(system, "gone", system.time > 3)
    assert run(job, system)[0] == "device_lost"
    assert open(job.path("rescue.map")).read() == half
    cut_power(job)
    if not copy_exists:
        os.remove(job.path("rescue.map"))
    found, real = [], system.spawn

    def spawn(argv, log, device):
        found.append(open(argv[-1]).read())
        return real(argv, log, device)
    system.spawn, system.gone, system.steps, system.on_sleep = spawn, False, 2, lambda: None
    assert run(job, system)[0] == "completed"
    assert found[0] == (half if copy_exists else f"0x0 ? 1\n0x0 {SIZE:#x} ?\n")


def test_map_that_ran_ahead_of_the_image_is_not_trusted(tmp_path, system):
    half = f"0x0 ? 1\n0x0 4096 +\n4096 {SIZE - 4096} ?\n"
    system.steps, system.maps = 100, [half, full_map()]
    system.on_sleep = lambda: setattr(system, "gone", True)
    job = make(tmp_path, "rescue")
    run(job, system)
    cut_power(job)
    ahead = job.options["image"] + ".map"
    with open(ahead, "w") as fh:
        fh.write(full_map())
    found, real = [], system.spawn
    system.spawn = lambda argv, log, d: (found.append(open(ahead).read()), real(argv, log, d))[1]
    system.gone, system.steps, system.on_sleep = False, 2, lambda: None
    run(job, system)
    assert found[0] == half


def test_a_folder_of_somebody_else_is_refused(tmp_path):
    with pytest.raises(PermissionError):
        worker.System(str(tmp_path), owner=os.getuid() + 1)
    assert worker.System(str(tmp_path), owner=os.getuid()).uid == os.getuid()


def test_a_job_file_cannot_make_root_open_another_path(tmp_path):
    job = jobs.create_job("scan", "/etc/hostname", jobs.DiskIdentity(1, "S", "M"), {}, str(tmp_path))
    system = SimpleNamespace(clock=lambda: 0, now=lambda: 0, lock_disk=lambda *a, **k: pytest.fail("opened"))
    assert worker.Worker(job, system).run() == "refused"
