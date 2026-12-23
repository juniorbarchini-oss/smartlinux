# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""summary.md: what a person (or an agent) reads first in a job folder."""

from __future__ import annotations

import time
from typing import Optional

from smartlinux.core.models import DiskInfo
from smartlinux.engine import guards
from smartlinux.engine.jobs import Job
from smartlinux.engine.verdict import Verdict


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.2f} TB"


def percent(data: dict) -> Optional[float]:
    """How much of the disk was examined (scan) or tried (rescue)."""
    found = data.get("scan")
    if found and found.get("size_bytes"):
        return 100.0 * found["offset"] / found["size_bytes"]
    found = data.get("rescue")
    if found and found.get("size_bytes"):
        return 100.0 * (found["size_bytes"] - found["non_tried"]) / found["size_bytes"]
    return None


def details(data: dict) -> list:
    lines = []
    found = data.get("scan")
    if found:
        lines.append(f"Read {human(found['bytes_read'])} of {human(found['size_bytes'])}")
        lines.append(f"Unreadable 4 KiB blocks: {len(found['bad_blocks'])}")
        lines.append(f"Slow chunks: {found['slow_count']} of {found['chunks_read']}")
        if found["elapsed"] > 0:
            lines.append(f"Average speed: {human(found['bytes_read'] / found['elapsed'])}/s")
    found = data.get("rescue")
    if found and "rescued" in found:
        lines.append(f"Rescued {human(found['rescued'])} of {human(found['size_bytes'])}")
        left = found["non_tried"] + found["non_trimmed"] + found["non_scraped"]
        lines.append(f"Unreadable: {human(found['bad'])}; still to try: {human(left)}")
    return lines


def summary(job: Job, status: str, message: str, found: Verdict, data: dict, warnings: list,
            before: Optional[DiskInfo], after: Optional[DiskInfo]) -> str:
    disk = job.identity
    out = [
        f"# {job.kind.capitalize()} of {disk.model or 'unknown model'} ({human(disk.size_bytes)})", "",
        f"**Verdict: {found.level}.** {found.headline}.", "",
        *(f"- {reason}" for reason in found.reasons), "",
        "## Job", "",
        f"- Status: {status}" + (f" ({message})" if message else ""),
        f"- Disk: {job.device_path}, serial {disk.serial or 'unknown'}",
        f"- Created: {time.strftime('%Y-%m-%d %H:%M:%S %z', time.localtime(job.created))}",
    ]
    if job.options.get("image"):
        out.append(f"- Image: {job.options['image']}")
    out += [f"- {line}" for line in details(data)]
    if before is not None and after is not None:
        out += ["", "## SMART before and after", "", *(f"- {line}" for line in guards.summarize(before, after))]
    if warnings:
        out += ["", "## Warnings", "", *(f"- {text}" for text in warnings)]
    return "\n".join(out) + "\n"


def damaged_files(found: dict) -> str:
    """damaged-files.txt: what to look for in a backup, or to accept as lost."""
    if not found["missing"]:
        return "The whole disk was copied: no file is damaged.\n"
    out = [f"Not copied: {human(found['missing'])}"]
    for number, volume in enumerate(found["volumes"], 1):
        out += ["", f"Volume {number}: {volume['type']}, {human(volume['size'])}, "
                    f"not copied: {human(volume['missing'])}"]
        if volume.get("skipped"):
            out.append(f"  Not examined: {volume['skipped']}")
        if "damaged" not in volume:
            continue
        damaged = volume["damaged"]
        out.append(f"  Files examined: {volume['files']}; damaged: {sum(not d['folder'] for d in damaged)}")
        out += [f"  {human(d['lost'])} lost of {human(d['size'])}  {d['path']}" if not d["folder"] else
                f"  Damaged folder, some of its files may be missing here: {d['path']}" for d in damaged]
        rest = volume["missing"] - sum(d["lost"] for d in damaged)
        if rest > 0:
            out.append(f"  {human(rest)} outside these files: free space, or structures of the file system")
        if not volume.get("folders_checked", True):
            out.append(f"  Damaged folders cannot be detected on {volume['type']}")
        out += [f"  Unknown ({u['reason']}): {u['path']}" for u in volume["unknown"]]
    covered = sum(volume["missing"] for volume in found["volumes"])
    if covered < found["missing"]:
        out += ["", f"{human(found['missing'] - covered)} outside every volume"]
    return "\n".join(out) + "\n"
