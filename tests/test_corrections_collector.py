import sqlite3
from pathlib import Path

import pytest

from backend.collectors.corrections import _extract_session_corrections

BASE = 1_700_000_000


def _make_state_db(home: Path, messages: list[tuple], *, index: bool = True) -> None:
    """Create state.db; ids follow the order of (role, content, timestamp)."""
    conn = sqlite3.connect(home / "state.db")
    conn.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            timestamp REAL NOT NULL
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


def test_equal_timestamps_keep_the_lowest_ids(tmp_path):
    _make_state_db(tmp_path, [("user", f"actually {i:05}", BASE) for i in range(3000)])

    assert _details(tmp_path) == [f"actually {i:05}" for i in range(20)]


def test_sparse_matches_are_found_in_the_whole_table(tmp_path):
    messages = [("user", "deploy the server", BASE + i) for i in range(4000)]
    for i in (0, 1700, 3999):
        messages[i] = ("user", f"that is wrong {i:05}", BASE + i)
    _make_state_db(tmp_path, messages)

    assert _details(tmp_path) == [f"that is wrong {i:05}" for i in (3999, 1700, 0)]
