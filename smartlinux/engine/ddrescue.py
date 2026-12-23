# Copied from smartlinux-tui by tools/sync_engine.py. Change it there, not here.
"""GNU ddrescue argv builder for read-only-source disk rescues.

Official GNU ddrescue manual:
https://www.gnu.org/software/ddrescue/manual/ddrescue_manual.html

Options used (checked against the manual's "Invoking ddrescue" section):
- ``-d`` (``--idirect``): use direct disc access for the input file, bypassing
  the kernel cache so reads go directly to the device.
- ``-n`` (``--no-scrape``): skip the scraping phase on pass 1 so all
  easy-to-read data is rescued quickly before spending time on damaged sectors.
- ``-r<n>`` (``--retry-passes=<n>``): exit after ``n`` retry passes over bad
  sectors (manual accepts 0 to disable retries, -1 for infinity; this module
  bounds ``n`` to 0..10 to avoid hammering a failing disk indefinitely).

- ``-b`` (``--sector-size``): direct reads must be whole logical sectors (4Kn disks need 4096).
- ``-A -M``: after the disk vanished mid-copy, try again everything that was marked as failed.
- ``--continue-on-errno``: Linux reports a bad sector as ENODATA on direct reads, and ddrescue only
  expects EIO. Older versions lack the option, so the caller checks ``--help`` first.

- ``--mapfile-interval``: save the map every 5 s and sync it every 30 s, so a power cut loses little.

``-f`` / ``--force`` is NEVER passed: the output is always a regular image
file, never a block device.
"""

from __future__ import annotations

import errno
import os

from smartlinux.engine.guards import DEVICE_RE

MIN_RETRIES = 0
MAX_RETRIES = 10
# Same meaning as scan.MEDIA_ERRNOS; EIO is already non-fatal for ddrescue.
CONTINUE_ERRNOS = (errno.ENODATA, errno.EILSEQ, errno.EREMOTEIO, errno.ETIMEDOUT)


def _validate_abs_path(path: str, label: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError(f"{label} must be a non-empty path string")
    if "\x00" in path:
        raise ValueError(f"{label} must not contain NUL bytes")
    if not os.path.isabs(path):
        raise ValueError(f"{label} must be an absolute path: {path!r}")
    return path


def rescue_commands(
    device_path: str,
    image_path: str,
    map_path: str,
    retries: int = 3,
    *,
    sector_size: int = 512,
    try_again: bool = False,
    continue_on_errno: bool = False,
    frequent_map: bool = False,
) -> list[list[str]]:
    """Return the two-pass GNU ddrescue argv lists for rescuing ``device_path``.

    Pass 1 copies all readily readable areas without scraping (``-d -n``).
    Pass 2 scrapes and retries bad sectors up to ``retries`` passes (``-d -r<n>``).
    """
    if not isinstance(device_path, str) or not DEVICE_RE.match(device_path):
        raise ValueError(f"{device_path!r} is not a valid whole physical disk")
    if isinstance(retries, bool) or not isinstance(retries, int):
        raise ValueError(f"retries must be an integer, got {retries!r}")
    if not (MIN_RETRIES <= retries <= MAX_RETRIES):
        raise ValueError(
            f"retries must be between {MIN_RETRIES} and {MAX_RETRIES}, got {retries}"
        )

    if sector_size not in (512, 1024, 2048, 4096):
        raise ValueError(f"unsupported sector size {sector_size!r}")

    img = _validate_abs_path(image_path, "image_path")
    mp = _validate_abs_path(map_path, "map_path")
    norm_img = os.path.normpath(img)
    norm_mp = os.path.normpath(mp)
    norm_dev = os.path.normpath(device_path)

    if norm_img == norm_mp:
        raise ValueError("image_path and map_path must be different files")
    if norm_img == norm_dev or norm_mp == norm_dev:
        raise ValueError("image_path and map_path must not be the source device")

    common = ["ddrescue", "-d"]
    if sector_size != 512:
        common.append(f"-b{sector_size}")
    if continue_on_errno:
        common.append("--continue-on-errno=" + ",".join(map(str, CONTINUE_ERRNOS)))
    if frequent_map:
        common.append("--mapfile-interval=5s,30s")
    again = ["-A", "-M"] if try_again else []
    if try_again:
        retries = max(1, retries)  # -M does not reset every failed block: the rest needs a retry pass
    return [
        [*common, "-n", *again, device_path, img, mp],
        [*common, f"-r{retries}", device_path, img, mp],
    ]
