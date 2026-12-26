"""Tests for GET /sessions/search (backend/api/sessions.py).

Cases come from searches a user types into the sessions box: ``c++`` and
``what's`` are FTS5 syntax errors when passed to MATCH raw, and ``100%`` /
``snake_case`` are LIKE wildcards when interpolated into the title pattern.
The endpoint is a plain ``def`` so it is called directly, with ``HERMES_HOME``
pointed at a temporary state.db.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.api.sessions import search_sessions


@pytest.fixture
def state_db(tmp_path: Path, monkeypatch) -> sqlite3.Connection:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    conn = sqlite3.connect(str(tmp_path / "state.db"))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT, title TEXT, started_at REAL,
            message_count INTEGER, tool_call_count INTEGER,
            parent_session_id TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, content TEXT,
            timestamp REAL
        );
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            content, content='messages', content_rowid='id'
        );
        """
    )
    yield conn
    conn.close()


def _add_session(conn: sqlite3.Connection, sid: str, title: str, *messages: str) -> None:
    conn.execute(
        "INSERT INTO sessions VALUES (?, 'cli', ?, 1.0, ?, 0, NULL)",
        (sid, title, len(messages)),
    )
    for text in messages:
        cur = conn.execute(
            "INSERT INTO messages (session_id, content, timestamp) VALUES (?, ?, 1.0)",
            (sid, text),
        )
        conn.execute(
            "INSERT INTO messages_fts (rowid, content) VALUES (?, ?)",
            (cur.lastrowid, text),
        )
    conn.commit()


def _ids(results: list[dict]) -> set[str]:
    return {r["session_id"] for r in results}


@pytest.mark.parametrize("query", ["c++", "what's", 'say "hi"', "foo-bar", "(draft)"])
def test_content_search_survives_fts_syntax_characters(state_db, query: str) -> None:
    _add_session(state_db, "s1", "Untitled", f"we were talking about {query} yesterday")

    assert _ids(search_sessions(query)) == {"s1"}


def test_quoted_phrase_stays_one_phrase(state_db) -> None:
    _add_session(state_db, "s1", "Untitled", "foo-bar baz")
    _add_session(state_db, "s2", "Untitled", "foo and bar apart")

    assert _ids(search_sessions('"foo bar"')) == {"s1"}
    assert _ids(search_sessions("foo bar")) == {"s1", "s2"}


def test_quoted_phrase_combines_with_other_terms(state_db) -> None:
    _add_session(state_db, "s1", "Untitled", "c++ build of foo bar")
    _add_session(state_db, "s2", "Untitled", "foo bar in rust")
    _add_session(state_db, "s3", "Untitled", "c++ with foo and bar apart")

    assert _ids(search_sessions('c++ "foo bar"')) == {"s1"}


@pytest.mark.parametrize("query", ['"foo bar', 'foo bar"', 'foo "bar', '"foo" "bar'])
def test_unmatched_quote_is_searched_as_plain_terms(state_db, query: str) -> None:
    _add_session(state_db, "s1", "Untitled", "foo and bar apart")
    _add_session(state_db, "s2", "Untitled", "only foo")

    assert _ids(search_sessions(query)) == {"s1"}


def test_title_search_treats_percent_literally(state_db) -> None:
    _add_session(state_db, "s1", "Cut costs by 100% this year")
    _add_session(state_db, "s2", "100 ways to cook rice")

    assert _ids(search_sessions("100%")) == {"s1"}


def test_title_search_treats_underscore_literally(state_db) -> None:
    _add_session(state_db, "s1", "Refactor snake_case helpers")
    _add_session(state_db, "s2", "Refactor snakeXcase helpers")

    assert _ids(search_sessions("snake_case")) == {"s1"}


def test_plain_word_still_matches_message_content(state_db) -> None:
    _add_session(state_db, "s1", "Untitled", "deploying the gateway tonight")
    _add_session(state_db, "s2", "Untitled", "lunch plans")

    assert _ids(search_sessions("gateway")) == {"s1"}


@pytest.fixture
def common_word_db(state_db) -> sqlite3.Connection:
    """"deploy" in 800 messages over sessions s00 to s39, indexed like Hermes.

    The most recent 5% of messages hold one hit from each session, which is
    enough to answer without reading the rest.
    """
    state_db.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    for i in range(40):
        _add_session(state_db, f"s{i:02}", "Untitled")
    state_db.executemany(
        "INSERT INTO messages VALUES (?, ?, 'deploy', ?)",
        [(i + 1, f"s{i % 40:02}", float(i)) for i in range(800)],
    )
    state_db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")
    state_db.commit()
    return state_db


def _search_steps(monkeypatch, query: str) -> tuple[list[str], int]:
    """Session ids found, and how many hundred SQLite VM steps that took."""
    connect, steps = sqlite3.connect, []

    def counting_connect(path):
        conn = connect(path)
        conn.set_progress_handler(lambda: steps.append(1), 100)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", counting_connect)
        found = [r["session_id"] for r in search_sessions(query)]
    return found, len(steps)


def test_common_word_lists_newest_messages_first(common_word_db) -> None:
    expected = [f"s{i:02}" for i in range(39, 14, -1)]  # capped at 25 sessions

    assert [r["session_id"] for r in search_sessions("deploy")] == expected


def test_future_dated_message_is_found_without_reading_every_hit(
    common_word_db, monkeypatch
) -> None:
    common_word_db.execute("UPDATE messages SET timestamp = 5000 WHERE id = 6")
    common_word_db.commit()
    found, steps = _search_steps(monkeypatch, "deploy")
    common_word_db.execute("DROP INDEX idx_messages_session")
    all_found, all_steps = _search_steps(monkeypatch, "deploy")

    assert found[:3] == ["s05", "s39", "s38"]
    assert found == all_found
    assert steps < all_steps / 2


def test_common_word_after_importing_old_messages(common_word_db) -> None:
    # The last messages inserted are now the oldest ones.
    common_word_db.execute("UPDATE messages SET timestamp = 1000 - id")
    common_word_db.commit()

    assert [r["session_id"] for r in search_sessions("deploy")] == [
        f"s{i:02}" for i in range(25)
    ]


def test_common_word_looks_past_hits_in_hidden_sessions(common_word_db) -> None:
    common_word_db.execute("UPDATE messages SET session_id = 's00' WHERE id > 700")
    common_word_db.execute("UPDATE sessions SET source = 'tool' WHERE id < 's20'")
    common_word_db.execute("UPDATE sessions SET parent_session_id = 's00' WHERE id > 's22'")
    common_word_db.commit()

    assert [r["session_id"] for r in search_sessions("deploy")] == ["s22", "s21", "s20"]
