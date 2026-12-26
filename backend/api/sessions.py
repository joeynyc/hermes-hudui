"""Sessions endpoints."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from backend.collectors.utils import default_hermes_dir
from backend.collectors.sessions import collect_sessions
from .serialize import to_dict

router = APIRouter()


def _db_path() -> Path:
    return Path(default_hermes_dir()) / "state.db"


def _like_pattern(text: str) -> str:
    """Substring LIKE pattern for ``text`` with ``%``, ``_`` and ``\\`` literal."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# A balanced "..." or a run without whitespace. A quote that has no partner is
# an ordinary character of its term.
_FTS_TERM = re.compile(r'"([^"]*)"|((?:[^\s"]|"(?![^"]*"))+)')


def _fts_match(text: str) -> str:
    """Quote each term so FTS5 reads it as a phrase; ``"foo bar"`` stays one term.

    A raw ``c++``, ``what's`` or ``foo-bar`` is a MATCH syntax error (or a
    column filter), which made content search silently return nothing.
    """
    terms = (phrase or term for phrase, term in _FTS_TERM.findall(text))
    return " ".join('"' + term.replace('"', '""') + '"' for term in terms)


@router.get("/sessions")
def get_sessions():
    return to_dict(collect_sessions())


# Content search shows the 30 newest matching messages. It first tries to find
# them among this many of the most recently inserted hits.
_CONTENT_LIMIT = 30
_RECENT_HITS = 5000

# CROSS JOIN keeps the hits as the outer loop.
_CONTENT_ROWS = """
    SELECT m.session_id, m.content, m.timestamp,
           s.title, s.source, s.started_at, s.message_count
    FROM ({hits}) hits
    CROSS JOIN messages m ON m.rowid = hits.id
    CROSS JOIN sessions s ON s.id = m.session_id
    WHERE s.source != 'tool' AND s.parent_session_id IS NULL
    ORDER BY m.timestamp DESC, m.rowid
    LIMIT ?
"""
_ROWS_FOR_IDS = _CONTENT_ROWS.format(hits="SELECT value AS id FROM json_each(?)")
_ROWS_FOR_MATCH = _CONTENT_ROWS.format(
    hits="SELECT rowid AS id FROM messages_fts WHERE messages_fts MATCH ?"
)


def _newer_message_before(conn: sqlite3.Connection, rowid: int, timestamp: float) -> bool:
    """Whether a message inserted before ``rowid`` is dated ``timestamp`` or later.

    One seek per session in Hermes' (session_id, timestamp) index. Answers True
    when that index is missing, because checking would mean reading every message.
    """
    index = conn.execute("PRAGMA index_info(idx_messages_session)")
    if [column["name"] for column in index] != ["session_id", "timestamp"]:
        return True
    return conn.execute(
        """
        SELECT 1
        FROM sessions s
        CROSS JOIN messages m INDEXED BY idx_messages_session
          ON m.session_id = s.id
        WHERE m.timestamp >= ? AND m.rowid < ?
        LIMIT 1
        """,
        (timestamp, rowid),
    ).fetchone() is not None


def _newest_content_rows(conn: sqlite3.Connection, match: str) -> list[sqlite3.Row]:
    """The newest messages matching ``match``, without joining every hit of a common word."""
    conn.execute("BEGIN")  # the queries below must see the same snapshot
    # One JSON row: fetching thousands of ids one by one trades the GIL for each
    # and slows parallel searches down.
    count, oldest, ids = conn.execute(
        """
        SELECT COUNT(*), MIN(id), json_group_array(id)
        FROM (SELECT rowid AS id FROM messages_fts WHERE messages_fts MATCH ?
              ORDER BY rowid DESC LIMIT ?)
        """,
        (match, _RECENT_HITS),
    ).fetchone()
    rows = conn.execute(_ROWS_FOR_IDS, (ids, _CONTENT_LIMIT)).fetchall()
    if count < _RECENT_HITS:
        return rows  # that was every hit

    # Insertion order is nearly, not strictly, timestamp order. The rows stand
    # only if no earlier message could displace the oldest of them.
    if len(rows) == _CONTENT_LIMIT:
        cutoff = rows[-1]["timestamp"]
        if cutoff is not None and not _newer_message_before(conn, oldest, cutoff):
            return rows
    return conn.execute(_ROWS_FOR_MATCH, (match, _CONTENT_LIMIT)).fetchall()


@router.get("/sessions/search")
def search_sessions(q: str = Query(..., min_length=1)):
    """Search sessions by title or message content using FTS."""
    db = _db_path()
    if not db.exists():
        return []

    results: list[dict] = []
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row

        # Search sessions table by title
        title_rows = conn.execute(
            """
            SELECT id, source, title, started_at, message_count, tool_call_count
            FROM sessions
            WHERE title LIKE ? ESCAPE '\\' AND source != 'tool'
              AND parent_session_id IS NULL
            ORDER BY started_at DESC
            LIMIT 20
            """,
            (_like_pattern(q),),
        ).fetchall()

        seen_ids = set()
        for row in title_rows:
            seen_ids.add(row["id"])
            results.append({
                "session_id": row["id"],
                "source": row["source"],
                "title": row["title"] or row["id"][:8],
                "started_at": row["started_at"],
                "message_count": row["message_count"],
                "match_type": "title",
                "snippet": None,
            })

        # Search message content via FTS
        try:
            fts_rows = _newest_content_rows(conn, _fts_match(q))

            for row in fts_rows:
                sid = row["session_id"]
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                # Build a short snippet around the match
                content = row["content"] or ""
                idx = content.lower().find(q.lower())
                if idx >= 0:
                    start = max(0, idx - 40)
                    end = min(len(content), idx + len(q) + 60)
                    snippet = ("…" if start > 0 else "") + content[start:end] + ("…" if end < len(content) else "")
                else:
                    snippet = content[:100]

                results.append({
                    "session_id": sid,
                    "source": row["source"],
                    "title": row["title"] or sid[:8],
                    "started_at": row["started_at"],
                    "message_count": row["message_count"],
                    "match_type": "content",
                    "snippet": snippet,
                })
        except Exception:
            pass  # FTS may not be available

        conn.close()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return results[:25]


@router.get("/sessions/{session_id}/messages")
def get_session_messages(
    session_id: str, limit: int = Query(200, ge=1, le=1000)
):
    """Fetch full message transcript for a session."""
    db = _db_path()
    if not db.exists():
        raise HTTPException(status_code=404, detail="Database not found")

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        # Verify session exists
        session = conn.execute(
            "SELECT id, title, source, started_at FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")

        messages = conn.execute(
            """
            SELECT id, role, content, timestamp, tool_calls, reasoning, token_count
            FROM messages
            WHERE session_id = ?
            ORDER BY timestamp ASC
            LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()

        return {
            "session_id": session_id,
            "title": session["title"] or session_id[:8],
            "source": session["source"],
            "started_at": session["started_at"],
            "messages": [
                {
                    "id": row["id"],
                    "role": row["role"],
                    "content": row["content"] or "",
                    "timestamp": row["timestamp"],
                    "tool_calls": row["tool_calls"],
                    "reasoning": row["reasoning"],
                    "token_count": row["token_count"] or 0,
                }
                for row in messages
                if row["role"] in ("user", "assistant")  # skip system/tool noise
            ],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
