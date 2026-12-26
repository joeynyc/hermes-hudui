"""Intelligent caching for Hermes HUD collectors.

Caches expensive operations with automatic invalidation when files change.
"""

from __future__ import annotations

import functools
import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")

# In-memory cache storage: key -> (result, signature, time the compute started)
_cache_store: dict[str, tuple[Any, tuple, float]] = {}
_computing: set[str] = set()  # keys being computed; a clear removes them
_store_lock = threading.Lock()  # guards the two above, never held while computing
_key_locks: dict[str, threading.Lock] = {}

DEFAULT_TTL = 30  # seconds
# Backstop for results that depend on nothing but the files being monitored.
FILE_ONLY_TTL = 600
SETTLE_SECONDS = 2


def _file_signature(path: str | Path | os.DirEntry) -> tuple | None:
    """Identify a file's current content without reading it; None if missing.

    The last item turns True once the file has been quiet for a moment. A write
    can follow a read without moving the mtime (coarse filesystem clocks, or
    SQLite publishing a commit just after writing its WAL), so what was read
    while the file was still changing is read once more afterwards.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    settled = abs(time.time() - st.st_mtime) >= SETTLE_SECONDS
    return st.st_mtime_ns, st.st_size, st.st_ino, settled


def _database_signature(path: str) -> tuple:
    """Signature that moves on every commit, including those only in the WAL."""
    # SQLite puts the WAL next to the real file when the database is a symlink.
    wal = _file_signature(os.path.realpath(path) + "-wal")
    # Opening a database creates an empty WAL and closing it removes the file:
    # no WAL and an empty one both mean that everything is in the main file.
    return _file_signature(path), wal if wal and wal[1] else None


def _dir_signature(path: str | Path) -> int:
    """Signature of every file below a directory (symlinked ones not entered)."""
    files = []
    pending = [os.fspath(path)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file():
                        files.append((entry.path, _file_signature(entry)))
        except OSError:
            continue
    files.sort()
    # Hashed because the list can be long (all of HERMES_HOME for profiles).
    return hash((_file_signature(path), tuple(files)))


def _signature(file_paths: Iterable[str | Path], dir_paths: Iterable[str | Path]) -> tuple:
    files = [os.fspath(p) for p in file_paths]
    return (
        *(_database_signature(p) if p.endswith(".db") else _file_signature(p) for p in files),
        *(_dir_signature(p) for p in dir_paths),
    )


def cache_with_mtime(
    *file_paths: str | Path,
    ttl: int = DEFAULT_TTL,
    dir_paths: tuple[str | Path, ...] = (),
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator that caches function results, invalidating when files change.

    Args:
        *file_paths: Files to monitor for changes
        ttl: Cache time-to-live in seconds (even if files unchanged)
        *dir_paths: Directories to monitor recursively

    Example:
        @cache_with_mtime("~/.hermes/state.db", ttl=60)
        def collect_sessions(hermes_dir: str) -> SessionsState:
            ...

        @cache_with_mtime(dir_paths=("~/.hermes/skills",), ttl=300)
        def collect_skills(hermes_dir: str) -> SkillsState:
            ...
    """

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> T:
            # Build cache key from function name + args
            args_key = str(args) + str(sorted(kwargs.items()))
            cache_key = (
                f"{func.__name__}:{hashlib.sha256(args_key.encode()).hexdigest()[:16]}"
            )

            return get_cached_or_compute(
                cache_key,
                lambda: func(*args, **kwargs),
                file_paths=[os.path.expanduser(p) for p in file_paths],
                dir_paths=[os.path.expanduser(p) for p in dir_paths],
                ttl=ttl,
            )

        # Expose cache management for testing/debugging
        wrapper._cache_key_prefix = func.__name__  # type: ignore
        wrapper._cache_clear = lambda: clear_cache_prefixes((func.__name__,))  # type: ignore

        return wrapper

    return decorator


def clear_cache_prefixes(prefixes: set[str] | list[str] | tuple[str, ...]) -> int:
    """Clear cache entries for collector key prefixes."""
    normalized = {prefix.strip() for prefix in prefixes if prefix.strip()}
    with _store_lock:
        to_remove = [
            key for key in _cache_store
            if key.split(":", 1)[0] in normalized
        ]
        for key in to_remove:
            del _cache_store[key]
        _computing.difference_update(
            [key for key in _computing if key.split(":", 1)[0] in normalized]
        )
    return len(to_remove)


def clear_cache() -> int:
    """Clear entire cache. Returns count cleared."""
    with _store_lock:
        count = len(_cache_store)
        _cache_store.clear()
        _computing.clear()
    return count


def get_cache_stats() -> dict[str, Any]:
    """Get cache statistics for monitoring."""
    now = time.time()
    entries = []
    with _store_lock:
        stored = list(_cache_store.items())
    for key, (_, _, timestamp) in stored:
        entries.append(
            {
                "key": key,
                "age_seconds": now - timestamp,
            }
        )
    return {
        "total_entries": len(stored),
        "entries": sorted(entries, key=lambda x: x["age_seconds"], reverse=True),
    }


def get_cached_or_compute(
    cache_key: str,
    compute_fn: Callable[[], T],
    file_paths: list[str | Path] = None,
    dir_paths: list[str | Path] = None,
    ttl: int | Callable[[T], int] = DEFAULT_TTL,
) -> T:
    """Get cached result or compute it. For use with dynamic paths.

    Each key is computed by one thread at a time. Others asking for it wait and
    share the result, unless a file changed after that compute started.

    Args:
        cache_key: Unique key for this cache entry
        compute_fn: Function that returns the computed value
        file_paths: Files to monitor for changes (``*.db`` includes the WAL)
        dir_paths: Directories to monitor recursively
        ttl: Cache time-to-live in seconds, or a function of the result

    Example:
        def collect_sessions(hermes_dir: str) -> SessionsState:
            db_path = Path(hermes_dir) / "state.db"

            def _compute() -> SessionsState:
                # ... expensive SQLite queries ...
                return SessionsState(...)

            return get_cached_or_compute(
                f"sessions:{hermes_dir}",
                _compute,
                file_paths=[db_path],
                ttl=30
            )
    """
    file_paths = file_paths or []
    dir_paths = dir_paths or []

    def is_fresh(entry: tuple[T, tuple, float]) -> bool:
        result, stored_signature, timestamp = entry
        max_age = ttl(result) if callable(ttl) else ttl
        return stored_signature == signature and time.time() - timestamp < max_age

    requested = started = time.time()
    signature = _signature(file_paths, dir_paths)
    entry = _cache_store.get(cache_key)
    if entry and is_fresh(entry):
        return entry[0]

    key_lock = _key_locks.setdefault(cache_key, threading.Lock())
    waited = not key_lock.acquire(blocking=False)
    if waited:
        key_lock.acquire()
    try:
        entry = _cache_store.get(cache_key)
        # Computed entirely after this request came in: current by definition,
        # even if the files keep changing or the compute outlasted its TTL.
        if entry and entry[2] > requested:
            return entry[0]
        if waited:
            started = time.time()
            signature = _signature(file_paths, dir_paths)
        if entry and is_fresh(entry):
            return entry[0]

        with _store_lock:
            _computing.add(cache_key)
        try:
            result = compute_fn()
            with _store_lock:
                # Not if the cache was cleared meanwhile: this may predate that.
                if cache_key in _computing:
                    _cache_store[cache_key] = (result, signature, started)
        finally:
            with _store_lock:
                _computing.discard(cache_key)
        return result
    finally:
        key_lock.release()
