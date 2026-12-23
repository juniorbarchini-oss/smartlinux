# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Start, follow, cancel and resume jobs. The command line and both interfaces use only this.

Nothing here asks for a password: when `elevate.needs_authentication()` is true, the
caller runs `sudo -v` in the terminal before `start` or `resume`.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import subprocess
from typing import Optional

from smartlinux.engine import destination, elevate, guards, report, worker
from smartlinux.engine.jobs import DiskIdentity, Job, create_job, list_jobs, read_json, write_json

FINAL = ("completed", "stopped_errors", "cancelled", "device_lost", "error", "refused")
DEFAULT_MAX_ERRORS = 100


class ControlError(RuntimeError):
    """A reason to show to the user as is."""


def job_status(job: Job) -> dict:
    """Progress plus the real status: a job whose worker died says "interrupted"."""
    data = read_json(job.path(worker.PROGRESS)) or {"status": "starting"}
    try:
        percent = report.percent(data)
        report.details(data)
    except (KeyError, TypeError, ValueError, AttributeError):  # one damaged file must not hide the other jobs
        percent = None
        data = {"status": "error", "message": f"{worker.PROGRESS} is damaged"}
    if data.get("status") not in FINAL and not worker.is_running(job):
        data["status"] = "interrupted"
    result = read_json(job.path(worker.RESULT))
    if result and (result.get("status") != data["status"] or not isinstance(result.get("reasons", []), list)):
        result = None  # left by an earlier attempt
    return {"id": job.job_id, "kind": job.kind, "device": job.device_path, "serial": job.identity.serial,
            "model": job.identity.model, "folder": job.folder, "percent": percent, **data,
            "verdict": (result or {}).get("verdict"), "reasons": (result or {}).get("reasons", [])}


def launch(job: Job) -> None:
    argv = elevate.worker_command(job.folder)
    try:
        # cwd "/": `python -m` puts the current folder first in the import path, and this runs as root.
        res = subprocess.run(argv, cwd="/", stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=elevate.LAUNCH_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ControlError(f"the job did not start: {exc}") from exc
    if res.returncode != 0:
        raise ControlError(f"the job did not start: {res.stderr.strip() or res.returncode}")


def _refuse_during_wipe(device: str) -> None:
    if guards.wipe_running(device):
        raise ControlError(f"a wipe of {device} is running")


def _identity(device: str) -> DiskIdentity:
    layout = guards.inspect(device)
    return DiskIdentity(layout.size_bytes, layout.serial, layout.model)


def _whole_disks() -> list:
    try:
        res = subprocess.run(["lsblk", "-dnpo", "NAME"], capture_output=True, text=True, timeout=10,
                             stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    return [name for name in res.stdout.split() if guards.DEVICE_RE.match(name)]


def locate(job: Job) -> str:
    """Where the disk of this job is now: /dev names change between boots and between USB ports."""
    found = []
    for device in _whole_disks():
        try:
            if _identity(device).matches(job.identity):
                found.append(device)
        except guards.DiskError:
            continue
    if not found:
        raise ControlError(f"the disk of this job is not connected: {job.identity.model}, "
                       f"serial {job.identity.serial or 'unknown'}")
    if len(found) > 1:
        raise ControlError("several disks have the same identity: " + ", ".join(found))
    return found[0]


def look(device: str, size_bytes: int = 0) -> DiskIdentity:
    """The disk the system sees at `device` now, for a screen that is about to offer a job on it.

    `size_bytes` is what the list showed. Serials are not compared: many USB bridges report their own."""
    if not guards.DEVICE_RE.match(device):
        raise ControlError(f"{device} is not a whole physical disk (use /dev/sdX or /dev/nvmeXnY)")
    try:
        found = _identity(device)
    except guards.DiskError as exc:
        raise ControlError(str(exc)) from exc
    if size_bytes and abs(found.size_bytes - size_bytes) > size_bytes // 100:
        raise ControlError(f"{device} is now another disk ({found.model}, {report.human(found.size_bytes)}): "
                           "list the disks again")
    return found


def check_new(kind: str, device: str, options: dict, jobs_dir: Optional[str] = None) -> DiskIdentity:
    """Everything that can be checked without root. Raises ControlError with every reason."""
    if not guards.DEVICE_RE.match(device):
        raise ControlError(f"{device} is not a whole physical disk (use /dev/sdX or /dev/nvmeXnY)")
    try:
        layout = guards.inspect(device)
    except guards.DiskError as exc:
        raise ControlError(str(exc)) from exc
    _refuse_during_wipe(device)
    for other in list_jobs(jobs_dir):
        if other.device_path == device and worker.is_running(other):
            raise ControlError(f"{other.job_id} is already using {device}")
    if kind == "rescue":
        if not shutil.which("ddrescue"):
            raise ControlError("GNU ddrescue is not installed (package `ddrescue` on Arch, `gddrescue` on Debian)")
        image = options["image"]
        reasons = guards.refusal_reasons(device, layout)
        reasons += destination.check(image, image + ".map", device, layout.size_bytes)
        if os.path.exists(image):
            reasons.append("the image already exists; to continue a rescue, resume its job")
        if reasons:
            raise ControlError("cannot rescue to that file:\n  " + "\n  ".join(dict.fromkeys(reasons)))
    return DiskIdentity(layout.size_bytes, layout.serial, layout.model)


def start(kind: str, device: str, options: dict, jobs_dir: Optional[str] = None,
          expected: Optional[DiskIdentity] = None) -> Job:
    """Check again, create the job folder and launch its worker. `expected`: the disk the user was shown."""
    identity = check_new(kind, device, options, jobs_dir)
    if expected is not None and identity != expected:
        raise ControlError(f"{device} is now another disk ({identity.model}): list the disks again")
    job = create_job(kind, device, identity, options, jobs_dir)
    try:
        launch(job)
    except ControlError:
        os.remove(job.path("job.json"))  # it never ran: leave no empty job behind
        os.rmdir(job.folder)
        raise
    return job


def cancel(job: Job) -> None:
    """Ask the worker to stop. It can take minutes: a damaged disk answers slowly."""
    if not worker.is_running(job):
        raise ControlError("the job is not running")
    with open(job.path(worker.CANCEL), "w", encoding="utf-8"):
        pass


def check_resume(job: Job, max_errors: Optional[int] = None) -> str:
    """The device the disk of this job has now. Raises ControlError if it cannot continue."""
    if worker.is_running(job):
        raise ControlError("the job is already running")
    status = job_status(job)["status"]
    if status == "completed":
        raise ControlError("the job already finished")
    if status == "stopped_errors" and (max_errors or 0) <= int(job.options.get("max_errors", DEFAULT_MAX_ERRORS)):
        raise ControlError("the scan stopped at its error limit: rescue the data, or resume with a higher limit")
    device = locate(job)
    _refuse_during_wipe(device)
    if job.kind == "rescue":
        try:
            reasons = guards.refusal_reasons(device, guards.inspect(device))
        except guards.DiskError as exc:
            raise ControlError(str(exc)) from exc
        if reasons:
            raise ControlError("; ".join(reasons))
    return device


@contextlib.contextmanager
def _launching(job: Job):
    """Only one program at a time may resume a job: the TUI, SmartLinux and the command line share them."""
    with open(job.path("launch.lock"), "ab") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ControlError("the job is already being resumed") from exc
        yield


def resume(job: Job, max_errors: Optional[int] = None) -> Job:
    with _launching(job):
        before = (job.device_path, dict(job.options))
        data, progress = read_json(job.path("job.json")), read_json(job.path(worker.PROGRESS))
        try:
            return _resume(job, max_errors)
        except ControlError:
            job.device_path, job.options = before
            if not worker.is_running(job):  # nothing started (a dismissed password, for example): undo
                write_json(job.path("job.json"), data)
                if progress:
                    write_json(job.path(worker.PROGRESS), progress)
            raise


def _resume(job: Job, max_errors: Optional[int]) -> Job:
    job.device_path = check_resume(job, max_errors)
    if max_errors is not None:
        job.options["max_errors"] = max_errors
    data = read_json(job.path("job.json"))
    write_json(job.path("job.json"), {**data, "device_path": job.device_path, "options": job.options})
    try:
        os.remove(job.path(worker.CANCEL))
    except FileNotFoundError:
        pass
    previous = read_json(job.path(worker.PROGRESS))
    if previous:  # otherwise the old ending would be shown until the worker writes its first record
        write_json(job.path(worker.PROGRESS), {**previous, "status": "starting", "message": ""})
    launch(job)
    return job
