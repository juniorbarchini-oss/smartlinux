# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""Detached worker: runs one job folder from start to report.

Started as root (`sudo -n python -m smartlinux.engine.worker FOLDER`) because disks are not
readable by users, but it acts as the owner of the job folder and becomes root only to open the disk,
read SMART and read the kernel log. ddrescue runs as that owner plus the group of the disk device.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import os
import pwd
import signal
import stat
import subprocess
import sys
import time
from typing import Optional

from smartlinux.core.detector import LocalDiskDetector
from smartlinux.core.models import DiskInfo
from smartlinux.core.smart_parser import SmartParser
from smartlinux.engine import ddrescue, destination, guards, mapfile, report, scan, verdict
from smartlinux.engine.jobs import DiskIdentity, Job, load_job, read_json, write_json, write_text

PROGRESS, RESULT, CANCEL, LOCK = "progress.json", "result.json", "cancel", "worker.lock"
TEMP_EVERY = 60
TEMP_LIMIT_HDD, TEMP_LIMIT_SSD, TEMP_HYSTERESIS = 55, 70, 5
SAFE_MAP = "rescue.map"
SAFE_MAP_EVERY = 30
CHILD_STOP_SECONDS = 180  # one read on a sick disk can block for minutes


class Refused(RuntimeError):
    pass


def is_running(job: Job) -> bool:
    """The worker holds a lock for as long as it lives, so a reused pid cannot fool this."""
    try:
        with open(job.path(LOCK), "rb") as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def temp_limit(disk: Optional[DiskInfo]) -> int:
    """Only a disk that says it does not spin gets the higher limit; many USB bridges say nothing."""
    raw = (disk.raw_json if disk else None) or {}
    solid = raw.get("rotation_rate") == 0 or (disk is not None and disk.protocol == "NVMe")
    return TEMP_LIMIT_SSD if solid else TEMP_LIMIT_HDD


class System:
    """Everything that touches the machine. Tests replace it."""

    def __init__(self, folder: str, owner: Optional[int] = None):
        info = os.stat(folder)
        if owner is not None and info.st_uid != owner:
            raise PermissionError(f"{folder} does not belong to the user who started the job")
        self.uid, self.gid = info.st_uid, info.st_gid
        self.drop = os.geteuid() == 0 and self.uid != 0
        self.groups: list = []
        if self.drop:
            entry = pwd.getpwuid(self.uid)
            self.gid = entry.pw_gid
            self.groups = os.getgrouplist(entry.pw_name, entry.pw_gid)
            os.setgroups(self.groups)
            os.setegid(self.gid)
            os.seteuid(self.uid)

    @contextlib.contextmanager
    def root(self):
        if not self.drop:
            yield
            return
        os.seteuid(0)
        try:
            yield
        finally:
            os.seteuid(self.uid)

    clock = staticmethod(time.monotonic)
    now = staticmethod(time.time)
    sleep = staticmethod(time.sleep)

    def layout(self, device: str) -> guards.Layout:
        return guards.inspect(device)

    def identify(self, device: str) -> DiskIdentity:
        found = self.layout(device)
        return DiskIdentity(found.size_bytes, found.serial, found.model)

    def lock_disk(self, device: str, exclusive: bool) -> int:
        """Lock the disk itself: one job per disk, whatever the jobs folder.

        O_EXCL also claims it in the kernel, so nobody can mount it and a wipe fails its own probe.
        A mounted disk cannot be claimed: a scan accepts that (a wipe refuses mounted disks anyway)."""
        flags = os.O_RDONLY | os.O_CLOEXEC
        with self.root():
            try:
                fd = os.open(device, flags | os.O_EXCL)
            except OSError as exc:
                if exc.errno != errno.EBUSY:
                    raise
                if exclusive:
                    raise Refused(f"{device} is in use") from exc
                fd = os.open(device, flags)
        for attempt in range(6):  # udev may hold it for a moment
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if attempt < 5:
                    time.sleep(0.5)
        os.close(fd)
        raise Refused(f"another job is using {device}")

    def present(self, fd: int, device: str) -> bool:
        return scan._still_there(fd, device)

    def read_smart(self, device: str, dev_type: Optional[str]) -> DiskInfo:
        with self.root():
            return LocalDiskDetector.read_drive_smart(device, dev_type)

    def open_reader(self, device: str, expected: DiskIdentity, length: int) -> tuple:
        with self.root():
            return scan.open_reader(device, length, expected=expected, identify=self.identify)

    def destination_reasons(self, folder: str, image: str, device: str, size: int) -> list:
        return destination.check(image, image + ".map", device, size) + destination.folder_reasons(folder, device)

    def on_source_disk(self, folder: str, device: str) -> bool:
        return any("in-memory" not in reason for reason in destination.folder_reasons(folder, device))

    def sector_size(self, device: str) -> int:
        try:
            with open(f"/sys/block/{os.path.basename(device)}/queue/logical_block_size", encoding="ascii") as fh:
                return int(fh.read())
        except (OSError, ValueError):
            return 512

    def ddrescue_help(self) -> str:
        res = subprocess.run(["ddrescue", "--help"], capture_output=True, text=True, timeout=10,
                             stdin=subprocess.DEVNULL)
        return res.stdout

    def spawn(self, argv: list, log, device: str) -> subprocess.Popen:
        extra = {}
        if self.drop:
            if not os.stat(device).st_mode & stat.S_IRGRP:
                raise Refused(f"the group of {device} cannot read it, so ddrescue cannot run without root")
            extra = dict(user=self.uid, group=self.gid,
                         extra_groups=[*self.groups, os.stat(device).st_gid])
        parent = os.getpid()

        def die_with_worker():
            # PR_SET_PDEATHSIG. SIGKILL also ends a paused child; its last saved map stays valid.
            ctypes.CDLL(None).prctl(1, signal.SIGKILL)
            if os.getppid() != parent:
                os._exit(1)

        with self.root():
            return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=log, preexec_fn=die_with_worker, **extra)

    def signal(self, proc, number: int) -> None:
        with self.root():
            proc.send_signal(number)

    def kernel_log(self, since: float, device: str) -> str:
        name = os.path.basename(device)
        for argv in (["journalctl", "-k", "--since", f"@{int(since)}", "-o", "short-iso", "--no-pager", "-q"],
                     ["dmesg"]):
            try:
                with self.root():
                    res = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                                         timeout=30, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                continue
            if res.returncode == 0:
                words = (name, "I/O error", "ata", "usb", "nvme", "scsi", "sd ")
                lines = [ln for ln in res.stdout.splitlines() if any(w in ln for w in words)]
                return "\n".join(lines[-2000:]) + ("\n" if lines else "")
        return "kernel log not available\n"


class Worker:
    def __init__(self, job: Job, system):
        self.job, self.sys = job, system
        self.device = job.device_path
        self.previous = read_json(job.path(PROGRESS)) or {}
        self.warnings: list = list(self.previous.get("warnings") or [])
        self.data: dict = {k: self.previous[k] for k in ("scan", "rescue") if k in self.previous}
        self.stop_signal = False
        self.disk_fd: Optional[int] = None
        self.before: Optional[DiskInfo] = None
        self.temperature: Optional[int] = None
        self._next_temp = 0.0
        self._image_fd: Optional[int] = None
        self._last_cancel_check, self._cancelled = -1.0, False

    # ------------------------------------------------------------ helpers

    def save(self, status: str, message: str = "") -> None:
        write_json(self.job.path(PROGRESS), {
            "status": status, "message": message, "updated": self.sys.now(),
            "temperature_c": self.temperature, "warnings": self.warnings, **self.data,
        })

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def should_stop(self) -> bool:
        now = self.sys.clock()
        if not self._cancelled and now - self._last_cancel_check >= 1:
            self._last_cancel_check = now
            self._cancelled = os.path.exists(self.job.path(CANCEL))
        return self.stop_signal or self._cancelled

    def too_hot(self, paused: bool) -> bool:
        """Read the temperature at most once a minute."""
        now = self.sys.clock()
        if now < self._next_temp:
            return paused
        self._next_temp = now + TEMP_EVERY
        self.temperature = self.sys.read_smart(self.device, self.job.options.get("dev_type")).temperature_c
        if self.temperature is None:
            self.warn("The disk did not report its temperature; the job could not protect it from heat.")
            return False
        limit = temp_limit(self.before)
        return self.temperature > limit - TEMP_HYSTERESIS if paused else self.temperature >= limit

    def wait_if_hot(self) -> None:
        paused = self.too_hot(False)
        while paused and not self.should_stop():
            self.save("paused", f"cooling down at {self.temperature} C")
            self.sys.sleep(1)
            paused = self.too_hot(True)

    # ------------------------------------------------------------ job

    def run(self) -> str:
        try:
            self.save("starting")
            status, message = self._run()
        except Refused as exc:
            status, message = "refused", str(exc)
        except Exception as exc:  # the folder must always say how the job ended
            status, message = "error", f"{type(exc).__name__}: {exc}"
        finally:
            if self.disk_fd is not None:
                os.close(self.disk_fd)
        self.save(status, message)
        return status

    def _run(self) -> tuple:
        if not guards.DEVICE_RE.match(self.device):  # job.json belongs to the user; this opens paths as root
            raise Refused(f"{self.device} is not a whole physical disk")
        self.disk_fd = self.sys.lock_disk(self.device, exclusive=self.job.kind == "rescue")
        found, resuming = self.sys.identify(self.device), bool(self.data)
        if found != self.job.identity or (resuming and not found.matches(self.job.identity)):
            raise Refused(f"{self.device} is not the disk this job was created for")
        self.before = self._smart_before()
        if self.job.kind == "scan":
            status, message = self._scan()
        else:
            status, message = self._rescue()
        self._finish(status, message)
        return status, message

    def _smart_before(self) -> DiskInfo:
        path = self.job.path("smart-before.json")
        raw = read_json(path)
        if raw:
            return SmartParser.parse_smart_json(raw, self.device)
        disk = self.sys.read_smart(self.device, self.job.options.get("dev_type"))
        write_json(path, disk.raw_json or {})
        return disk

    def _scan(self) -> tuple:
        if verdict.should_rescue_first(self.before) and not self.job.options.get("force"):
            raise Refused("SMART already reports unreadable sectors or a failing disk: "
                          "rescue the data first, or use --force")
        if self.sys.on_source_disk(self.job.folder, self.device):
            self.warn("The job folder may be on the scanned disk, so its own records were written there.")
        options = scan.ScanOptions(max_bad_blocks=int(self.job.options.get("max_errors", 100)))
        saved = self.data.get("scan")
        state = scan.ScanState.from_dict(saved) if saved else scan.ScanState(self.job.identity.size_bytes)
        if state.size_bytes != self.job.identity.size_bytes:
            raise ValueError("corrupt scan checkpoint")

        def checkpoint(current):
            self.data["scan"] = current.to_dict()
            self.save("running")

        read_at, close = self.sys.open_reader(self.device, self.job.identity, options.chunk_bytes)
        try:
            scan.run_scan(read_at, state, options, checkpoint, self.should_stop, self.wait_if_hot, self.sys.clock)
        finally:
            close()
        return state.status, state.error

    def _rescue(self) -> tuple:
        image = self.job.options["image"]
        self._restore_map(image)
        reasons = guards.refusal_reasons(self.device, self.sys.layout(self.device))
        reasons += self.sys.destination_reasons(self.job.folder, image, self.device, self.job.identity.size_bytes)
        if reasons:
            raise Refused("; ".join(reasons))
        with self._claim_image(image):
            return self._copy(image)

    def _restore_map(self, image: str) -> None:
        """After a power cut or a killed worker, ddrescue's own map may be empty, or list data that
        never reached the disk. Go back to our last safe copy, or start over in the same image."""
        started = self.data.get("rescue")
        if not started or started.get("clean_stop") or not os.path.isfile(image):
            return
        try:
            with open(self.job.path(SAFE_MAP), encoding="utf-8") as fh:
                text = fh.read()
            mapfile.parse(text)
        except (OSError, ValueError):
            text = f"0x0 ? 1\n0x0 {self.job.identity.size_bytes:#x} ?\n"
        write_text(image + ".map", text)

    def _save_map_copy(self, map_path: str) -> None:
        """Read the map first and flush the image after: everything the copy lists is on disk."""
        try:
            with open(map_path, encoding="utf-8") as fh:
                text = fh.read()
            mapfile.parse(text)
        except (OSError, ValueError):
            return  # being rewritten: the previous copy is still good
        os.fsync(self._image_fd)
        write_text(self.job.path(SAFE_MAP), text)

    @contextlib.contextmanager
    def _claim_image(self, image: str):
        """Own the image for the whole job, so two rescues can never write to the same file."""
        fresh = not self.data.get("rescue")
        flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            fd = os.open(image, flags | (os.O_CREAT | os.O_EXCL if fresh else 0), 0o600)
        except FileExistsError as exc:
            raise Refused(f"{image} already exists and does not belong to this job") from exc
        except FileNotFoundError as exc:
            raise Refused(f"{image} is missing: is its disk mounted?") from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refused(f"another job is writing to {image}") from exc
            except OSError:
                self.warn("The image could not be locked on this filesystem.")
            if not fresh:
                self._check_image_size(fd, image)
            self._image_fd = fd
            yield
        finally:
            if fresh and os.fstat(fd).st_size == 0 and not os.path.exists(image + ".map"):
                os.unlink(image)  # nothing was copied: leave the name free for another try
                self.data.pop("rescue", None)
            os.close(fd)

    def _check_image_size(self, fd: int, image: str) -> None:
        """The map says what was copied; an image that ends before that is not the one it describes."""
        summary = self._read_map(image + ".map")
        if summary is None:
            raise Refused(f"{image}.map cannot be read, so this rescue cannot continue")
        end = max((pos + size for pos, size, status in summary.blocks if status == "+"), default=0)
        if os.fstat(fd).st_size < end:
            raise Refused(f"{image} is shorter than its map says: it is not the image of this job")

    def _copy(self, image: str) -> tuple:
        known = self.sys.ddrescue_help()
        continues = "--continue-on-errno" in known
        if not continues:
            self.warn("This ddrescue is older than 1.29 and may stop at the first unreadable sector.")
        commands = ddrescue.rescue_commands(
            self.device, image, image + ".map", int(self.job.options.get("retries", 3)),
            sector_size=self.sys.sector_size(self.device),
            try_again=bool((self.data.get("rescue") or {}).get("retry_failed")),
            continue_on_errno=continues, frequent_map="--mapfile-interval" in known)
        self.data.setdefault("rescue", {"started": True})
        self.save("running")
        for argv in commands:
            if self.sys.identify(self.device) != self.job.identity:
                raise Refused(f"{self.device} is no longer the disk this job was created for")
            status, message = self._supervise(argv, image + ".map")
            if status == "device_lost":  # what failed around that moment says nothing about the disk
                self.data["rescue"]["retry_failed"] = True
            if status != "completed":
                return status, message
            self.data["rescue"].pop("retry_failed", None)
        summary = self._read_map(image + ".map")
        if summary is None or sum(size for _, size, _ in summary.blocks) != self.job.identity.size_bytes:
            return "error", "the rescue map does not cover the whole disk"
        end = max((pos + size for pos, size, status in summary.blocks if status == "+"), default=0)
        if os.path.getsize(image) < end:
            return "error", "the image is shorter than its map says"
        return "completed", ""

    def _read_map(self, path: str):
        try:
            with open(path, encoding="utf-8") as fh:
                summary = mapfile.parse(fh.read())
        except (OSError, ValueError):
            return None  # being rewritten, or not created yet
        self.data["rescue"] = {
            **(self.data.get("rescue") or {}), "started": True, "size_bytes": sum(size for _, size, _ in summary.blocks),
            "rescued": summary.rescued, "non_tried": summary.non_tried, "non_trimmed": summary.non_trimmed,
            "non_scraped": summary.non_scraped, "bad": summary.bad,
        }
        return summary

    def _supervise(self, argv: list, map_path: str) -> tuple:
        log_path = self.job.path("worker.log")
        self.data["rescue"].pop("clean_stop", None)
        self.save("running")
        with open(log_path, "ab") as log:
            log.write((" ".join(argv) + "\n").encode())
            log.flush()
            proc = self.sys.spawn(argv, log, self.device)
            paused, ending, ticks = False, "", 0
            try:
                while proc.poll() is None:
                    if self.should_stop():
                        ending = "cancelled"
                    elif not self.sys.present(self.disk_fd, self.device):
                        ending = "device_lost"
                    if ending:
                        break
                    hot = self.too_hot(paused)
                    if hot != paused:
                        self.sys.signal(proc, signal.SIGSTOP if hot else signal.SIGCONT)
                        paused = hot
                    if ticks % 5 == 0:
                        self._read_map(map_path)
                        self.save("paused" if paused else "running",
                                  f"cooling down at {self.temperature} C" if paused else "")
                    ticks += 1
                    if ticks % SAFE_MAP_EVERY == 0:
                        self._save_map_copy(map_path)
                    self.sys.sleep(1)
            finally:
                self._stop_child(proc)
        self._read_map(map_path)
        self._save_map_copy(map_path)
        self.data["rescue"]["clean_stop"] = True
        if not ending and not self.sys.present(self.disk_fd, self.device):
            ending = "device_lost"
        if ending:
            return ending, "the disk disappeared" if ending == "device_lost" else ""
        if proc.returncode != 0:
            return "error", f"ddrescue exited with {proc.returncode}: {guards.last_log_line(log_path)}"
        return "completed", ""

    def _stop_child(self, proc) -> None:
        """SIGTERM lets ddrescue save its map. It may be stuck in a read for a long time."""
        if proc.poll() is not None:
            return
        self.sys.signal(proc, signal.SIGTERM)
        self.sys.signal(proc, signal.SIGCONT)
        for _ in range(CHILD_STOP_SECONDS):
            if proc.poll() is not None:
                return
            self.sys.sleep(1)
        self.sys.signal(proc, signal.SIGKILL)
        proc.wait(timeout=60)

    def _finish(self, status: str, message: str) -> None:
        after = None
        if status != "device_lost":
            after = self.sys.read_smart(self.device, self.job.options.get("dev_type"))
            write_json(self.job.path("smart-after.json"), after.raw_json or {})
            self.temperature = after.temperature_c
        with open(self.job.path("kernel.log"), "w", encoding="utf-8") as fh:
            fh.write(self.sys.kernel_log(self.job.created, self.device))
        rescue_map = None
        if self.job.kind == "rescue":
            rescue_map = self._read_map(self.job.options["image"] + ".map")
        found = verdict.evaluate(self.before, after, self.data.get("scan"), rescue_map)
        if status != "completed" and found.level in ("usable", "watch"):
            found = verdict.Verdict("unknown", "The job did not finish", (message or status,))
        write_json(self.job.path(RESULT), {
            "status": status, "message": message, "verdict": found.level, "headline": found.headline,
            "reasons": list(found.reasons), "warnings": self.warnings, "finished": self.sys.now(), **self.data,
        })
        with open(self.job.path("summary.md"), "w", encoding="utf-8") as fh:
            fh.write(report.summary(self.job, status, message, found, self.data, self.warnings, self.before, after))


def _daemonize() -> None:
    """Leave the terminal and sudo's session before doing anything slow."""
    if os.fork():
        os._exit(0)
    os.setsid()
    if os.fork():
        os._exit(0)
    os.chdir("/")
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)


def main(argv: Optional[list] = None, owner: Optional[int] = None) -> int:
    """`owner`: the user a graphical password prompt authorized; the folder must belong to them."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m smartlinux.engine.worker JOB_FOLDER", file=sys.stderr)
        return 2
    folder = os.path.abspath(args[0])
    os.umask(0o077)
    system = System(folder, owner)  # from here on we are the owner of the folder
    job = load_job(folder)
    lock = open(job.path(LOCK), "ab")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("this job is already running", file=sys.stderr)
        return 1
    _daemonize()  # the lock is inherited
    os.nice(19)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], timeout=10, capture_output=True)
    worker = Worker(job, system)

    def stop(*_args):
        worker.stop_signal = True

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, stop)
    worker.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
