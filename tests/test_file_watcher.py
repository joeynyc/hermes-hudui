import asyncio
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from backend import file_watcher
import pytest

from backend.cache import clear_cache, get_cache_stats, get_cached_or_compute
from backend.file_watcher import (
    FileWatcherService,
    _detect_change_type,
    _force_polling,
    _invalidate_cache_for,
    _is_kept,
)


def _broadcasts(monkeypatch, *writes: tuple[float, str]) -> list[tuple[float, set[str]]]:
    """Send (time, file) writes through the throttle; return (time, data types)."""
    now = 0.0
    sent = []

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    async def record(data_types: set[str], files: list[Path]) -> None:
        sent.append((now, data_types))

    async def run() -> None:
        nonlocal now
        watcher = FileWatcherService("/hermes")
        monkeypatch.setattr(watcher, "_handle_changes", record)
        for now, name in writes:
            path = Path("/hermes") / name
            types = _detect_change_type(path)
            kept = dict.fromkeys(types, path) if _is_kept(path, types) else {}
            await watcher._throttle(set(types), [path], kept)
        if watcher._held_task:
            await watcher._held_task

    monkeypatch.setattr(file_watcher, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(
        file_watcher,
        "asyncio",
        SimpleNamespace(sleep=sleep, create_task=asyncio.create_task, Event=asyncio.Event),
    )
    asyncio.run(run())
    return sent


def test_follow_up_is_announced_at_once_and_later_changes_when_due(monkeypatch) -> None:
    writes = [(at, "cron/jobs.json") for at in (0.0, 1.0, 2.0, 4.0)]
    assert [at for at, _ in _broadcasts(monkeypatch, *writes)] == [0.0, 1.0, 5.0]


def test_held_change_does_not_wait_for_other_data_types(monkeypatch) -> None:
    writes = [(at, "cron/jobs.json") for at in (0.0, 1.0, 2.0)] + [(3.0, "skills/a/SKILL.md")]
    assert _broadcasts(monkeypatch, *writes) == [
        (0.0, {"cron"}), (1.0, {"cron"}), (3.0, {"skills"}), (5.0, {"cron"}),
    ]


def test_files_agents_write_all_the_time_are_not_announced_late(monkeypatch) -> None:
    for name in (
        "logs/agent.log",
        "profiles/work/logs/agent.log",
        "profiles/work/gateway_state.json",
        "gateway_state.json",
        "other.db",
    ):
        assert len(_broadcasts(monkeypatch, (0.0, name), (2.0, name))) == 1, name


def test_file_watcher_watches_hermes_root_once(tmp_path: Path) -> None:
    for name in (
        "skills",
        "profiles",
        "memories",
        "cron",
        "projects",
        "logs",
        "plugins",
    ):
        (tmp_path / name).mkdir()

    watcher = FileWatcherService(str(tmp_path))

    assert watcher._get_watch_paths() == [tmp_path]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_unreadable_folders_do_not_stop_updates_from_the_others(
    monkeypatch, tmp_path: Path
) -> None:
    unreadable = [tmp_path / "cache/scratch/tmp1", tmp_path / "skills/private"]
    # Enough neighbours that some come after the unreadable folders, in any order
    files = [tmp_path / f"{parent}/dir{i}/file" for parent in
             (".", "cache", "cache/scratch", "skills") for i in range(6)]
    files += [tmp_path / "config.yaml", tmp_path / "cache/scratch/file"]
    for folder in [*unreadable, *(file.parent for file in files)]:
        folder.mkdir(parents=True, exist_ok=True)

    seen: set[Path] = set()
    monkeypatch.setattr(
        "backend.file_watcher._detect_change_type",
        lambda path: seen.add(path) or [],
    )
    watcher = FileWatcherService(str(tmp_path))
    thread = threading.Thread(target=watcher._run_sync_watcher, daemon=True)
    try:
        for folder in unreadable:
            folder.chmod(0)
        thread.start()
        deadline = time.monotonic() + 10
        while (missing := set(files) - seen) and time.monotonic() < deadline:
            assert thread.is_alive(), "the watcher ended"
            for file in missing:
                file.write_text(str(time.monotonic()))
            time.sleep(0.2)
        assert not missing
    finally:
        watcher._stop_event.set()
        thread.join(timeout=10)
        for folder in unreadable:
            folder.chmod(0o700)


def test_file_watcher_uses_native_events_by_default(monkeypatch) -> None:
    monkeypatch.delenv("HERMES_HUD_FORCE_POLLING", raising=False)
    assert _force_polling() is False


def test_file_watcher_polling_can_be_enabled(monkeypatch) -> None:
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("HERMES_HUD_FORCE_POLLING", value)
        assert _force_polling() is True


def test_file_watcher_invalidates_only_affected_cache_prefixes() -> None:
    clear_cache()
    for key in ("sessions:test", "skills:test", "gateway:test"):
        get_cached_or_compute(key, lambda key=key: key)

    assert _invalidate_cache_for({"skills"}) == 1
    remaining = {entry["key"] for entry in get_cache_stats()["entries"]}
    assert remaining == {"sessions:test", "gateway:test"}

    assert _invalidate_cache_for({"state"}) == 2
    assert get_cache_stats()["total_entries"] == 0
