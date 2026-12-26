"""Shared `hermes --version` probe.

The CLI can take seconds to start, so a successful answer is reused for as long
as any other HUD cache entry. A missing or failing CLI is never cached.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

from .cache import DEFAULT_TTL

_lock = threading.Lock()  # held while probing, so there is one probe at a time
# (launcher identity, (status, path, version), started, finished)
_last: tuple[tuple, tuple[str, str, str], float, float] | None = None
_cleared_at = 0.0


def hermes_cli_info() -> tuple[str, str, str]:
    """Return the CLI's status, path and version."""
    global _last
    path = shutil.which("hermes")
    if not path:
        return "broken", "", "hermes CLI not found"
    try:
        stat = os.stat(path)
    except OSError:
        return "broken", "", "hermes CLI not found"
    identity = (path, os.path.realpath(path), stat.st_mtime_ns, stat.st_size)

    arrived = time.monotonic()
    with _lock:
        now = time.monotonic()
        if _last is not None:
            last_identity, info, started, finished = _last
            fresh = info[0] == "ok" and now - started < DEFAULT_TTL
            # Whoever waited for a probe shares its answer, even a failure.
            if (
                last_identity == identity
                and started >= _cleared_at
                and (fresh or finished >= arrived)
            ):
                return info
        info = _run_version(path)
        _last = (identity, info, now, time.monotonic())
        return info


def clear_hermes_cli_info() -> None:
    """Ignore every answer from a probe that has already started."""
    global _cleared_at
    _cleared_at = time.monotonic()


def _run_version(path: str) -> tuple[str, str, str]:
    try:
        result = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "warning", path, "version check failed"
    version = (result.stdout or result.stderr).strip()
    if result.returncode == 0:
        return "ok", path, version or "version unavailable"
    return "warning", path, version or "version check failed"
