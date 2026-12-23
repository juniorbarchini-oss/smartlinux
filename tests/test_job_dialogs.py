"""Surface scan and rescue windows. No real disk, process or administrator prompt."""
import importlib.machinery
import importlib.util
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from smartlinux.core.models import DiskInfo
from smartlinux.engine import control, elevate, jobs
from smartlinux.ui import job_dialogs as jd


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    monkeypatch.setattr(elevate, "unavailable_reason", lambda: "")


def now(fn, on_result, on_error, *args):
    """The background runner, without the background."""
    try:
        result = fn(*args)
    except Exception as exc:
        on_error(str(exc))
    else:
        on_result(result)


SEEN = jobs.DiskIdentity(4_000_000, "SER1", "ACME 4000")


@pytest.fixture(autouse=True)
def seen(monkeypatch):
    monkeypatch.setattr(control, "look", lambda device, size=0: SEEN)


def disk(**kwargs):
    return DiskInfo(**{"name": "sdz", "device_path": "/dev/sdz", "model": "ACME 4000", "serial": "SER1", **kwargs})


def make_job(folder, status=None, kind="scan", verdict=None, options=None, **progress):
    job = jobs.create_job(kind, "/dev/sdz", jobs.DiskIdentity(4_000_000, "SER1", "ACME 4000"),
                          options or {"max_errors": 100}, str(folder))
    if status:
        jobs.write_json(job.path("progress.json"), {"status": status, "message": "", **progress})
    if verdict:
        jobs.write_json(job.path("result.json"), {"status": status, "verdict": verdict, "reasons": ["because"]})
    return job


def scan_data(**kwargs):
    return {"size_bytes": 4_000_000, "offset": 1_000_000, "bytes_read": 990_000, "bad_blocks": [5], "slow_count": 1,
            "chunks_read": 9, "elapsed": 2.0, "zones": [1, 1, 3, 0], **kwargs}


# ---------------------------------------------------------------- start

def test_scan_starts_once_with_the_chosen_options(app, monkeypatch):
    calls, pending = [], []
    monkeypatch.setattr(control, "start", lambda *a: calls.append(a) or "job")
    dialog = jd.StartJobDialog("scan", disk(), lambda *a: pending.append(a))
    assert not dialog.start_btn.isEnabled()  # until the system says which disk this is
    now(*pending.pop())
    dialog.max_errors_spin.setValue(7)
    dialog.start_btn.click()
    dialog.start_btn.click()
    dialog._start()
    dialog.reject()  # the password prompt is open
    assert len(pending) == 1 and dialog.result() != QDialog.Accepted
    now(*pending[0])
    assert calls == [("scan", "/dev/sdz", {"max_errors": 7, "force": False}, None, SEEN)]
    assert dialog.job == "job" and dialog.result() == QDialog.Accepted


def test_a_refusal_is_shown_and_can_be_corrected(app, monkeypatch):
    def refuse(*_):
        raise control.ControlError("cannot rescue to that file:\n  not enough space")
    monkeypatch.setattr(control, "start", refuse)
    dialog = jd.StartJobDialog("rescue", disk(), now)
    dialog.start_btn.click()
    assert "full path" in dialog.error_lbl.text()
    dialog.image_edit.setText("/mnt/x/a.img")
    dialog.start_btn.click()
    assert "not enough space" in dialog.error_lbl.text()
    assert dialog.job is None and dialog.start_btn.isEnabled()
    assert dialog.options() == {"image": "/mnt/x/a.img", "retries": 3}


@pytest.mark.parametrize("fields", [{"is_remote": True}, {"is_virtual": True}, {"controller": "PERC H730"}])
def test_disks_the_system_cannot_read_directly(app, fields):
    dialog = jd.StartJobDialog("scan", disk(**fields), now)
    assert not dialog.start_btn.isEnabled() and dialog.error_lbl.text()


def test_a_copy_without_the_helper_explains_itself(app, monkeypatch):
    monkeypatch.setattr(elevate, "unavailable_reason", lambda: "not installed")
    dialog = jd.StartJobDialog("scan", disk(), now)
    assert not dialog.start_btn.isEnabled() and dialog.error_lbl.text() == "not installed"


def test_another_disk_in_the_same_place_is_refused(app, monkeypatch):
    def changed(*_):
        raise control.ControlError("/dev/sdz is now another disk")
    monkeypatch.setattr(control, "look", changed)
    dialog = jd.StartJobDialog("scan", disk(), now)
    assert not dialog.start_btn.isEnabled() and "another disk" in dialog.error_lbl.text()


# ---------------------------------------------------------------- jobs

def window(folder, run=now):
    win = jd.JobsWindow(run, None, str(folder))
    win.refresh()
    return win


@pytest.mark.parametrize("status,text,resumable", [
    ("completed", "Completed", False), ("cancelled", "Cancelled", True), ("device_lost", "Disk disconnected", True),
    ("stopped_errors", "Stopped at the error limit", True), ("error", "Error", True), ("refused", "Refused", True),
    ("running", "Interrupted", True)])  # nobody holds the lock: that worker is dead
def test_every_ending_is_named(app, tmp_path, status, text, resumable):
    make_job(tmp_path, status, scan=scan_data())
    win = window(tmp_path)
    assert win.status_lbl.text().startswith(text)
    assert win.resume_btn.isVisibleTo(win) is resumable and not win.stop_btn.isVisibleTo(win)
    assert "Unreadable 4 KiB blocks: 1" in win.details_lbl.text()


def test_running_job_can_be_stopped_only_after_confirming(app, tmp_path, monkeypatch):
    make_job(tmp_path, "running", scan=scan_data(), temperature_c=41)
    monkeypatch.setattr(control.worker, "is_running", lambda job: True)
    stopped, counts, answer = [], [], [QMessageBox.No]
    monkeypatch.setattr(control, "cancel", stopped.append)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: answer[0])
    win = jd.JobsWindow(now, None, str(tmp_path))
    win.jobs_changed.connect(counts.append)
    win.refresh()
    assert counts == [1] and "41 °C" in win.status_lbl.text() and win.bar.value() == 250
    win.stop_btn.click()
    assert stopped == []
    answer[0] = QMessageBox.Yes
    win.stop_btn.click()
    assert len(stopped) == 1
    win.close()
    assert len(stopped) == 1


def test_resume_after_the_error_limit_asks_for_a_higher_one(app, tmp_path, monkeypatch):
    make_job(tmp_path, "stopped_errors", scan=scan_data())
    resumed, asked = [], [(300, False), (300, True)]
    monkeypatch.setattr(control, "resume", lambda job, limit: resumed.append(limit))
    monkeypatch.setattr(jd.QInputDialog, "getInt", lambda *a: asked.pop(0))
    win = window(tmp_path)
    win.resume_btn.click()
    assert resumed == []
    win.resume_btn.click()
    assert resumed == [300]


def test_failed_action_is_reported_and_buttons_come_back(app, tmp_path, monkeypatch):
    make_job(tmp_path, "cancelled")
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: shown.append(a[2]))

    def fail(*_):
        raise control.ControlError("the disk of this job is not connected")
    monkeypatch.setattr(control, "resume", fail)
    win = window(tmp_path)
    win.resume_btn.click()
    assert shown == ["the disk of this job is not connected"] and win.resume_btn.isEnabled()


def test_selection_survives_a_refresh(app, tmp_path):
    first = make_job(tmp_path, "completed", verdict="usable")
    make_job(tmp_path, "cancelled")
    win = window(tmp_path)
    win._current = first.job_id
    win.refresh()
    assert win.verdict_lbl.text() == "Verdict: Usable" and win.table.rowCount() == 2
    win.refresh()
    assert win._current == first.job_id


def test_new_job_is_shown_even_if_an_older_reading_arrives_late(app, tmp_path):
    make_job(tmp_path, "completed")
    pending = []
    win = jd.JobsWindow(lambda *a: pending.append(a), None, str(tmp_path))
    win.refresh()
    late = jd.load_statuses(str(tmp_path))
    new = make_job(tmp_path, "running")
    win._current = new.job_id
    win.refresh()
    pending.pop(0)[1](late)
    now(*pending.pop(0))
    assert win._current == new.job_id and "Interrupted" in win.status_lbl.text()


def test_empty_list_says_what_to_do(app, tmp_path):
    win = window(tmp_path / "none")
    assert "No jobs yet" in win.title_lbl.text() and not win.stop_btn.isVisibleTo(win)


@pytest.mark.parametrize("width", [1, 7, 300, 1000, 2500])
def test_one_bad_zone_is_never_hidden(app, width):
    zone_map = jd.ZoneMap()
    zone_map.set_zones([1] * 499 + [3] + [1] * 500)
    columns = zone_map.columns(width)
    assert len(columns) == width and 3 in columns


# ---------------------------------------------------------------- administrator helper

@pytest.fixture(scope="module")
def job_helper():
    path = os.path.join(os.path.dirname(__file__), "..", "packaging", "common", "disk-job-helper")
    loader = importlib.machinery.SourceFileLoader("disk_job_helper", path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("disk_job_helper", loader))
    loader.exec_module(module)
    return module


def test_helper_refuses_user_writable_code(job_helper, tmp_path):
    code = tmp_path / "smartlinux" / "engine"
    code.mkdir(parents=True)
    (code / "worker.py").write_text("")
    assert not job_helper.trusted(str(code / "worker.py"))
    assert job_helper.code_dir((str(tmp_path),)) is None
    assert job_helper.trusted("/usr/bin/env")
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "core").symlink_to(code)  # a trusted entry point is not enough
    assert not job_helper.trusted_tree(str(tmp_path / "root"))
    assert job_helper.trusted_tree(os.path.dirname(os.path.realpath("/usr/bin/env")) + "/../share/zoneinfo/Etc")


def test_helper_needs_pkexec_and_one_folder(job_helper, tmp_path, monkeypatch):
    monkeypatch.delenv("PKEXEC_UID", raising=False)
    assert job_helper.main([]) == 2 and job_helper.main(["relative"]) == 2
    assert job_helper.main([str(tmp_path)]) == 2
    assert job_helper.caller_uid({"PKEXEC_UID": "1000"}) == 1000


def test_pkexec_runs_only_the_installed_helper():
    assert elevate.worker_command("/j") == ["pkexec", "/usr/lib/smartlinux/disk-job-helper", "/j"]
