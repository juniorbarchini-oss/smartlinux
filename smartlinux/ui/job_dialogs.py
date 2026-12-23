"""Surface scan and rescue: the start dialog and the window that follows the jobs.

Jobs run detached: closing these windows, or SmartLinux, never stops one. `run` is the main window's
background runner, `run(fn, on_result, on_error, *args)`, so nothing here blocks the interface.
"""

import os
import time
from typing import Callable, List, Optional

from PySide6.QtCore import QRect, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget
)

from ..core.models import DiskInfo
from ..engine import control, elevate, report
from ..engine.jobs import Job, list_jobs

ACTIVE = ("starting", "running", "paused")
GREEN, YELLOW, RED, GREY = "#56d364", "#e3b341", "#ff7b72", "#8b949e"
STATUS_TEXT = {
    "starting": ("Starting", GREY), "running": ("Running", "#58a6ff"), "paused": ("Paused", YELLOW),
    "completed": ("Completed", GREEN), "stopped_errors": ("Stopped at the error limit", RED),
    "cancelled": ("Cancelled", YELLOW), "device_lost": ("Disk disconnected", RED), "error": ("Error", RED),
    "refused": ("Refused", RED), "interrupted": ("Interrupted", RED),
}
VERDICT_TEXT = {
    "usable": ("Usable", GREEN), "watch": ("Watch", YELLOW), "unknown": ("Unknown", YELLOW),
    "rescue_first": ("Rescue first", RED), "failing": ("Failing", RED),
}
ZONE_COLORS = {0: "#30363d", 1: "#2ea043", 2: "#d29922", 3: "#f85149"}
ZONE_NAMES = {1: "Good", 2: "Slow", 3: "Unreadable", 0: "Not read yet"}


def unsupported_reason(disk: DiskInfo) -> str:
    """Why this disk cannot be scanned from here. Empty when it can."""
    if disk.is_remote:
        return "Surface scan and rescue work on local disks. On a server, use smartlinux-tui over SSH."
    if disk.is_virtual or disk.controller:
        return "The operating system cannot read this physical disk directly: it is behind a RAID controller."
    return ""


def load_statuses(jobs_dir: Optional[str] = None) -> List[tuple]:
    return [(job, control.job_status(job)) for job in list_jobs(jobs_dir)]


def _label(text: str = "", style: str = "") -> QLabel:
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)  # models, serials and messages come from the disk
    lbl.setWordWrap(True)
    lbl.setStyleSheet(f"font-size: 14px; background: transparent; {style}")
    return lbl


class ZoneMap(QWidget):
    """The surface of the disk from start to end. In every column the worst zone wins."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.zones: list = []
        self.setFixedHeight(34)

    def set_zones(self, zones: list):
        if zones != self.zones:
            self.zones = zones
            self.update()

    def columns(self, width: int) -> list:
        """One state per column. With more columns than zones, a zone covers several."""
        count = len(self.zones)
        if not count or width < 1:
            return []
        return [max(self.zones[i * count // width:max(i * count // width + 1, -(-(i + 1) * count // width))])
                for i in range(width)]

    def paintEvent(self, _event):
        painter = QPainter(self)
        for x, state in enumerate(self.columns(self.width())):
            painter.fillRect(QRect(x, 0, 1, self.height()), QColor(ZONE_COLORS[state]))


class StartJobDialog(QDialog):
    """Options for one scan or rescue. `job` holds the started job after it is accepted."""

    def __init__(self, kind: str, disk: DiskInfo, run: Callable, parent=None, jobs_dir: Optional[str] = None):
        super().__init__(parent)
        self.kind, self.disk, self._run, self._jobs_dir = kind, disk, run, jobs_dir
        self.job: Optional[Job] = None
        self._busy = False
        self._identity = None  # the disk the system sees here, which is the one that will be read
        rescue = kind == "rescue"
        self.setWindowTitle("Rescue to Image" if rescue else "Surface Scan")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        layout.addWidget(_label(f"{disk.model} ({disk.size_human})",
                                "font-size: 18px; font-weight: bold; color: #f0f6fc;"))
        layout.addWidget(_label(f"{disk.device_path}  ·  serial {disk.serial}", f"color: {GREY};"))
        layout.addWidget(_label(
            "Copies everything that can be read to an image file on another disk, leaving the damaged areas for "
            "last. The image needs as much free space as the whole disk." if rescue else
            "Reads the whole disk and shows which areas are good, slow or unreadable. Nothing is written to the "
            "disk. A large disk takes hours."))

        form = QHBoxLayout()
        form.setSpacing(10)
        if rescue:
            self.image_edit = QLineEdit()
            self.image_edit.setPlaceholderText("Image file on another disk")
            browse = QPushButton("Browse…")
            browse.setAutoDefault(False)
            browse.clicked.connect(self._browse)
            form.addWidget(self.image_edit, 1)
            form.addWidget(browse)
            layout.addLayout(form)
            form = QHBoxLayout()
            form.setSpacing(10)
            self.retries_spin = QSpinBox()
            self.retries_spin.setRange(0, 10)
            self.retries_spin.setValue(3)
            form.addWidget(_label("Retries for unreadable areas"))
            form.addWidget(self.retries_spin)
        else:
            self.max_errors_spin = QSpinBox()
            self.max_errors_spin.setRange(1, 1_000_000)
            self.max_errors_spin.setValue(control.DEFAULT_MAX_ERRORS)
            form.addWidget(_label("Stop after this many unreadable blocks"))
            form.addWidget(self.max_errors_spin)
        layout.addLayout(form)
        if not rescue:
            self.force_check = QCheckBox("Scan even if S.M.A.R.T. says to rescue the data first")
            layout.addWidget(self.force_check)

        self.error_lbl = _label("", f"color: {RED};")
        self.error_lbl.setVisible(False)
        layout.addWidget(self.error_lbl)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self.reject)
        self.start_btn = QPushButton("Start Rescue" if rescue else "Start Scan")
        self.start_btn.setObjectName("PrimaryButton")
        self.start_btn.setAutoDefault(False)
        self.start_btn.clicked.connect(self._start)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.start_btn)
        layout.addLayout(buttons)

        reason = unsupported_reason(disk) or elevate.unavailable_reason()
        if reason:
            self._show_error(reason)
            self.start_btn.setEnabled(False)
        else:
            self._set_busy(True)
            self._run(control.look, self._looked, self._look_failed, disk.device_path, disk.size_bytes)

    def _looked(self, identity):
        self._identity = identity
        self._set_busy(False)

    def _look_failed(self, error: str):
        self._set_busy(False)
        self.start_btn.setEnabled(False)
        self._show_error(error)

    def options(self) -> dict:
        if self.kind == "rescue":
            return {"image": self.image_edit.text().strip(), "retries": self.retries_spin.value()}
        return {"max_errors": self.max_errors_spin.value(), "force": self.force_check.isChecked()}

    def _browse(self):
        path, _ = QFileDialog.getSaveFileName(self, "Image file", self.image_edit.text() or os.path.expanduser("~"),
                                              "Disk images (*.img);;All files (*)")
        if path:
            self.image_edit.setText(path)

    def _show_error(self, text: str):
        self.error_lbl.setText(text)
        self.error_lbl.setVisible(bool(text))

    def _set_busy(self, busy: bool):
        self._busy = busy
        self.start_btn.setEnabled(not busy)
        self.cancel_btn.setEnabled(not busy)

    def _start(self):
        if self._busy:
            return
        options = self.options()
        if self.kind == "rescue" and not os.path.isabs(options["image"]):
            self._show_error("Choose the image file, with its full path.")
            return
        self._show_error("")
        self._set_busy(True)
        self._run(control.start, self._started, self._failed, self.kind, self.disk.device_path, options,
                  self._jobs_dir, self._identity)

    def _started(self, job: Job):
        self.job = job
        self._set_busy(False)
        self.accept()

    def _failed(self, error: str):
        self._set_busy(False)
        self._show_error(error)

    def reject(self):
        if not self._busy:  # the password dialog is open: its answer still has to arrive
            super().reject()


class JobsWindow(QDialog):
    """All jobs, newest first, and the details of the selected one."""

    jobs_changed = Signal(int)  # how many are active

    COLUMNS = ["Started", "Type", "Model", "Status", "Done", "Verdict"]

    def __init__(self, run: Callable, parent=None, jobs_dir: Optional[str] = None):
        super().__init__(parent)
        self._run, self._jobs_dir = run, jobs_dir
        self._jobs: dict = {}
        self._current: Optional[str] = None
        self._loading = self._again = self._busy = False
        self.setWindowTitle("Disk Jobs")
        self.resize(980, 680)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._on_selected)
        layout.addWidget(self.table, 1)

        self.title_lbl = _label("", "font-size: 17px; font-weight: bold; color: #f0f6fc;")
        self.status_lbl = _label()
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.zone_map = ZoneMap()
        self.legend_lbl = QLabel("&nbsp;&nbsp; ".join(
            f"<span style='color:{ZONE_COLORS[z] if z else GREY}'>■</span> {name}" for z, name in ZONE_NAMES.items()))
        self.legend_lbl.setStyleSheet(f"font-size: 13px; color: {GREY}; background: transparent;")
        self.details_lbl = _label()
        self.verdict_lbl = _label()
        self.reasons_lbl = _label()
        self.warnings_lbl = _label("", f"color: {YELLOW};")
        for widget in (self.title_lbl, self.status_lbl, self.bar, self.zone_map, self.legend_lbl,
                       self.details_lbl, self.verdict_lbl, self.reasons_lbl, self.warnings_lbl):
            layout.addWidget(widget)

        row = QHBoxLayout()
        self.folder_btn = QPushButton("Open Results Folder")
        self.folder_btn.clicked.connect(self._open_folder)
        self.stop_btn = QPushButton("Stop…")
        self.stop_btn.clicked.connect(self._stop)
        self.resume_btn = QPushButton("Resume")
        self.resume_btn.setObjectName("AccentButton")
        self.resume_btn.clicked.connect(self._resume)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        row.addWidget(self.folder_btn)
        row.addStretch()
        for button in (self.stop_btn, self.resume_btn, close):
            row.addWidget(button)
        for button in (self.folder_btn, self.stop_btn, self.resume_btn, close):
            button.setAutoDefault(False)
        layout.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self.refresh)
        self._render()

    # ---------------- loading

    def follow(self):
        """Refresh now and every 2 seconds, also while hidden: the main window shows the count."""
        self._timer.start()
        self.refresh()

    def stop_following(self):
        self._timer.stop()

    def show_job(self, job_id: Optional[str] = None):
        if job_id:
            self._current = job_id
        self.show()
        self.raise_()
        self.activateWindow()
        self.follow()

    def refresh(self):
        if self._loading:
            self._again = True  # what is being read may be older than this request
            return
        self._loading = True
        self._run(load_statuses, self._loaded, self._load_failed, self._jobs_dir)

    def _load_failed(self, error: str):
        self._loading = self._again = False
        self.status_lbl.setText(f"Could not read the jobs: {error}")

    def _loaded(self, found: List[tuple]):
        self._loading = False
        self._jobs = {job.job_id: (job, data) for job, data in found}
        active = sum(data["status"] in ACTIVE for _, data in found)
        self._timer.setInterval(2000 if active or self.isVisible() else 15000)
        self.jobs_changed.emit(active)
        if self._again:
            self._again = False
            self.refresh()
        elif self._current not in self._jobs:
            self._current = next(iter(self._jobs), None)
        self._render()

    # ---------------- rendering

    def _render(self):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._jobs))
        for row, (job_id, (job, data)) in enumerate(self._jobs.items()):
            status, color = STATUS_TEXT.get(data["status"], (data["status"], RED))
            verdict, verdict_color = VERDICT_TEXT.get(data["verdict"], ("", GREY))
            done = "" if data["percent"] is None else f"{data['percent']:.1f}%"
            cells = [(time.strftime("%Y-%m-%d %H:%M", time.localtime(job.created)), None),
                     ("Scan" if job.kind == "scan" else "Rescue", None), (job.identity.model or "Unknown", None),
                     (status, color), (done, None), (verdict, verdict_color)]
            for column, (text, colour) in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, job_id)
                if colour:
                    item.setForeground(QColor(colour))
                self.table.setItem(row, column, item)
            if job_id == self._current:
                self.table.selectRow(row)
        self.table.blockSignals(False)
        self._render_details()

    def _render_details(self):
        job, data = self._jobs.get(self._current, (None, None))
        parts = (self.status_lbl, self.bar, self.zone_map, self.legend_lbl, self.details_lbl, self.verdict_lbl,
                 self.reasons_lbl, self.warnings_lbl, self.folder_btn, self.stop_btn, self.resume_btn)
        for widget in parts:
            widget.setVisible(job is not None)
        if job is None:
            self.title_lbl.setText("No jobs yet. Select a local disk and choose Surface Scan or Rescue to Image.")
            return
        disk = job.identity
        self.title_lbl.setText(f"{'Surface scan' if job.kind == 'scan' else 'Rescue'} of {disk.model or 'unknown model'}"
                               f" ({report.human(disk.size_bytes)}), serial {disk.serial or 'unknown'}")
        text, color = STATUS_TEXT.get(data["status"], (data["status"], RED))
        message = f": {data['message']}" if data.get("message") else ""
        temperature = f"  ·  {data['temperature_c']} °C" if data.get("temperature_c") is not None else ""
        self.status_lbl.setText(f"{text}{message}{temperature}")
        self.status_lbl.setStyleSheet(f"font-size: 14px; background: transparent; color: {color};")
        self.bar.setValue(int((data["percent"] or 0) * 10))
        self.bar.setFormat("" if data["percent"] is None else f"{data['percent']:.1f}%")
        zones = (data.get("scan") or {}).get("zones") or []
        self.zone_map.set_zones(zones)
        self.zone_map.setVisible(bool(zones))
        self.legend_lbl.setVisible(bool(zones))
        self.details_lbl.setText("\n".join(report.details(data)))
        verdict = data["verdict"]
        self.verdict_lbl.setVisible(bool(verdict))
        if verdict:
            name, color = VERDICT_TEXT.get(verdict, (verdict, RED))
            self.verdict_lbl.setText(f"Verdict: {name}")
            self.verdict_lbl.setStyleSheet(
                f"font-size: 16px; font-weight: bold; background: transparent; color: {color};")
        self.reasons_lbl.setText("\n".join(f"•  {reason}" for reason in data["reasons"]))
        self.reasons_lbl.setVisible(bool(data["reasons"]))
        warnings = data.get("warnings") or []
        self.warnings_lbl.setText("\n".join(warnings))
        self.warnings_lbl.setVisible(bool(warnings))
        active = data["status"] in ACTIVE
        self.stop_btn.setVisible(active)
        self.resume_btn.setVisible(not active and data["status"] != "completed")
        self.stop_btn.setEnabled(not self._busy)
        self.resume_btn.setEnabled(not self._busy)

    def _on_selected(self):
        items = self.table.selectedItems()
        if items:
            self._current = items[0].data(Qt.UserRole)
            self._render_details()

    # ---------------- actions

    def _selected(self) -> Optional[Job]:
        return self._jobs[self._current][0] if self._current in self._jobs else None

    def _open_folder(self):
        job = self._selected()
        if job:
            QDesktopServices.openUrl(QUrl.fromLocalFile(job.folder))

    def _act(self, fn: Callable, *args):
        self._busy = True
        self._render_details()
        self._run(fn, self._acted, self._action_failed, *args)

    def _acted(self, _result):
        self._busy = False
        self.refresh()
        self._render_details()

    def _action_failed(self, error: str):
        self._busy = False
        self._render_details()
        QMessageBox.warning(self, "Disk Jobs", error)

    def _stop(self):
        job = self._selected()
        if job is None or self._busy:
            return
        reply = QMessageBox.question(
            self, "Stop Job", "Stop this job? You can resume it later from the same point.\n\n"
            "A damaged disk can take a few minutes to answer.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.Yes:
            self._act(control.cancel, job)

    def _resume(self):
        job = self._selected()
        if job is None or self._busy:
            return
        reason = elevate.unavailable_reason()
        if reason:
            QMessageBox.warning(self, "Disk Jobs", reason)
            return
        limit = None
        if self._jobs[job.job_id][1]["status"] == "stopped_errors":
            current = int(job.options.get("max_errors", control.DEFAULT_MAX_ERRORS))
            limit, ok = QInputDialog.getInt(
                self, "Resume Scan", "This disk already reached its error limit. Rescuing the data first is safer.\n\n"
                "New limit of unreadable blocks:", current * 2, current + 1, 10_000_000)
            if not ok:
                return
        self._act(control.resume, job, limit)
