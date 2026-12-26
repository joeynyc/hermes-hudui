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


# Content search returns the newest 30 hits. It looks for them among this many
# recently inserted messages (at most 5% of all) before reading every hit.
_CONTENT_LIMIT = 30
_RECENT_MESSAGES = 5000
_MAX_EARLIER = 100


def _content_rows(
    conn: sqlite3.Connection, match: str, only: str = "", *params: int
) -> list[sqlite3.Row]:
    """The newest messages matching ``match``, limited to hits that satisfy ``only``."""
    return conn.execute(
        f"""
        SELECT m.session_id, m.content, m.timestamp,
               s.title, s.source, s.started_at, s.message_count
        FROM messages_fts
        CROSS JOIN messages m ON messages_fts.rowid = m.rowid
        CROSS JOIN sessions s ON m.session_id = s.id
        WHERE messages_fts MATCH ? {only} AND s.source != 'tool'
          AND s.parent_session_id IS NULL
        ORDER BY m.timestamp DESC, m.rowid
        LIMIT {_CONTENT_LIMIT}
        """,
        (match, *params),
    ).fetchall()


def _earlier_messages(conn: sqlite3.Connection, rowid: int, timestamp: float) -> list[int] | None:
    """Messages up to ``rowid`` dated ``timestamp`` or later; None if too many to list.

    Takes one seek per session in Hermes' (session_id, timestamp) index. Also
    None without that index, because it would mean reading every message.
    """
    index = conn.execute("PRAGMA index_info(idx_messages_session)")
    if [column["name"] for column in index] != ["session_id", "timestamp"]:
        return None
    found = conn.execute(
        """
        SELECT m.rowid
        FROM sessions s
        CROSS JOIN messages m INDEXED BY idx_messages_session
          ON m.session_id = s.id
        WHERE m.timestamp >= ? AND m.rowid <= ?
        LIMIT ?
        """,
        (timestamp, rowid, _MAX_EARLIER + 1),
    ).fetchall()
    return None if len(found) > _MAX_EARLIER else [row[0] for row in found]


def _newest_content_rows(conn: sqlite3.Connection, match: str) -> list[sqlite3.Row]:
    """The newest messages matching ``match``, without joining every hit of a common word."""
    conn.execute("BEGIN")  # the queries below must see the same snapshot
    newest = conn.execute("SELECT MAX(rowid) FROM messages").fetchone()[0] or 0
    start = newest - min(_RECENT_MESSAGES, newest // 20)
    rows = _content_rows(conn, match, "AND messages_fts.rowid > ?", start)
    if len(rows) == _CONTENT_LIMIT and rows[-1]["timestamp"] is not None:
        # Insertion order is nearly, not strictly, timestamp order: add earlier
        # hits dated late enough to belong here.
        earlier = _earlier_messages(conn, start, rows[-1]["timestamp"])
        if earlier is not None:
            if earlier:
                ids = ",".join(map(str, earlier))
                rows = _content_rows(conn, match, f"AND messages_fts.rowid IN ({ids})") + rows
                # Stable, so equal timestamps stay in insertion order.
                rows.sort(key=lambda row: row["timestamp"], reverse=True)
            return rows[:_CONTENT_LIMIT]
    return _content_rows(conn, match)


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
