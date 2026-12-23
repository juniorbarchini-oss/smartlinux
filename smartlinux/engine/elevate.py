"""How this program gets root for the worker: pkexec and a root-owned helper.

The helper exists only in installed copies. A source checkout or a portable binary is writable by
the user, so it must never run as root; there, scan and rescue explain that and stay disabled.
"""

from __future__ import annotations

import os
import shutil

HELPER = "/usr/lib/smartlinux/disk-job-helper"
LAUNCH_TIMEOUT = 300  # the password dialog waits for a person


def unavailable_reason() -> str:
    """Empty when jobs can be started."""
    if not os.access(HELPER, os.X_OK):
        return ("Surface scan and rescue need SmartLinux installed as a system package (or with install.sh): "
                "the part that runs as administrator is not present in this copy.")
    if not shutil.which("pkexec"):
        return "Surface scan and rescue need pkexec (package `polkit`, or `pkexec` on Debian and Ubuntu)."
    return ""


def worker_command(folder: str) -> list:
    return ["pkexec", HELPER, folder]
