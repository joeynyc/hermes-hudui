import asyncio
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from backend import file_watcher
import pytest
from watchfiles import Change

from backend.cache import clear_cache, get_cache_stats, get_cached_or_compute
from backend.file_watcher import (
    _HermesFilter,
    FileWatcherService,
    _detect_change_type,
    _force_polling,
    _invalidate_cache_for,
    _is_kept,
)
from backend.collectors.cron import _load_notepad, _load_runs
from backend.collectors.projects import _collect_agent_projects


def _broadcasts(monkeypatch, *writes: tuple[float, str]) -> list[tuple[float, set[str]]]:
    """Send (time, files) writes through the throttle; return (time, data types)."""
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
        for now, names in writes:
            paths = [Path("/hermes") / name for name in names.split()]
            types = {path: _detect_change_type(path) for path in paths}
            kept = {dt: path for path in paths if _is_kept(path, types[path]) for dt in types[path]}
            await watcher._throttle(set().union(*types.values()), paths, kept)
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


def test_changes_along_with_other_data_types_do_not_add_up(monkeypatch) -> None:
    cron = "cron/jobs.json"
    writes = [
        (0.0, cron), (1.0, f"{cron} skills/a/SKILL.md"), (2.0, f"{cron} memories/MEMORY.md"),
        (3.0, cron),
    ]
    assert _broadcasts(monkeypatch, *writes)[-1] == (7.0, {"cron"})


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


@pytest.fixture
def announced(monkeypatch, tmp_path: Path) -> Iterator[Callable[[], set[str]]]:
    """Run the native watcher; return the files announced since the last call."""
    (tmp_path / "cron").mkdir()  # files in a folder made later can be missed
    monkeypatch.delenv("HERMES_HUD_FORCE_POLLING", raising=False)
    seen: set[Path] = set()
    monkeypatch.setattr(
        "backend.file_watcher._detect_change_type",
        lambda path: seen.add(path) or [],
    )
    watcher = FileWatcherService(str(tmp_path))
    thread = threading.Thread(target=watcher._run_sync_watcher, daemon=True)
    markers = 0

    def wait_for_marker() -> None:
        nonlocal markers
        markers += 1
        marker = tmp_path / f"marker{markers}"
        deadline = time.monotonic() + 10
        while marker not in seen:
            assert thread.is_alive() and time.monotonic() < deadline
            marker.write_text(str(time.monotonic()))
            time.sleep(0.05)

    def collect() -> set[str]:
        # Events arrive in order, but in batches without one. Once the second
        # marker is seen, the batch with the first and all before it is done.
        wait_for_marker()
        wait_for_marker()
        names = {path.name for path in seen if not path.name.startswith("marker")}
        seen.clear()
        return names

    thread.start()
    try:
        collect()
        yield collect
    finally:
        watcher._stop_event.set()
        thread.join(timeout=10)


def _create_wal_databases(hermes: Path) -> list[Path]:
    """Create the databases of Hermes that the HUD reads, besides state.db."""
    schemas = {
        "projects.db": """
            CREATE TABLE projects(id, slug, name, description, board_slug,
                                  primary_path, created_at, archived);
            INSERT INTO projects(id, name) VALUES('p', 'Project');""",
        "cron/notepad.db": """
            CREATE TABLE cron_notepad(job_id, key, value, updated_at);
            INSERT INTO cron_notepad VALUES('j', 'key', 'value', NULL);""",
        "cron/executions.db": """
            CREATE TABLE executions(id, job_id, status, source, claimed_at,
                                    finished_at, error);
            INSERT INTO executions(id, job_id) VALUES('e', 'j');""",
    }
    for name, schema in schemas.items():
        with closing(sqlite3.connect(hermes / name)) as conn:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            conn.executescript(schema)
    return [hermes / name for name in schemas]


def test_reading_hermes_databases_is_not_announced(announced, tmp_path: Path) -> None:
    _create_wal_databases(tmp_path)
    announced()

    # The first read creates the -shm and -wal files, later ones rewrite -shm
    for _ in range(3):
        assert _collect_agent_projects(str(tmp_path))
        assert _load_notepad(tmp_path / "cron")
        assert _load_runs(tmp_path / "cron")
        assert announced() == set()


def test_writes_to_hermes_databases_are_announced(announced, tmp_path: Path) -> None:
    databases = _create_wal_databases(tmp_path)
    assert {path.name for path in databases} <= announced()

    for path in databases:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE closed_after_write(value)")
            conn.commit()
        assert path.name in announced()

        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE kept_open(value)")
            conn.commit()
            assert f"{path.name}-wal" in announced()


def test_folder_is_announced_by_what_changed_in_it(tmp_path: Path) -> None:
    # Polling reports the folder too when a read creates or removes side files
    watch_filter = _HermesFilter()
    assert not watch_filter(Change.modified, str(tmp_path))
    assert watch_filter(Change.added, str(tmp_path))
    assert watch_filter(Change.deleted, str(tmp_path / "removed"))
