import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from backend import cache
from backend.cache import clear_cache, get_cached_while_unchanged
from backend.collectors import patterns, sessions
from backend.collectors.patterns import collect_patterns
from backend.collectors.sessions import collect_sessions


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Empty cache whose clock is an hour ahead, so new files count as old."""
    clear_cache()
    offset = SimpleNamespace(seconds=3600)
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=lambda: time.time() + offset.seconds)
    )
    yield offset
    clear_cache()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, title TEXT, started_at REAL,
            ended_at REAL, message_count INTEGER, tool_call_count INTEGER,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_tokens INTEGER, reasoning_tokens INTEGER,
            estimated_cost_usd REAL, model_config TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
            tool_calls TEXT, timestamp REAL
        );
        """
    )
    _add_session(conn, "first")
    conn.close()
    return path


def _add_session(conn, session_id, started_at=1700000000):
    conn.execute(
        "INSERT INTO sessions(id, source, started_at, message_count, tool_call_count,"
        " input_tokens, output_tokens) VALUES (?, 'cli', ?, 1, 0, 1, 1)",
        (session_id, started_at),
    )
    conn.execute(
        "INSERT INTO messages(session_id, role, content, timestamp)"
        " VALUES (?, 'user', 'hello', 1700000000)",
        (session_id,),
    )
    conn.commit()


@pytest.fixture(params=["sessions", "patterns"])
def panel(request, db, monkeypatch):
    """One cached collector: how to ask it, its TTL and the computes it made."""
    module, collect, ttl = {
        "sessions": (sessions, collect_sessions, 30),
        "patterns": (patterns, collect_patterns, 60),
    }[request.param]
    name = f"_do_collect_{request.param}"
    compute, computes = getattr(module, name), []
    monkeypatch.setattr(module, name, lambda p: computes.append(p) or compute(p))

    def count():
        state = collect(str(db.parent))
        return len(state.sessions) if module is sessions else state.total_user_messages

    return SimpleNamespace(count=count, ttl=ttl, computes=computes)


@pytest.mark.parametrize("wal", ["absent", "empty", "in use"])
def test_unchanged_database_is_read_once_in_ten_minutes(db, panel, clock, wal) -> None:
    writer = sqlite3.connect(db)
    if wal == "in use":
        _add_session(writer, "second")
    else:
        writer.close()
    if wal == "empty":
        (db.parent / "state.db-wal").touch()

    for _ in range(9):
        panel.count()
        # Another part of the HUD opens the database in between.
        other = sqlite3.connect(db)
        other.execute("SELECT COUNT(*) FROM sessions").fetchone()
        other.close()
        clock.seconds += 61
    assert len(panel.computes) == 1
    clock.seconds += 61
    panel.count()
    assert len(panel.computes) == 2
    writer.close()


def test_commit_in_the_wal_shows_after_the_ttl_and_not_at_more_cost(
    db, panel, clock
) -> None:
    writer = sqlite3.connect(db)
    assert panel.count() == 1
    before = db.stat().st_mtime_ns
    for i in range(5):
        _add_session(writer, f"more {i}")
        panel.count()
    assert db.stat().st_mtime_ns == before
    assert len(panel.computes) == 1

    clock.seconds += panel.ttl + 1
    assert panel.count() == 6
    writer.close()


def test_change_with_mtime_set_back_shows_after_the_ttl(db, panel, clock) -> None:
    before = db.stat()
    assert panel.count() == 1
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM sessions")
    conn.execute("DELETE FROM messages")
    conn.commit()
    conn.close()
    os.utime(db, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert db.stat().st_size == before.st_size

    clock.seconds += panel.ttl + 1
    assert panel.count() == 0


def test_result_read_just_after_a_write_expires_after_the_ttl(panel, clock) -> None:
    clock.seconds = 1
    panel.count()
    clock.seconds += panel.ttl + 1
    panel.count()
    assert len(panel.computes) == 2


def test_failed_read_is_retried_after_the_ttl(panel, monkeypatch, clock) -> None:
    def busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as broken:
        broken.setattr(sqlite3, "connect", busy)
        assert panel.count() == 0
    clock.seconds += panel.ttl + 1
    assert panel.count() == 1


def test_missing_start_time_does_not_freeze_last_seen(db, clock) -> None:
    conn = sqlite3.connect(db)
    _add_session(conn, "second", started_at=None)
    conn.close()

    def last_seen():
        return collect_patterns(str(db.parent)).repeated_prompts[0].last_seen

    first = last_seen()
    clock.seconds += 61
    assert last_seen() > first


def _request(path, compute):
    return get_cached_while_unchanged("k:1", compute, path, 30, lambda _: True)


@pytest.mark.parametrize("error", [None, RuntimeError("boom")])
def test_parallel_requests_share_one_compute(tmp_path, monkeypatch, error) -> None:
    computes, joined, release = [], threading.Semaphore(0), threading.Event()

    class WatchedFuture(cache.Future):
        def result(self, timeout=None):
            joined.release()
            return super().result(timeout)

    monkeypatch.setattr(cache, "Future", WatchedFuture)

    def compute():
        computes.append(None)
        assert release.wait(10)
        if error:
            raise error
        return "data"

    with ThreadPoolExecutor(8) as pool:
        requests = [pool.submit(_request, tmp_path / "db", compute) for _ in range(8)]
        try:
            for _ in range(7):
                assert joined.acquire(timeout=10)
        finally:
            release.set()
    assert [r.exception() for r in requests] == [error] * 8
    assert len(computes) == 1
    assert cache._running == {}


def test_request_after_a_change_does_not_join_the_older_compute(tmp_path) -> None:
    path = tmp_path / "db"
    path.write_text("old")

    def compute_during_change():
        path.write_text("newer")
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(_request, path, path.read_text).result(10) == "newer"
        return "old"

    assert _request(path, compute_during_change) == "old"
    assert _request(path, path.read_text) == "newer"
