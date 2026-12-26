import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.collectors import corrections
from backend.collectors.corrections import _extract_session_corrections

BASE = 1_700_000_000


def _make_state_db(
    home: Path, messages: list[tuple], *, index: bool = True, timestamp: str = "REAL NOT NULL",
) -> None:
    """Create state.db; ids follow the order of (role, content, timestamp)."""
    conn = sqlite3.connect(home / "state.db")
    conn.executescript(
        f"""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            timestamp {timestamp}
        );
        INSERT INTO sessions VALUES ('s0', 'first'), ('s1', NULL);
        """
    )
    if index:
        conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        [(f"s{i % 2}", *message) for i, message in enumerate(messages)],
    )
    conn.commit()
    conn.close()


def _details(home: Path) -> list[str]:
    return [c.detail for c in _extract_session_corrections(str(home))]


@pytest.mark.parametrize("index", [True, False])
def test_old_id_with_new_timestamp_is_kept(tmp_path, index):
    # Enough messages that the first read does not reach the start of the table.
    messages = [("user", f"actually {i:05}", BASE + i) for i in range(3000)]
    messages[5] = ("user", "actually late clock", BASE + 2990.5)
    messages[6] = ("user", "actually far ahead", BASE + 9000)
    messages[7] = ("assistant", "actually not a user", BASE + 9001)
    messages[8] = ("user", None, BASE + 9002)
    _make_state_db(tmp_path, messages, index=index)

    newest = [f"actually {i:05}" for i in range(2999, 2981, -1)]
    assert _details(tmp_path) == [
        "actually far ahead", *newest[:9], "actually late clock", *newest[9:],
    ]


def test_new_id_with_old_timestamp_is_dropped(tmp_path):
    messages = [("user", f"actually {i:05}", BASE + i) for i in range(3000)]
    messages += [("user", f"actually imported {i}", BASE - 100 + i) for i in range(20)]
    _make_state_db(tmp_path, messages)

    assert _details(tmp_path) == [f"actually {i:05}" for i in range(2999, 2979, -1)]


def test_missing_timestamps_come_last_and_are_not_lost(tmp_path):
    # NULLs on both sides of the 5 dated ones, across the first read's edge.
    messages = [("user", f"actually {i:05}", None) for i in range(3000)]
    for i in (1, 2, 1000, 1500, 2999):
        messages[i] = ("user", f"actually {i:05}", BASE + i)
    _make_state_db(tmp_path, messages, timestamp="REAL")

    dated = {2999, 1500, 1000, 2, 1}
    undated = [i for i in range(3000) if i not in dated][:15]
    found = [f"actually {i:05}" for i in (2999, 1500, 1000, 2, 1, *undated)]
    assert _details(tmp_path) == found


@pytest.mark.parametrize("index", [True, False])
def test_messages_against_time_order_cost_about_one_scan(tmp_path, monkeypatch, index):
    # Ids run against time, so nearly every message is a late one. Looking all
    # of them up through the index costs several times a plain scan.
    messages = [
        ("user", f"actually {i:05}" if i % 25 == 0 else "deploy the server", BASE - i)
        for i in range(20_000)
    ]
    _make_state_db(tmp_path, messages, index=index)
    steps = 0  # SQLite's own work counter: the same on every run

    def connect(path):
        def count():
            nonlocal steps
            steps += 1

        conn = sqlite3.connect(path)
        conn.set_progress_handler(count, 100)
        return conn

    monkeypatch.setattr(corrections, "sqlite3", SimpleNamespace(connect=connect, Row=sqlite3.Row))
    assert _details(tmp_path) == [f"actually {i:05}" for i in range(0, 500, 25)]
    done, steps = steps, 0

    conn = connect(tmp_path / "state.db")
    conditions = " OR ".join("content LIKE ?" for _ in corrections.SESSION_KEYWORDS)
    conn.execute(
        f"SELECT content FROM messages WHERE role = 'user' AND ({conditions}) ORDER BY timestamp DESC LIMIT 20",
        [f"%{kw}%" for kw in corrections.SESSION_KEYWORDS],
    ).fetchall()
    conn.close()
    assert done < 1.25 * steps


def test_equal_timestamps_keep_the_lowest_ids(tmp_path):
    _make_state_db(tmp_path, [("user", f"actually {i:05}", BASE) for i in range(3000)])

    assert _details(tmp_path) == [f"actually {i:05}" for i in range(20)]


def test_sparse_matches_are_found_in_the_whole_table(tmp_path):
    messages = [("user", "deploy the server", BASE + i) for i in range(4000)]
    for i in (0, 1700, 3999):
        messages[i] = ("user", f"that is wrong {i:05}", BASE + i)
    _make_state_db(tmp_path, messages)

    assert _details(tmp_path) == [f"that is wrong {i:05}" for i in (3999, 1700, 0)]
