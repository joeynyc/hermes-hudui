import json
import os
import sqlite3
from pathlib import Path

import pytest

from backend.api.cache import cache_clear
from backend.collectors import patterns


@pytest.fixture(autouse=True)
def _fresh_memo():
    patterns.clear_memo()


_ADD_SESSION = (
    "INSERT INTO sessions (id, title, started_at, message_count, tool_call_count)"
    " VALUES (?, ?, ?, 0, 0)"
)
_TRACK_EDITS = """
    ALTER TABLE sessions ADD COLUMN transcript_revision INTEGER NOT NULL DEFAULT 0;
    CREATE TRIGGER messages_transcript_revision_update
    AFTER UPDATE OF role, content, tool_calls ON messages
    BEGIN
        UPDATE sessions SET transcript_revision = transcript_revision + 1
        WHERE id = new.session_id;
    END;
"""


def _make_db(path: Path, sessions: int = 6, tracks_edits: bool = True) -> sqlite3.Connection:
    """A Hermes database; before 0.22.3 it did not track edits of messages."""
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, title TEXT, started_at REAL,
            message_count INTEGER, tool_call_count INTEGER
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
            role TEXT NOT NULL, content TEXT, tool_calls TEXT, timestamp REAL NOT NULL
        );
        CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
        """
    )
    if tracks_edits:
        conn.executescript(_TRACK_EDITS)
    for n in range(sessions):
        conn.execute(_ADD_SESSION, (f"s{n}", f"title {n}", 1000.0 + n))
        _add_turn(conn, f"s{n}", "fix the bug", "abc")
    conn.commit()
    return conn


def _calls(tools: str) -> str:
    return json.dumps([{"function": {"name": name}} for name in tools])


def _add_turn(conn: sqlite3.Connection, sid: str, prompt: str, tools: str) -> None:
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, tool_calls, timestamp)"
        " VALUES (?, ?, ?, ?, 5)",
        [(sid, "user", prompt, None), (sid, "assistant", "", _calls(tools))],
    )
    conn.execute("UPDATE sessions SET message_count = message_count + 2 WHERE id = ?", (sid,))
    conn.commit()


def _from_scratch(path: Path) -> patterns.PatternsState:
    kept, patterns._memo = patterns._memo, None
    try:
        return patterns._do_collect_patterns(str(path))
    finally:
        patterns._memo = kept


@pytest.mark.parametrize("tracks_edits", [True, False])
def test_patterns_follow_every_kind_of_change(tmp_path: Path, tracks_edits: bool) -> None:
    db = tmp_path / "state.db"
    conn = _make_db(db, tracks_edits=tracks_edits)
    backup = sqlite3.connect(":memory:")
    conn.backup(backup)

    def restore_and_grow_past_the_old_end() -> None:
        # Same file, and the ids lost in the restore are handed out again.
        backup.backup(conn)
        for _ in range(3):
            _add_turn(conn, "s5", "deploy", "xyz")

    def edit_tools(sid: str, calls: str | None) -> None:
        conn.execute(
            "UPDATE messages SET tool_calls = ? WHERE role = 'assistant' AND session_id = ?",
            (calls, sid),
        )

    def replace_file() -> None:
        _make_db(tmp_path / "other.db", sessions=2, tracks_edits=tracks_edits).close()
        os.replace(tmp_path / "other.db", db)

    changes = [
        lambda: _add_turn(conn, "s1", "explain", "abca"),
        lambda: conn.execute("UPDATE sessions SET title = 'refactor' WHERE id = 's2'"),
        lambda: conn.execute(_ADD_SESSION, ("new", "docs", 1.0)),
        lambda: conn.execute("UPDATE messages SET content = 'edited' WHERE id <= 3"),
        lambda: edit_tools("s5", _calls("xyzxyz")),
        lambda: edit_tools("s4", None),
        lambda: conn.execute("DELETE FROM messages WHERE id = 1"),
        lambda: conn.execute("DELETE FROM messages WHERE session_id = 's3'"),
        lambda: conn.execute("DELETE FROM sessions WHERE id IN ('s3', 's4')"),
        restore_and_grow_past_the_old_end,
        replace_file,
    ]
    patterns._do_collect_patterns(str(db))
    for number, change in enumerate(changes):
        change()
        conn.commit()
        state = patterns._do_collect_patterns(str(db))
        assert state == _from_scratch(db), f"change {number}"
        assert state.total_user_messages > 0


def test_patterns_reads_only_changed_sessions(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "state.db"
    conn = _make_db(db)
    reads = []
    read_facts = patterns._read_facts

    def spy(conn, last_id, only=None):
        reads.append(only)
        return read_facts(conn, last_id, only)

    monkeypatch.setattr(patterns, "_read_facts", spy)
    patterns._do_collect_patterns(str(db))
    _add_turn(conn, "s2", "deploy", "abc")
    patterns._do_collect_patterns(str(db))
    conn.execute("UPDATE messages SET tool_calls = '[]' WHERE id = 2")
    conn.commit()
    patterns._do_collect_patterns(str(db))

    assert reads == [None, ["s2"], ["s0"]]


@pytest.mark.parametrize("tracks_edits", [True, False])
def test_patterns_edited_messages_show_on_next_read(tmp_path: Path, tracks_edits: bool) -> None:
    # Hermes rewrites prompts and tool calls in place, also in old sessions
    db = tmp_path / "state.db"
    conn = _make_db(db, tracks_edits=tracks_edits)
    patterns._do_collect_patterns(str(db))

    conn.execute("UPDATE messages SET content = 'deploy it' WHERE role = 'user'")
    conn.commit()
    state = patterns._do_collect_patterns(str(db))
    assert [(p.pattern, p.count) for p in state.repeated_prompts] == [("deploy it", 6)]
    assert [c.label for c in state.clusters] == ["config/ops"]

    conn.execute("UPDATE messages SET tool_calls = ? WHERE id = 2", (_calls("xyz"),))
    conn.commit()
    state = patterns._do_collect_patterns(str(db))
    assert [(w.tool_sequence, w.count) for w in state.tool_workflows] == [
        (list("abc"), 5),
        (list("xyz"), 1),
    ]


def test_patterns_edit_is_not_hidden_by_a_deleted_session(tmp_path: Path) -> None:
    # The number of edits in all sessions together stays the same here
    db = tmp_path / "state.db"
    conn = _make_db(db, sessions=1)
    conn.execute(_ADD_SESSION, ("empty", "old", 1.0))
    conn.execute("UPDATE sessions SET transcript_revision = 1 WHERE id = 'empty'")
    conn.commit()
    patterns._do_collect_patterns(str(db))

    conn.execute("DELETE FROM sessions WHERE id = 'empty'")
    conn.execute("UPDATE messages SET tool_calls = ? WHERE id = 2", (_calls("xyz"),))
    conn.commit()

    state = patterns._do_collect_patterns(str(db))
    assert [w.tool_sequence for w in state.tool_workflows] == [list("xyz")]


@pytest.mark.parametrize("reread", ["clear cache", "max age"])
def test_patterns_everything_is_read_again(tmp_path: Path, reread: str) -> None:
    db = tmp_path / "state.db"
    conn = _make_db(db)
    patterns._do_collect_patterns(str(db))
    # An edit that is not counted, as if made by another program
    conn.execute("UPDATE messages SET tool_calls = ? WHERE id % 2 = 0", (_calls("xyz"),))
    conn.execute("UPDATE sessions SET transcript_revision = 0")
    conn.commit()

    if reread == "clear cache":
        cache_clear()
    else:
        created = patterns._memo.created - patterns.MEMO_MAX_AGE
        patterns._memo = patterns._memo._replace(created=created)

    state = patterns._do_collect_patterns(str(db))
    assert [w.tool_sequence for w in state.tool_workflows] == [list("xyz")]


def test_patterns_does_not_block_writers_between_queries(tmp_path: Path, monkeypatch) -> None:
    # Without WAL, a read transaction around all queries would lock Hermes out
    db = tmp_path / "state.db"
    _make_db(db).close()
    writer = sqlite3.connect(db, timeout=0)
    written = []
    parse_timestamp = patterns.parse_timestamp

    def write_meanwhile(value):
        if not written:
            _add_turn(writer, "s0", "deploy", "abc")
            written.append(True)
        return parse_timestamp(value)

    monkeypatch.setattr(patterns, "parse_timestamp", write_meanwhile)
    patterns._do_collect_patterns(str(db))

    assert written
    assert patterns._do_collect_patterns(str(db)) == _from_scratch(db)


def test_patterns_full_read_lets_writers_in_without_wal(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "state.db"
    _make_db(db).close()
    writer = sqlite3.connect(db, timeout=0)
    monkeypatch.setattr(patterns, "SESSIONS_PER_READ", 2)
    loads = json.loads
    written = []

    def write_meanwhile(text):
        if len(written) < 4:
            # Raises "database is locked" if the whole read is one query
            _add_turn(writer, f"s{5 - len(written)}", "deploy", "xyz")
            writer.execute("UPDATE messages SET tool_calls = '[]' WHERE id = 2")
            writer.commit()
            written.append(True)
        return loads(text)

    monkeypatch.setattr(patterns.json, "loads", write_meanwhile)
    patterns._do_collect_patterns(str(db))
    monkeypatch.undo()

    assert len(written) == 4
    assert patterns._do_collect_patterns(str(db)) == _from_scratch(db)


def test_patterns_forget_a_message_that_existed_only_during_a_read(
    tmp_path: Path, monkeypatch
) -> None:
    db = tmp_path / "state.db"
    conn = _make_db(db)
    read_facts = patterns._read_facts

    def spy(*args):
        _add_turn(conn, "s0", "deploy", "xyz")
        facts = read_facts(*args)
        conn.execute("DELETE FROM messages WHERE id > 12")
        conn.commit()
        return facts

    monkeypatch.setattr(patterns, "_read_facts", spy)
    patterns._do_collect_patterns(str(db))
    monkeypatch.undo()

    assert patterns._do_collect_patterns(str(db)) == _from_scratch(db)


@pytest.mark.parametrize("has_index", [True, False])
def test_patterns_read_in_steps_equals_one_read(
    tmp_path: Path, monkeypatch, has_index: bool
) -> None:
    db = tmp_path / "state.db"
    conn = _make_db(db, sessions=7, tracks_edits=False)
    conn.executescript(
        """
        ALTER TABLE messages RENAME TO strict;
        DROP INDEX idx_messages_session;
        CREATE TABLE messages AS SELECT * FROM strict;
        """
    )
    if has_index:
        conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    # Without a session row, before, between and after the others
    for sid in (None, "", "a", "s3x", "zz"):
        _add_turn(conn, sid, "deploy", "xyz")
    monkeypatch.setattr(patterns, "SESSIONS_PER_READ", 2)
    in_steps = patterns._do_collect_patterns(str(db))
    conn.execute("PRAGMA journal_mode = WAL")

    assert in_steps.total_user_messages == 12
    assert in_steps == patterns._do_collect_patterns(str(db))


def test_patterns_ties_keep_session_order(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    conn = _make_db(db, sessions=0)
    for sid, started, tools in (("b", 3.0, "xyz"), ("c", 2.0, "pqr"), ("a", 1.0, "mno")):
        conn.execute(_ADD_SESSION, (sid, f"fix {sid}", started))
        _add_turn(conn, sid, "fix it", tools)

    state = patterns._do_collect_patterns(str(db))

    # Examples: newest session first. Equal workflows: by session id.
    assert state.clusters[0].example_titles == ["fix b", "fix c", "fix a"]
    assert ["".join(w.tool_sequence) for w in state.tool_workflows] == ["mno", "xyz", "pqr"]


def test_patterns_accept_null_session_ids(tmp_path: Path) -> None:
    # Old schemas allow them; they must neither raise nor vanish on the second,
    # incremental read
    path = tmp_path / "state.db"
    conn = _make_db(path, sessions=1, tracks_edits=False)
    conn.executescript(
        """
        ALTER TABLE messages RENAME TO strict;
        CREATE TABLE messages AS SELECT * FROM strict;
        """
    )
    _add_turn(conn, None, "lost prompt", "xyz")

    for _ in range(2):
        state = patterns._do_collect_patterns(str(path))
        assert state.total_user_messages == 2
        assert [w.tool_sequence for w in state.tool_workflows] == [list("xyz"), list("abc")]
    conn.close()
