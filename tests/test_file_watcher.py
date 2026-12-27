import os
import threading
import time
from pathlib import Path

import pytest

import backend.file_watcher
from backend.cache import clear_cache, get_cache_stats, get_cached_or_compute
from backend.file_watcher import (
    FileWatcherService,
    _force_polling,
    _invalidate_cache_for,
)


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


@pytest.mark.parametrize("polling", ["0", "1"])
def test_hermes_program_is_not_watched_when_polling_or_short_of_watches(
    monkeypatch, tmp_path: Path, polling: str
) -> None:
    monkeypatch.setenv("HERMES_HUD_FORCE_POLLING", polling)
    watch = backend.file_watcher.watch

    def limited_watch(*paths, recursive=True, **options):
        if polling == "0" and home in paths and recursive:
            raise OSError("OS file watch limit reached. about [...]")
        return watch(*paths, recursive=recursive, **options)

    monkeypatch.setattr(backend.file_watcher, "watch", limited_watch)
    monkeypatch.setattr(backend.file_watcher, "_POLL_DELAY_MS", 200, raising=False)
    home = tmp_path / "home"
    program = [home / "hermes-agent/venv/lib/x.py", home / "tools/python/x.py"]
    for folder in ("hermes-agent/venv/lib", "tools/python", "skills/a", "cron", "logs"):
        (home / folder).mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()

    seen: set[Path] = set()
    monkeypatch.setattr(
        "backend.file_watcher._detect_change_type",
        lambda path: seen.add(path) or [],
    )
    watcher = FileWatcherService(str(home))
    thread = threading.Thread(target=watcher._run_sync_watcher, daemon=True)

    def wait_for(*files: Path) -> None:
        deadline = time.monotonic() + 15
        while not seen.issuperset(files) and time.monotonic() < deadline:
            assert thread.is_alive(), "the watcher ended"
            time.sleep(0.02)
        assert not set(files) - seen
        assert not seen.intersection(program)
        seen.clear()

    def write(path: str) -> Path:
        (home / path).parent.mkdir(parents=True, exist_ok=True)
        (home / path).write_text("x")
        return home / path

    try:
        thread.start()
        while write("ready") not in seen:
            assert thread.is_alive(), "the watcher ended"
            time.sleep(0.02)
            (home / "ready").unlink()
        for file in program:
            file.write_text("x")
        wait_for(write("skills/a/SKILL.md"), write("config.yaml"))

        # Folders below the root that come later, with files written at once
        wait_for(write("memories/MEMORY.md"))
        (tmp_path / "profiles/new").mkdir(parents=True)
        (tmp_path / "profiles/new/config.yaml").write_text("x")
        (tmp_path / "profiles").rename(home / "profiles")
        wait_for(home / "profiles/new/config.yaml")
        wait_for(write("profiles/new/SOUL.md"))
        (home / "cron").rename(tmp_path / "old")
        wait_for(write("cron/jobs.json"))
        wait_for(write("cron/executions.db"))
        (home / "logs").rmdir()
        (home / "logs").symlink_to(linked)
        (linked / "agent.log").write_text("x")
        wait_for(home / "logs/agent.log")
    finally:
        watcher._stop_event.set()
        thread.join(timeout=10)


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
