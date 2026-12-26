import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from backend import cache
from backend.cache import (
    DEFAULT_TTL,
    clear_cache,
    clear_cache_prefixes,
    get_cached_or_compute,
)
from backend.collectors import patterns, sessions
from backend.collectors.patterns import collect_patterns
from backend.collectors.sessions import collect_sessions
from backend.collectors.skills import collect_skills

HOUR_AGO = time.time() - 3600


@pytest.fixture(autouse=True)
def _empty_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def clock(monkeypatch):
    """Cache clock that tests can move forward."""
    offset = SimpleNamespace(seconds=0)
    monkeypatch.setattr(
        cache, "time", SimpleNamespace(time=lambda: time.time() + offset.seconds)
    )
    return offset


class WatchedLock:
    """Key lock that tells when a caller is about to block on it."""

    def __init__(self):
        self._lock = threading.Lock()
        self.waiting = threading.Semaphore(0)

    def acquire(self, blocking=True):
        if blocking:
            self.waiting.release()
        return self._lock.acquire(blocking)

    def release(self):
        self._lock.release()


def _run_waiters(monkeypatch, compute, waiters, while_computing=lambda: None, **kwargs):
    """Block one compute, queue ``waiters`` requests behind it, then let it go."""
    lock = WatchedLock()
    monkeypatch.setitem(cache._key_locks, "shared:key", lock)
    started, release = threading.Event(), threading.Event()

    def blocking_compute():
        result = compute()
        if not started.is_set():
            started.set()
            assert release.wait(10)
        return result

    def request():
        return get_cached_or_compute("shared:key", blocking_compute, **kwargs)

    with ThreadPoolExecutor(waiters + 1) as pool:
        try:
            leader = pool.submit(request)
            assert started.wait(10)
            while_computing()
            others = [pool.submit(request) for _ in range(waiters)]
            for _ in range(waiters):
                assert lock.waiting.acquire(timeout=10)
        finally:
            release.set()
        return leader, others


def _counter():
    calls = []

    def compute():
        calls.append(None)
        return len(calls)

    return calls, compute


def _make_db(hermes_dir):
    """WAL database with one session, last written an hour ago."""
    path = hermes_dir / "state.db"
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
    os.utime(path, (HOUR_AGO, HOUR_AGO))
    return path


def _add_session(conn, session_id):
    conn.execute(
        "INSERT INTO sessions(id, source, started_at, message_count, tool_call_count,"
        " input_tokens, output_tokens) VALUES (?, 'cli', 1700000000, 1, 0, 1, 1)",
        (session_id,),
    )
    conn.execute(
        "INSERT INTO messages(session_id, role, content, timestamp)"
        " VALUES (?, 'user', 'hello', 1700000000)",
        (session_id,),
    )
    conn.commit()


@pytest.mark.parametrize(
    "collect, count",
    [
        (collect_sessions, lambda state: len(state.sessions)),
        (collect_patterns, lambda state: state.total_user_messages),
    ],
)
def test_commit_that_only_reached_the_wal_is_visible(tmp_path, collect, count) -> None:
    path = _make_db(tmp_path)
    writer = sqlite3.connect(path)
    try:
        assert count(collect(str(tmp_path))) == 1
        before = path.stat().st_mtime_ns
        _add_session(writer, "second")
        assert path.stat().st_mtime_ns == before
        assert count(collect(str(tmp_path))) == 2
    finally:
        writer.close()


@pytest.mark.parametrize("wal", ["absent", "empty", "in use"])
@pytest.mark.parametrize(
    "module, name, collect",
    [
        (sessions, "_do_collect_sessions", collect_sessions),
        (patterns, "_do_collect_patterns", collect_patterns),
    ],
)
def test_idle_database_is_read_once(
    tmp_path, monkeypatch, clock, module, name, collect, wal
) -> None:
    path = _make_db(tmp_path)
    wal_path = tmp_path / "state.db-wal"
    writer = None
    if wal == "empty":
        wal_path.touch()
    elif wal == "in use":
        writer = sqlite3.connect(path)
        _add_session(writer, "second")
        os.utime(wal_path, (HOUR_AGO, HOUR_AGO))

    reads = []
    original = getattr(module, name)
    monkeypatch.setattr(module, name, lambda p: reads.append(p) or original(p))
    try:
        for _ in range(5):
            collect(str(tmp_path))
            # Another part of the HUD opens the database in between.
            other = sqlite3.connect(path)
            other.execute("SELECT COUNT(*) FROM sessions").fetchone()
            other.close()
            clock.seconds += 60
    finally:
        if writer:
            writer.close()
    assert len(reads) == 1


def test_failed_database_read_is_retried_soon(tmp_path, monkeypatch, clock) -> None:
    _make_db(tmp_path)

    def busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as broken:
        broken.setattr(sqlite3, "connect", busy)
        assert collect_sessions(str(tmp_path)).sessions == []
        assert collect_patterns(str(tmp_path)).total_user_messages == 0

    clock.seconds = 60
    assert len(collect_sessions(str(tmp_path)).sessions) == 1
    assert collect_patterns(str(tmp_path)).total_user_messages == 1


def test_result_read_while_file_was_changing_is_read_again(tmp_path, clock) -> None:
    """Covers a write that leaves mtime and size as they were."""
    path = tmp_path / "data"
    path.write_text("old")
    stamp = path.stat().st_mtime_ns

    def read():
        return get_cached_or_compute("k:1", path.read_text, file_paths=[path], ttl=3600)

    assert read() == "old"
    path.write_text("new")
    os.utime(path, ns=(stamp, stamp))
    clock.seconds = 5
    assert read() == "new"


def test_parallel_requests_share_one_compute(monkeypatch) -> None:
    calls, compute = _counter()
    leader, others = _run_waiters(monkeypatch, compute, 7)
    assert {f.result() for f in (leader, *others)} == {1}
    assert len(calls) == 1


def test_waiters_get_data_from_after_their_request(tmp_path, monkeypatch) -> None:
    path = tmp_path / "data"
    path.write_text("old")
    reads = []

    def read():
        reads.append(None)
        return path.read_text()

    leader, others = _run_waiters(
        monkeypatch,
        read,
        7,
        while_computing=lambda: path.write_text("newer"),
        file_paths=[path],
    )
    assert leader.result() == "old"
    assert {f.result() for f in others} == {"newer"}
    assert len(reads) == 2


def test_compute_slower_than_ttl_does_not_run_once_per_waiter(monkeypatch) -> None:
    calls, compute = _counter()
    _, others = _run_waiters(monkeypatch, compute, 7, ttl=0)
    assert {f.result() for f in others} == {2}
    assert len(calls) == 2


def test_failed_compute_releases_waiters(monkeypatch) -> None:
    calls = []

    def fail_first():
        calls.append(None)
        if len(calls) == 1:
            started_failing.set()
            assert release.wait(10)
            raise RuntimeError("boom")
        return "ok"

    started_failing, release = threading.Event(), threading.Event()
    lock = WatchedLock()
    monkeypatch.setitem(cache._key_locks, "shared:key", lock)

    def request():
        return get_cached_or_compute("shared:key", fail_first)

    with ThreadPoolExecutor(2) as pool:
        leader = pool.submit(request)
        assert started_failing.wait(10)
        waiter = pool.submit(request)
        try:
            assert lock.waiting.acquire(timeout=10)
        finally:
            release.set()
        with pytest.raises(RuntimeError):
            leader.result(timeout=10)
        assert waiter.result(timeout=10) == "ok"


def test_other_keys_are_not_blocked_by_a_running_compute() -> None:
    with ThreadPoolExecutor(1) as pool:

        def outer():
            inner = pool.submit(get_cached_or_compute, "b:1", lambda: "b")
            return inner.result(timeout=10)

        assert get_cached_or_compute("a:1", outer) == "b"


@pytest.mark.parametrize(
    "clear, computes",
    [
        (clear_cache, 2),
        (lambda: clear_cache_prefixes({"a"}), 2),
        (lambda: clear_cache_prefixes({"b"}), 1),
    ],
)
def test_clear_during_compute_drops_that_result(clear, computes) -> None:
    calls, count = _counter()

    def compute():
        if not calls:
            clear()
        return count()

    get_cached_or_compute("a:1", compute, ttl=DEFAULT_TTL)
    assert get_cached_or_compute("a:1", compute, ttl=DEFAULT_TTL) == computes


def test_skills_moved_in_or_out_with_old_mtimes_are_noticed(tmp_path) -> None:
    def add(directory, mtime):
        directory.mkdir(parents=True)
        skill = directory / "SKILL.md"
        skill.write_text("---\ndescription: test\n---\n")
        os.utime(skill, (mtime, mtime))

    def names():
        return {s.name for s in collect_skills(str(tmp_path)).skills}

    category = tmp_path / "skills" / "tools"
    add(category / "current", HOUR_AGO)
    add(tmp_path / "elsewhere", HOUR_AGO - 86400)
    root_mtime = (tmp_path / "skills").stat().st_mtime_ns
    assert names() == {"current"}

    (tmp_path / "elsewhere").rename(category / "older")
    assert names() == {"current", "older"}
    (category / "older").rename(category / "renamed")
    assert names() == {"current", "renamed"}
    (category / "renamed").rename(tmp_path / "elsewhere")
    assert names() == {"current"}
    # All of this happened below the root, whose own mtime says nothing.
    assert (tmp_path / "skills").stat().st_mtime_ns == root_mtime
