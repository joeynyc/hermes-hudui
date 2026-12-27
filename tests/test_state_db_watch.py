import asyncio
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import file_watcher
from backend.collectors import sessions


class _Pages:
    """Stands in for the WebSocket manager; every check of the watcher asks it once."""

    def __init__(self) -> None:
        self.connected = 1
        self.rounds = 0
        self.messages: list[dict] = []

    def get_connection_count(self) -> int:
        self.rounds += 1
        return self.connected

    async def broadcast(self, message: dict) -> int:
        self.messages.append(message)
        return self.connected

    async def announced(self) -> int:
        """Announcements since the last call, after the watcher had time for them.

        One commit can count twice, when a check falls in the middle of it.
        """
        until = self.rounds + 4
        while self.rounds < until:
            await asyncio.sleep(0)
        count = len(self.messages)
        assert all(message == {"type": "sessions_changed"} for message in self.messages)
        self.messages.clear()
        return count


def _watch(monkeypatch, tmp_path: Path, scenario) -> None:
    pages = _Pages()
    monkeypatch.setattr(file_watcher, "ws_manager", pages)
    monkeypatch.setattr(file_watcher, "STATE_DB_CHECK_INTERVAL", 0)
    monkeypatch.setattr(file_watcher, "MIN_SESSIONS_ANNOUNCE_INTERVAL", 0)

    async def run() -> None:
        watcher = file_watcher.FileWatcherService(str(tmp_path))
        task = asyncio.create_task(watcher._watch_state_db())
        try:
            await pages.announced()
            await scenario(pages)
            assert not task.done()
        finally:
            task.cancel()

    asyncio.run(run())


def _database(path: Path, mode: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA journal_mode={mode}")
    conn.execute("CREATE TABLE messages (content TEXT)")
    conn.commit()
    return conn


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_each_commit_is_announced_and_reads_are_not(monkeypatch, tmp_path, mode) -> None:
    db_path = tmp_path / "state.db"
    writer = _database(db_path, mode)

    async def scenario(pages: _Pages) -> None:
        for _ in range(2):
            writer.execute("INSERT INTO messages VALUES ('new')")
            writer.commit()
            assert await pages.announced()
        # With the writer gone, a reader creates the WAL and removes it again
        writer.close()
        await pages.announced()
        for _ in range(3):
            reader = sqlite3.connect(db_path)
            assert reader.execute("SELECT COUNT(*) FROM messages").fetchone() == (2,)
            assert await pages.announced() == 0
            reader.close()
            assert await pages.announced() == 0

    _watch(monkeypatch, tmp_path, scenario)


def test_replaced_deleted_and_new_databases_are_announced(monkeypatch, tmp_path) -> None:
    db_path = tmp_path / "state.db"

    async def scenario(pages: _Pages) -> None:
        _database(db_path, "delete").close()
        assert await pages.announced()
        _database(tmp_path / "other.db", "delete").close()
        os.replace(tmp_path / "other.db", db_path)
        assert await pages.announced()
        db_path.unlink()
        assert await pages.announced()

    _watch(monkeypatch, tmp_path, scenario)


def test_nothing_is_checked_without_a_page(monkeypatch, tmp_path) -> None:
    writer = _database(tmp_path / "state.db", "wal")

    async def scenario(pages: _Pages) -> None:
        pages.connected = 0
        await pages.announced()
        with monkeypatch.context() as patch:
            patch.setattr(file_watcher, "database_signature", pytest.fail)
            writer.execute("INSERT INTO messages VALUES ('new')")
            writer.commit()
            assert await pages.announced() == 0
        pages.connected = 1
        assert await pages.announced() == 0  # a new page has just read everything
        writer.execute("INSERT INTO messages VALUES ('new')")
        writer.commit()
        assert await pages.announced()

    _watch(monkeypatch, tmp_path, scenario)
    writer.close()


def _sessions_db(path: Path) -> sqlite3.Connection:
    conn = _database(path, "wal")
    conn.execute(
        """CREATE TABLE sessions (
            id TEXT, source TEXT, title TEXT, started_at REAL, ended_at REAL,
            message_count INTEGER, tool_call_count INTEGER, input_tokens INTEGER,
            output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
            reasoning_tokens INTEGER, estimated_cost_usd REAL, model_config TEXT)"""
    )
    conn.execute("INSERT INTO sessions (id, started_at) VALUES ('old', 1)")
    conn.commit()
    return conn


def test_new_session_shows_at_once_while_it_is_only_in_the_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    writer = _sessions_db(db_path)
    assert [s.id for s in sessions.collect_sessions(str(tmp_path)).sessions] == ["old"]

    writer.execute("INSERT INTO sessions (id, started_at) VALUES ('new', 2)")
    writer.commit()

    state = sessions.collect_sessions(str(tmp_path))
    assert [s.id for s in state.sessions] == ["new", "old"]
    assert state.total_sessions == 2
    writer.close()


def test_pages_asking_together_share_one_read(monkeypatch, tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _sessions_db(db_path).close()
    now = 100.0
    monkeypatch.setattr(sessions, "time", SimpleNamespace(monotonic=lambda: now))

    first = sessions.collect_sessions(str(tmp_path))
    assert sessions.collect_sessions(str(tmp_path)) is first
    now += 0.5  # an announcement comes at least this long after the change
    assert sessions.collect_sessions(str(tmp_path)) is not first
