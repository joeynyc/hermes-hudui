"""File watcher service for Hermes HUD.

Watches ~/.hermes/ directory for changes and broadcasts updates via WebSocket.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Callable, Generator

from watchfiles import Change, DefaultFilter, watch

from .cache import clear_cache, clear_cache_prefixes
from .collectors.utils import default_hermes_dir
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
    "config": {"profiles", "providers", "gateway", "model_info"},
    "profiles": {"profiles", "providers", "gateway", "model_info"},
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


# Hermes' own program, which it installs next to its data: its checkout, virtualenvs
# and runtimes. The HUD reads nothing in them, and they can hold 100,000 files.
_PROGRAM_DIRS = frozenset(
    {"hermes-agent", "installs", "node", "node_modules", "runtimes", "tools"}
)


_POLL_DELAY_MS = 2000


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


class _HermesFilter(DefaultFilter):
    """DefaultFilter that also drops high-churn SQLite files at the watchfiles
    layer, so they don't even generate change events to process."""

    def __call__(self, change: Change, path: str) -> bool:
        name = os.path.basename(path)
        if name in _STATE_DB_NAMES:
            return False
        return super().__call__(change, path)


class FileWatcherService:
    """Service that watches Hermes data directory for changes."""

    def __init__(self, hermes_dir: str | None = None):
        self.hermes_dir = Path(default_hermes_dir(hermes_dir)).absolute()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._on_change: Callable[[list[str], Path], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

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
        logger.info(f"File watcher started for {self.hermes_dir}")

    async def stop(self) -> None:
        """Stop the file watcher."""
        if self._task is None:
            return

        self._stop_event.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("File watcher stopped")

    def _is_program_dir(self, path: Path) -> bool:
        return path.name in _PROGRAM_DIRS and path.parent == self.hermes_dir

    def _get_watch_paths(self, root: Path | None = None) -> list[Path]:
        """Watch the root once; watchfiles monitors descendants recursively.

        Its walk ends at the first folder it may not read, so everything after
        that would go unwatched. If there is such a folder, also list what is
        next to it and next to each of its parents.
        """
        root = root or self.hermes_dir
        paths = [root]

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

        scan(root, ())
        return paths

    def _changes(self) -> Generator[set[tuple[Change, str]], None, None]:
        """Yield changes like ``watchfiles.watch``, but none in Hermes' own program.

        watchfiles cannot leave out a folder. When polling it checks every file
        again and again, and on Linux each folder takes one of a limited number
        of watches. So when polling, or without enough watches, the folders with
        data are watched one by one, next to the root without its folders.
        """
        options = {
            "stop_event": self._stop_event,
            "force_polling": _force_polling(),
            "poll_delay_ms": _POLL_DELAY_MS,
        }
        has_program = any((self.hermes_dir / name).is_dir() for name in _PROGRAM_DIRS)
        if not has_program or not options["force_polling"]:
            paths = self._get_watch_paths()
            try:
                yield from watch(
                    *paths,
                    watch_filter=_HermesFilter(),
                    # This hides every error at the start, not only denied folders
                    ignore_permission_denied=len(paths) > 1,
                    **options,
                )
                return
            except OSError as error:
                if not has_program or "watch limit" not in str(error):
                    raise
                logger.warning("Too few file watches, so Hermes' own program is not watched")
                time.sleep(1)  # watchfiles gives back the ones it got in the background

        # With a timeout, one thread can ask several watchers in turn. Unwanted
        # changes must not keep one from answering, so they are dropped at the end.
        options |= {"watch_filter": None, "rust_timeout": 1, "yield_on_timeout": True}

        def watch_folders(folders: list[Path]) -> Generator:
            folders = [
                folder for folder in folders
                if os.access(folder, os.R_OK) and not self._is_program_dir(folder)
            ]
            paths = [path for folder in folders for path in self._get_watch_paths(folder)]
            watcher = watch(
                *paths, ignore_permission_denied=len(paths) > len(folders), **options
            )
            next(watcher, None)  # nothing is watched before this
            return watcher

        def folder_changes() -> set[tuple[Change, str]]:
            # The root's own watcher reports the folders themselves. When polling,
            # the others would report a deleted one again and again.
            return {
                (change, name) for watcher in watchers.values()
                for change, name in next(watcher, set())
                if Path(name).parent != self.hermes_dir
            }

        wanted = _HermesFilter()
        root = watch(self.hermes_dir, recursive=False, **options | {"poll_delay_ms": 100})
        next(root, None)
        folders = [path for path in self.hermes_dir.iterdir() if path.is_dir()]
        watchers = {self.hermes_dir: watch_folders(folders)}
        while not self._stop_event.is_set():
            changes = folder_changes()
            root_changes = next(root, set())
            if options["force_polling"] and any(wanted(*change) for change in root_changes):
                # The root is polled more often than the folders. Wait for them, or
                # changes made together would be announced one after the other.
                deadline = time.monotonic() + _POLL_DELAY_MS / 1000
                while not (changes or self._stop_event.is_set()) and time.monotonic() < deadline:
                    changes = folder_changes()
            if changes or root_changes:
                # The others may have changed together with these
                changes |= folder_changes()
                root_changes |= next(root, set())
            for name in {name for change, name in root_changes if change != Change.modified}:
                folder = Path(name)
                watchers.pop(folder, None)
                if not folder.is_dir() or self._is_program_dir(folder):
                    continue
                try:
                    watchers[folder] = watch_folders([folder])
                except (OSError, RuntimeError):
                    logger.warning(f"Cannot watch {folder}", exc_info=True)
                # Files that were there before the watcher
                for parent, _, files in os.walk(folder):
                    changes.update((Change.added, os.path.join(parent, file)) for file in files)
            if batch := {change for change in changes | root_changes if wanted(*change)}:
                yield batch

    def _run_sync_watcher(self) -> None:
        """Synchronous watcher to run in background thread."""
        # Track last broadcast time per data type (throttle: max 1 broadcast per 5 seconds per type)
        last_broadcast: dict[str, float] = {}
        MIN_BROADCAST_INTERVAL = 5.0  # seconds

        def should_broadcast(data_types: set[str]) -> bool:
            now = time.time()
            for dt in data_types:
                last = last_broadcast.get(dt, 0)
                if now - last >= MIN_BROADCAST_INTERVAL:
                    return True
            return False

        def update_last_broadcast(data_types: set[str]) -> None:
            now = time.time()
            for dt in data_types:
                last_broadcast[dt] = now

        try:
            # Native inotify/FSEvents is the low-CPU default. Polling remains an
            # explicit fallback for NFS, Docker bind mounts, WSL1, and VM shares.
            for changes in self._changes():
                if self._stop_event.is_set():
                    break

                # Process changes
                data_types_changed: set[str] = set()
                changed_files: list[Path] = []

                for change_type, path_str in changes:
                    path = Path(path_str)

                    if _should_ignore(path):
                        continue

                    data_types = _detect_change_type(path)
                    data_types_changed.update(data_types)
                    changed_files.append(path)
                    logger.debug(f"Detected {change_type.name}: {path} -> {data_types}")

                # Only broadcast if enough time has passed (throttle)
                if data_types_changed and should_broadcast(data_types_changed):
                    update_last_broadcast(data_types_changed)
                    # Schedule broadcast in main event loop
                    if self._loop and self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            self._handle_changes(data_types_changed, changed_files),
                            self._loop,
                        )

        except Exception:
            logger.exception("File watcher error")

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
