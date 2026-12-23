# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Job folders: one folder per scan or rescue, readable without this program."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

DEFAULT_JOBS_DIR = os.path.expanduser("~/.local/share/smartlinux/jobs")
KINDS = ("scan", "rescue")
JOB_FILE = "job.json"


@dataclass(frozen=True)
class DiskIdentity:
    size_bytes: int
    serial: str
    model: str

    def matches(self, other: "DiskIdentity") -> bool:
        """Same physical disk. Without a serial number we cannot tell, so the answer is no."""
        serial = self.serial.strip().upper()
        placeholder = serial in ("", "N/A", "NONE", "UNKNOWN") or not serial.strip("0 ")
        return not placeholder and self == other


@dataclass
class Job:
    job_id: str
    kind: str
    device_path: str
    identity: DiskIdentity
    created: float
    options: dict = field(default_factory=dict)
    folder: str = ""

    def path(self, name: str) -> str:
        return os.path.join(self.folder, name)


def write_json(path: str, data) -> None:
    write_text(path, json.dumps(data, indent=1))


def write_text(path: str, text: str) -> None:
    """Atomic and flushed: a power cut leaves the old file or the new one, never half of it."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass  # some network and FUSE filesystems cannot sync a directory


def read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._")[:64]


def create_job(kind: str, device_path: str, identity: DiskIdentity, options: dict,
               jobs_dir: Optional[str] = None, now: Callable[[], float] = time.time) -> Job:
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    root = os.path.abspath(jobs_dir or DEFAULT_JOBS_DIR)
    os.makedirs(root, mode=0o700, exist_ok=True)
    created = now()
    disk = _slug(identity.serial) or _slug(os.path.basename(device_path)) or "disk"
    base = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(created))}-{kind}-{disk}"
    job_id, n = base, 1
    while True:
        try:
            os.mkdir(os.path.join(root, job_id), 0o700)
            break
        except FileExistsError:
            n += 1
            job_id = f"{base}-{n}"
    job = Job(job_id, kind, device_path, identity, created, dict(options), os.path.join(root, job_id))
    data = asdict(job)
    del data["folder"]  # the folder may be copied to another machine
    write_json(job.path(JOB_FILE), data)
    return job


def load_job(folder: str) -> Job:
    data = read_json(os.path.join(folder, JOB_FILE))
    if data is None:
        raise ValueError(f"no readable job in {folder}")
    try:
        job = Job(
            job_id=str(data["job_id"]), kind=data["kind"], device_path=str(data["device_path"]),
            identity=DiskIdentity(**data["identity"]), created=float(data["created"]),
            options=dict(data["options"]), folder=os.path.abspath(folder),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"corrupt job in {folder}") from exc
    if job.kind not in KINDS:
        raise ValueError(f"unknown job kind {job.kind!r} in {folder}")
    return job


def list_jobs(jobs_dir: Optional[str] = None) -> list:
    root = jobs_dir or DEFAULT_JOBS_DIR
    try:
        names = os.listdir(root)
    except OSError:
        return []
    found = []
    for name in names:
        try:
            found.append(load_job(os.path.join(root, name)))
        except ValueError:
            continue
    return sorted(found, key=lambda j: (j.created, j.job_id), reverse=True)
