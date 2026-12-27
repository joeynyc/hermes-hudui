import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.cache import clear_cache
from backend.collectors import sessions
from backend.collectors.sessions import _do_collect_sessions, _extract_tool_usage


def _make_state_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            title TEXT,
            started_at REAL,
            ended_at REAL,
            message_count INTEGER DEFAULT 0,
            tool_call_count INTEGER DEFAULT 0,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            reasoning_tokens INTEGER DEFAULT 0,
            estimated_cost_usd REAL DEFAULT 0,
            model_config TEXT,
            model TEXT,
            parent_session_id TEXT,
            end_reason TEXT,
            profile_name TEXT,
            hidden INTEGER DEFAULT 0,
            pinned INTEGER DEFAULT 0,
            last_activity_at REAL,
            last_activity_description TEXT,
            handoff_state TEXT,
            handoff_platform TEXT,
            billing_provider TEXT,
            git_branch TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_calls TEXT,
            reasoning TEXT,
            timestamp REAL
        );
        """
    )
    conn.commit()
    conn.close()


def _insert_session(path: Path, **values) -> None:
    defaults = {
        "id": "session",
        "source": "cli",
        "title": None,
        "started_at": 1_700_000_000,
        "ended_at": None,
        "message_count": 1,
        "tool_call_count": 0,
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "estimated_cost_usd": 0.0,
        "model_config": None,
        "model": None,
        "parent_session_id": None,
        "end_reason": None,
        "profile_name": None,
        "hidden": 0,
        "pinned": 0,
        "last_activity_at": None,
        "last_activity_description": None,
        "handoff_state": None,
        "handoff_platform": None,
        "billing_provider": None,
        "git_branch": None,
    }
    defaults.update(values)
    columns = ", ".join(defaults)
    placeholders = ", ".join("?" for _ in defaults)
    with sqlite3.connect(path) as conn:
        conn.execute(
            f"INSERT INTO sessions ({columns}) VALUES ({placeholders})",
            list(defaults.values()),
        )


def test_collect_sessions_projects_compression_root_to_tip(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _make_state_db(db_path)
    _insert_session(
        db_path,
        id="root",
        title="Root title",
        started_at=100,
        ended_at=200,
        message_count=3,
        end_reason="compression",
    )
    _insert_session(
        db_path,
        id="tip",
        title="Live continuation",
        started_at=201,
        message_count=7,
        parent_session_id="root",
        model="claude-sonnet-4-6",
    )

    state = _do_collect_sessions(str(db_path))

    assert [session.id for session in state.sessions] == ["tip"]
    assert state.sessions[0].title == "Live continuation"
    assert state.sessions[0].message_count == 7
    assert state.sessions[0].model == "claude-sonnet-4-6"


def test_collect_sessions_filters_internal_tool_source_case_insensitively(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    _make_state_db(db_path)
    _insert_session(db_path, id="human", source="telegram", started_at=100)
    _insert_session(db_path, id="tool-lower", source="tool", started_at=101)
    _insert_session(db_path, id="tool-upper", source="TOOL", started_at=102)

    state = _do_collect_sessions(str(db_path))

    assert [session.id for session in state.sessions] == ["human"]
    assert state.daily_stats[0].sessions == 1


def test_collect_sessions_bounds_rows_but_preserves_aggregate_totals(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    _make_state_db(db_path)
    for index in range(5):
        _insert_session(
            db_path,
            id=f"session-{index}",
            source="cli",
            started_at=100 + index,
            message_count=2,
        )

    state = _do_collect_sessions(str(db_path), session_limit=2)

    assert [session.id for session in state.sessions] == ["session-4", "session-3"]
    assert state.total_sessions == 5
    assert state.total_messages == 10
    assert state.by_source() == {"cli": 5}


def test_tool_usage_is_limited_to_recent_messages(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _make_state_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            """INSERT INTO messages
               (session_id, role, tool_calls, timestamp)
               VALUES ('session', 'assistant', ?, ?)""",
            [
                ('[{"function":{"name":"old"}}]', 1),
                ('[{"function":{"name":"recent"}}]', 2),
                ('[{"function":{"name":"recent"}}]', 3),
            ],
        )

    assert _extract_tool_usage(str(db_path), message_limit=2) == {"recent": 2}


def test_collect_sessions_surfaces_current_row_fields(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _make_state_db(db_path)
    _insert_session(
        db_path,
        id="live",
        title="Live",
        profile_name="work",
        hidden=1,
        pinned=1,
        last_activity_at=1_700_000_100,
        last_activity_description="edited file",
        handoff_state="pending",
        handoff_platform="telegram",
        billing_provider="xai",
        git_branch="main",
        model="grok-4.6",
    )

    session = _do_collect_sessions(str(db_path)).sessions[0]
    assert session.profile_name == "work"
    assert session.hidden is True
    assert session.pinned is True
    assert session.last_activity_description == "edited file"
    assert session.handoff_state == "pending"
    assert session.handoff_platform == "telegram"
    assert session.billing_provider == "xai"
    assert session.git_branch == "main"
    assert session.model == "grok-4.6"


def _make_tool_calls_db(path: Path, calls: list[tuple], *, index: bool = True) -> sqlite3.Connection:
    """Create one message per (tool name or None, timestamp), like Hermes 0.22.3 and later."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, transcript_revision INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            tool_calls TEXT,
            timestamp REAL NOT NULL
        );
        CREATE TRIGGER messages_transcript_revision_update
        AFTER UPDATE OF tool_calls ON messages BEGIN
            UPDATE sessions SET transcript_revision = transcript_revision + 1
            WHERE id = new.session_id;
        END;
        INSERT INTO sessions (id) VALUES ('s');
        """
    )
    if index:
        conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    _add_calls(conn, calls)
    return conn


def _add_calls(conn: sqlite3.Connection, calls: list[tuple]) -> None:
    conn.executemany(
        "INSERT INTO messages (session_id, tool_calls, timestamp) VALUES ('s', ?, ?)",
        [(name and _call(name), timestamp) for name, timestamp in calls],
    )
    conn.commit()


def _call(name: str) -> str:
    return f'[{{"function":{{"name":"{name}"}}}}]'


@pytest.fixture
def full_reads(monkeypatch) -> list:
    """Collects one entry per read that starts over."""
    clear_cache()
    reads = []
    newest_tool_calls = sessions._newest_tool_calls
    monkeypatch.setattr(
        sessions,
        "_newest_tool_calls",
        lambda *args: reads.append(args) or newest_tool_calls(*args),
    )
    yield reads
    clear_cache()


@pytest.mark.parametrize("index", [True, False])
def test_tool_usage_counts_newest_calls_whatever_their_id(tmp_path: Path, index: bool) -> None:
    clear_cache()
    calls = [(None if i % 4 else f"t{i}", i) for i in range(2000)]
    calls[9] = ("late", 1990.5)
    calls[10] = ("tie", 1984)  # lower id than t1984
    calls[1997] = ("copy of an old message", 3)
    db_path = tmp_path / "state.db"
    _make_tool_calls_db(db_path, calls, index=index).close()

    # Order matters: tools with equal counts are shown in it.
    usage = _extract_tool_usage(str(db_path), message_limit=5)
    assert list(usage) == ["t1996", "t1992", "late", "t1988", "tie"]


def test_tool_usage_keeps_lowest_id_among_equal_timestamps(tmp_path: Path) -> None:
    clear_cache()
    calls = [(f"t{i}", i) for i in range(2000)]
    calls[10] = ("tie", 1997)
    db_path = tmp_path / "state.db"
    _make_tool_calls_db(db_path, calls).close()

    usage = _extract_tool_usage(str(db_path), message_limit=3)
    assert list(usage) == ["t1999", "t1998", "tie"]


def test_tool_usage_follows_every_kind_of_change(tmp_path: Path, full_reads) -> None:
    db_path = tmp_path / "state.db"
    conn = _make_tool_calls_db(db_path, [("a", 1), ("b", 2), ("c", 3), ("d", 4)])
    backup = sqlite3.connect(":memory:")
    conn.backup(backup)

    def usage() -> list[str]:
        return list(_extract_tool_usage(str(db_path), message_limit=3))

    assert usage() == ["d", "c", "b"]
    _add_calls(conn, [("new", 5), (None, 6), ("late", 2.5)])
    assert usage() == ["new", "d", "c"]
    assert len(full_reads) == 1  # only the first

    # An older copy restored into the same file: ids are handed out again.
    backup.backup(conn)
    _add_calls(conn, [("x", 11), ("y", 12), ("z", 13)])
    assert usage() == ["z", "y", "x"]

    # Another file with as many messages and the same last id and time.
    conn.close()
    others = [("o1", 1), ("o2", 2), ("o3", 3), ("o4", 4), ("o5", 5), ("o6", 6), ("o7", 13)]
    _make_tool_calls_db(tmp_path / "other.db", others).close()
    os.replace(tmp_path / "other.db", db_path)
    assert usage() == ["o7", "o6", "o5"]

    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM messages WHERE timestamp = 6")
    conn.commit()
    assert usage() == ["o7", "o5", "o4"]

    conn.execute("UPDATE messages SET tool_calls = ? WHERE timestamp = 5", (_call("edited"),))
    conn.commit()
    assert usage() == ["o7", "edited", "o4"]


def test_tool_usage_parallel_requests_share_one_full_read(tmp_path: Path, full_reads) -> None:
    db_path = tmp_path / "state.db"
    _make_tool_calls_db(db_path, [(f"t{i % 3}", i) for i in range(5000)]).close()

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(_extract_tool_usage, [str(db_path)] * 8))

    assert results == [{"t0": 1667, "t1": 1667, "t2": 1666}] * 8
    assert len(full_reads) == 1


def test_tool_usage_notices_edit_while_an_edited_session_is_deleted(tmp_path: Path) -> None:
    clear_cache()
    db_path = tmp_path / "state.db"
    conn = _make_tool_calls_db(db_path, [("before", 1)])
    conn.execute("INSERT INTO sessions VALUES ('without messages', 1)")
    conn.commit()
    assert _extract_tool_usage(str(db_path)) == {"before": 1}

    conn.execute("DELETE FROM sessions WHERE id = 'without messages'")
    conn.execute("UPDATE messages SET tool_calls = ?", (_call("after"),))
    conn.commit()
    assert _extract_tool_usage(str(db_path)) == {"after": 1}


def test_tool_usage_is_not_remembered_if_edits_are_not_counted(tmp_path: Path) -> None:
    # Hermes 0.21.6 to 0.22.2 edits tool calls without a trace.
    clear_cache()
    db_path = tmp_path / "state.db"
    conn = _make_tool_calls_db(db_path, [("before", 1)])
    conn.execute("DROP TRIGGER messages_transcript_revision_update")
    assert _extract_tool_usage(str(db_path)) == {"before": 1}

    conn.execute("UPDATE messages SET tool_calls = ?", (_call("after"),))
    conn.commit()
    assert _extract_tool_usage(str(db_path)) == {"after": 1}


def test_tool_usage_is_read_again_after_cache_clear(tmp_path: Path, full_reads) -> None:
    db_path = tmp_path / "state.db"
    _make_tool_calls_db(db_path, [("a", 1)]).close()
    for expected in (1, 1, 2):
        if expected == 2:
            clear_cache()
        assert _extract_tool_usage(str(db_path)) == {"a": 1}
        assert len(full_reads) == expected


def test_tool_usage_does_not_read_every_message(tmp_path: Path, monkeypatch) -> None:
    clear_cache()
    db_path = tmp_path / "state.db"
    writer = _make_tool_calls_db(db_path, [(f"t{i}", i) for i in range(20_000)])
    steps = 0  # SQLite's own work counter: the same on every run

    def connect(path):
        def count():
            nonlocal steps
            steps += 1

        conn = sqlite3.connect(path)
        conn.set_progress_handler(count, 100)
        return conn

    # What reading all messages once costs
    conn = connect(db_path)
    conn.execute("SELECT tool_calls FROM messages ORDER BY timestamp DESC LIMIT 5").fetchall()
    everything, steps = steps, 0

    monkeypatch.setattr(
        sessions,
        "sqlite3",
        SimpleNamespace(connect=connect, OperationalError=sqlite3.OperationalError),
    )
    assert list(_extract_tool_usage(str(db_path), message_limit=2)) == ["t19999", "t19998"]
    assert steps < everything
    steps = 0
    _add_calls(writer, [("new", 20_000)])
    assert list(_extract_tool_usage(str(db_path), message_limit=2)) == ["new", "t19999"]
    assert steps < everything / 10
