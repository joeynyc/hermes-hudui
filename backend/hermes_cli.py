"""Shared `hermes --version` probe.

The CLI can take seconds to start, so its answer is reused by every caller.
Only successful answers are cached; a missing or failing CLI is always rechecked.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future

# (status, path, version)
CliInfo = tuple[str, str, str]
# (path, resolved path, mtime, size) of the launcher
_Key = tuple[str, str, int, int]

# An editable or git install can be upgraded without touching the launcher, so
# a cached answer is also rechecked once it is this old (seconds).
VERSION_TTL = 300

_NOT_FOUND: CliInfo = ("broken", "", "hermes CLI not found")

_lock = threading.Lock()
_cached: tuple[_Key, CliInfo, float] | None = None
_inflight: tuple[_Key, Future[CliInfo]] | None = None
_update_process: subprocess.Popen | None = None


def hermes_cli_info() -> CliInfo:
    """Return the CLI's status, path and version, waiting for a probe if needed."""
    found = _lookup()
    return found.result() if isinstance(found, Future) else found


def prefetch_hermes_cli_info() -> None:
    """Start a probe if one is needed, without waiting for it."""
    _lookup()


def clear_hermes_cli_info() -> None:
    """Forget the cached answer and disown any probe that is still running."""
    with _lock:
        _clear_locked()


def clear_hermes_cli_info_after(process: subprocess.Popen) -> None:
    """Forget answers obtained before ``process`` (a CLI update) has exited."""
    global _update_process
    with _lock:
        _update_process = process


def _clear_locked() -> None:
    global _cached, _inflight
    _cached = None
    _inflight = None


def _lookup() -> CliInfo | Future[CliInfo]:
    """Return a cached answer, or the future of the one probe callers share."""
    global _inflight, _update_process
    path = shutil.which("hermes")
    if not path:
        return _NOT_FOUND
    try:
        stat = os.stat(path)
    except OSError:
        return _NOT_FOUND
    key = (path, os.path.realpath(path), stat.st_mtime_ns, stat.st_size)

    with _lock:
        if _update_process is not None and _update_process.poll() is not None:
            _update_process = None
            _clear_locked()

        cached = _cached if _cached is not None and _cached[0] == key else None
        if cached and time.monotonic() - cached[2] < VERSION_TTL:
            return cached[1]

        if _inflight is None or _inflight[0] != key:
            future: Future[CliInfo] = Future()
            threading.Thread(target=_probe, args=(key, future), daemon=True).start()
            _inflight = (key, future)
        # An expired answer is served once more while the probe replaces it.
        return cached[1] if cached else _inflight[1]


def _probe(key: _Key, future: Future[CliInfo]) -> None:
    global _cached, _inflight
    info = _run_version(key[0])
    with _lock:
        # Skip if the cache was cleared or the launcher changed meanwhile.
        if _inflight is not None and _inflight[1] is future:
            _inflight = None
            _cached = (key, info, time.monotonic()) if info[0] == "ok" else None
    future.set_result(info)


def _run_version(path: str) -> CliInfo:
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
