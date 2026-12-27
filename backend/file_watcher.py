"""File watcher service for Hermes HUD.

Watches ~/.hermes/ directory for changes and broadcasts updates via WebSocket.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Callable

from watchfiles import Change, DefaultFilter, watch

from .cache import clear_cache, clear_cache_prefixes
from .collectors.utils import database_signature, default_hermes_dir
from .websocket_manager import ws_manager

logger = logging.getLogger(__name__)

# Map file patterns to data types for targeted cache invalidation
FILE_PATTERNS = {
    "state.db": ["sessions", "patterns", "timeline", "messages", "chat"],
    "MEMORY.md": ["memory"],
    "USER.md": ["user", "memory"],
    "config.yaml": ["config", "profiles", "health"],
    "SKILL.md": ["skills"],
    "jobs.json": ["cron"],
    "projects.db": ["projects"],
    "notepad.db": ["cron"],
    "executions.db": ["cron"],
    ".env": ["health", "profiles"],
    "SOUL.md": ["profiles"],
    "models_dev_cache.json": ["model-info", "health"],
}

# Directory patterns
DIR_PATTERNS = {
    "skills": ["skills"],
    "profiles": ["profiles"],
    "projects": ["projects"],
    "memories": ["memory", "user"],
    "cron": ["cron"],
    "logs": ["health", "gateway", "sudo"],
    "plugins": ["plugins", "health"],
}

# Collector cache keys affected by each watcher data type. Data types without
# cached collectors intentionally clear nothing; unknown generic changes still
# fall back to a full clear for correctness.
CACHE_PREFIXES_BY_DATA_TYPE = {
    "sessions": {"sessions"},
    "patterns": {"patterns"},
    "config": {"providers", "gateway", "model_info"},
    "profiles": {"providers", "gateway", "model_info"},
    "skills": {"skills"},
    "health": {"providers", "gateway", "model_info", "models_dev_cache"},
    "model-info": {"model_info", "models_dev_cache", "providers"},
    "providers": {"providers", "model_info", "models_dev_cache"},
    "gateway": {"gateway"},
}


def _invalidate_cache_for(data_types: set[str]) -> int:
    """Invalidate only collectors affected by known change types."""
    if "state" in data_types:
        return clear_cache()
    prefixes = {
        prefix
        for data_type in data_types
        for prefix in CACHE_PREFIXES_BY_DATA_TYPE.get(data_type, set())
    }
    return clear_cache_prefixes(prefixes)


MIN_BROADCAST_INTERVAL = 5.0  # seconds, per data type


def _force_polling() -> bool:
    """Use polling only when explicitly requested for a network/shared filesystem."""
    value = os.environ.get("HERMES_HUD_FORCE_POLLING", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _detect_change_type(path: Path) -> list[str]:
    """Determine what data types changed based on file path."""
    path_str = str(path)
    name = path.name

    # Check file patterns
    if name in FILE_PATTERNS:
        return FILE_PATTERNS[name]

    # Check directory patterns
    for dir_name, data_types in DIR_PATTERNS.items():
        if f"/{dir_name}/" in path_str or path_str.endswith(f"/{dir_name}"):
            return data_types

    # Check for specific file types
    if name.endswith(".db"):
        return ["sessions", "patterns"]
    if name == "snapshots.json":
        return ["snapshots"]

    return ["state"]  # Generic fallback


# SQLite files that churn constantly during agent activity. Excluding them
# avoids a tight polling loop on multi-hundred-MB DBs (see issue #22).
_STATE_DB_NAMES = frozenset(
    {"state.db", "state.db-wal", "state.db-shm", "state.db-journal"}
)


def _is_kept(path: Path, data_types: list[str]) -> bool:
    """Whether a change is announced late rather than not at all when throttled.

    Not for logs and other files that running agents write all the time: the
    next write announces them, and more broadcasts would mean more refetches.
    """
    return path.name in FILE_PATTERNS or data_types in (
        DIR_PATTERNS[name] for name in ("skills", "memories", "cron", "plugins")
    )


def _should_ignore(path: Path) -> bool:
    """Check if file should be ignored."""
    name = path.name
    # Ignore temporary files, swap files, etc.
    ignore_patterns = (
        ".tmp",
        ".temp",
        ".swp",
        ".swo",
        ".~",
        ".lock",
        "__pycache__",
        ".pyc",
    )
    if any(name.endswith(p) or p in name for p in ignore_patterns):
        return True
    # Ignore hidden files
    if name.startswith(".") and name not in {".env", ".hermes"}:
        return True
    return False


def _is_caused_by_reading(change: Change, path: str) -> bool:
    """Whether a SQLite reader, such as the HUD itself, can cause this change.

    Reading a WAL database rewrites its -shm file and can create or remove both
    side files, which polling also reports as a change of their folder. A real
    write changes the database itself or leaves data in the -wal file, and any
    other file added to or removed from a folder is reported by its own name.
    """
    if path.endswith(".db-wal"):
        try:
            return os.path.getsize(path) == 0
        except OSError:
            return True  # removed, after its data went into the database
    if path.endswith(".db-shm"):
        return True
    return change is Change.modified and os.path.isdir(path)


class _HermesFilter(DefaultFilter):
    """DefaultFilter that also drops high-churn SQLite files at the watchfiles
    layer, so they don't even generate change events to process."""

    def __call__(self, change: Change, path: str) -> bool:
        name = os.path.basename(path)
        if name in _STATE_DB_NAMES or _is_caused_by_reading(change, path):
            return False
        return super().__call__(change, path)


STATE_DB_CHECK_INTERVAL = 0.5  # seconds
MIN_SESSIONS_ANNOUNCE_INTERVAL = 2.0  # seconds


class FileWatcherService:
    """Service that watches Hermes data directory for changes."""

    def __init__(self, hermes_dir: str | None = None):
        self.hermes_dir = Path(default_hermes_dir(hermes_dir))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._state_db_task: asyncio.Task | None = None
        self._on_change: Callable[[list[str], Path], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._next_broadcast: dict[str, float] = {}
        # Changes made too soon after a broadcast: data type -> a changed file
        self._held: dict[str, Path] = {}
        self._held_task: asyncio.Task | None = None

    def on_change(self, callback: Callable[[list[str], Path], None]) -> None:
        """Set callback for change events.

        Args:
            callback: Function receiving (data_types, changed_path)
        """
        self._on_change = callback

    async def start(self) -> None:
        """Start the file watcher in a background task."""
        if self._task is not None:
            return

        if not self.hermes_dir.exists():
            logger.warning(f"Hermes directory does not exist: {self.hermes_dir}")
            return

        self._stop_event.clear()
        self._task = asyncio.create_task(self._watch_loop())
        self._state_db_task = asyncio.create_task(self._watch_state_db())
        logger.info(f"File watcher started for {self.hermes_dir}")

    async def stop(self) -> None:
        """Stop the file watcher."""
        if self._task is None:
            return

        self._stop_event.set()
        if self._held_task:
            self._held_task.cancel()
        self._task.cancel()
        self._state_db_task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("File watcher stopped")

    def _get_watch_paths(self) -> list[Path]:
        """Watch the root once; watchfiles monitors descendants recursively.

        Its walk ends at the first folder it may not read, so everything after
        that would go unwatched. If there is such a folder, also list what is
        next to it and next to each of its parents.
        """
        paths = [self.hermes_dir]

        def scan(folder: Path, parents: tuple[tuple[int, int], ...]) -> bool:
            """Return whether everything below ``folder`` can be watched."""
            try:
                info = folder.stat()
                key = (info.st_dev, info.st_ino)
                # watchfiles follows a symlink loop once more, so what it finds
                # there can end the walk too.
                if key in parents or not os.access(folder, os.R_OK):
                    return False
                with os.scandir(folder) as entries:
                    children = [Path(entry.path) for entry in entries if entry.is_dir()]
            except OSError:
                return True  # gone again, or not reachable for watchfiles either
            watchable = [child for child in children if scan(child, (*parents, key))]
            if len(watchable) == len(children):
                return True
            paths.extend([folder, *watchable])
            return False

        scan(self.hermes_dir, ())
        return paths

    def _run_sync_watcher(self) -> None:
        """Synchronous watcher to run in background thread."""
        try:
            watch_paths = [str(p) for p in self._get_watch_paths()]

            # Native inotify/FSEvents is the low-CPU default. Polling remains an
            # explicit fallback for NFS, Docker bind mounts, WSL1, and VM shares.
            for changes in watch(
                *watch_paths,
                stop_event=self._stop_event,
                force_polling=_force_polling(),
                poll_delay_ms=2000,
                watch_filter=_HermesFilter(),
                # This hides every error at the start, not only denied folders
                ignore_permission_denied=len(watch_paths) > 1,
            ):
                if self._stop_event.is_set():
                    break

                # Process changes
                data_types_changed: set[str] = set()
                changed_files: list[Path] = []
                kept: dict[str, Path] = {}

                for change_type, path_str in changes:
                    path = Path(path_str)

                    if _should_ignore(path):
                        continue

                    data_types = _detect_change_type(path)
                    data_types_changed.update(data_types)
                    changed_files.append(path)
                    if _is_kept(path, data_types):
                        kept.update(dict.fromkeys(data_types, path))
                    logger.debug(f"Detected {change_type.name}: {path} -> {data_types}")

                # Schedule broadcast in main event loop
                if data_types_changed and self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self._throttle(data_types_changed, changed_files, kept),
                        self._loop,
                    )

        except Exception:
            logger.exception("File watcher error")

    def _remaining(self, data_type: str) -> float:
        """Seconds until this data type may be broadcast again."""
        return self._next_broadcast.get(data_type, float("-inf")) - time.monotonic()

    async def _throttle(
        self, data_types: set[str], files: list[Path], kept: dict[str, Path]
    ) -> None:
        """Broadcast at once, or hold ``kept`` until the throttle allows it."""
        if any(self._remaining(dt) <= 0 for dt in data_types):
            await self._broadcast(data_types, files)
            return
        # One early follow-up; it uses up the next interval, so the rate stays.
        if any(self._remaining(dt) <= MIN_BROADCAST_INTERVAL for dt in kept):
            await self._broadcast(set(kept), files)
            return
        self._held.update(kept)
        if self._held and (self._held_task is None or self._held_task.done()):
            self._held_task = asyncio.create_task(self._broadcast_held())

    async def _broadcast_held(self) -> None:
        while self._held:
            await asyncio.sleep(min(map(self._remaining, self._held)) - MIN_BROADCAST_INTERVAL)
            due = {
                dt: path for dt, path in self._held.items()
                if self._remaining(dt) <= MIN_BROADCAST_INTERVAL
            }
            if due:
                await self._broadcast(set(due), list(dict.fromkeys(due.values())))

    async def _broadcast(self, data_types: set[str], files: list[Path]) -> None:
        for data_type in data_types:
            now = time.monotonic()
            # Announcements along with other data types must not add up: the next
            # change is due one interval after this one at the latest.
            self._next_broadcast[data_type] = min(
                max(now, self._next_broadcast.get(data_type, now)) + MIN_BROADCAST_INTERVAL,
                now + 2 * MIN_BROADCAST_INTERVAL,
            )
            self._held.pop(data_type, None)
        await self._handle_changes(data_types, files)

    async def _handle_changes(
        self, data_types_changed: set[str], changed_files: list[Path]
    ) -> None:
        """Handle detected changes (runs in main async loop)."""
        try:
            # Clear only collector caches affected by these paths.
            _invalidate_cache_for(data_types_changed)

            # Broadcast to WebSocket clients
            await ws_manager.broadcast(
                {
                    "type": "data_changed",
                    "data_types": list(data_types_changed),
                    "paths": [str(p) for p in changed_files[:5]],
                }
            )

            # Call custom handler if set
            if self._on_change:
                for dt in data_types_changed:
                    self._on_change(
                        [dt], changed_files[0] if changed_files else Path(".")
                    )
        except Exception:
            logger.exception("Error handling file changes")

    async def _watch_state_db(self) -> None:
        """Tell open pages that sessions or messages changed.

        The watcher ignores state.db, which changes all the time while an agent
        works. This only compares file times and clears no caches: a page refetches
        just its session list and transcript. It also looks while no page is
        connected, so that a write right after a page has loaded is not missed.
        """
        db_path = self.hermes_dir / "state.db"
        seen = database_signature(db_path)
        changed = False
        announced_at = float("-inf")
        while True:
            await asyncio.sleep(STATE_DB_CHECK_INTERVAL)
            # A commit becomes visible shortly after its last write to the file, so
            # announce a change one round after noticing it.
            now = time.monotonic()
            if (
                ws_manager.get_connection_count()
                and changed
                and now - announced_at >= MIN_SESSIONS_ANNOUNCE_INTERVAL
            ):
                changed = False
                announced_at = now
                await ws_manager.broadcast({"type": "sessions_changed"})
            signature = await asyncio.to_thread(database_signature, db_path)
            changed = changed or signature != seen
            seen = signature

    async def _watch_loop(self) -> None:
        """Main watch loop - runs sync watcher in thread."""
        import threading

        self._loop = asyncio.get_event_loop()

        try:
            # Run blocking watch in background thread
            thread = threading.Thread(target=self._run_sync_watcher, daemon=True)
            thread.start()

            # Wait until stopped
            while not self._stop_event.is_set():
                await asyncio.sleep(0.1)

        except asyncio.CancelledError:
            logger.debug("Watch loop cancelled")
            raise

    def is_running(self) -> bool:
        """Check if watcher is running."""
        return self._task is not None and not self._task.done()


# Global watcher instance
file_watcher = FileWatcherService()


async def start_watcher(hermes_dir: str | None = None) -> None:
    """Start the global file watcher."""
    global file_watcher
    if hermes_dir:
        file_watcher = FileWatcherService(hermes_dir)
    await file_watcher.start()


async def stop_watcher() -> None:
    """Stop the global file watcher."""
    await file_watcher.stop()
