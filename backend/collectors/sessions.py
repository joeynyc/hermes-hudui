"""Collect session data from Hermes state.db."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

from ..cache import _cache_store, get_cached_or_compute
from .models import DailyStats, SessionInfo, SessionsState
from .utils import default_hermes_dir, safe_get

SESSION_LIST_LIMIT = 500
TOOL_USAGE_MESSAGE_LIMIT = 10_000
_tool_usage_lock = threading.Lock()


def _count_tools(tool_calls: str | bytes) -> dict[str, int]:
    """Count the tools called by one message, ignoring malformed calls."""
    usage: dict[str, int] = {}
    try:
        calls = json.loads(tool_calls)
        if isinstance(calls, list):
            for call in calls:
                name = call.get("function", {}).get("name", "unknown")
                usage[name] = usage.get(name, 0) + 1
    except Exception:
        pass
    return usage


def _read_tool_calls(conn: sqlite3.Connection, rest: str, *values) -> list[tuple]:
    """Return (timestamp, -rowid, tool counts), which sort like the messages."""
    # NOT INDEXED: walk the messages by id instead of through a session index
    rows = conn.execute(
        f"""SELECT timestamp, -rowid, tool_calls
            FROM messages NOT INDEXED
            WHERE tool_calls IS NOT NULL AND tool_calls != '' {rest}""",
        values,
    )
    return [(timestamp, key, _count_tools(calls)) for timestamp, key, calls in rows]


def _newest_tool_calls(conn: sqlite3.Connection, limit: int) -> list[tuple]:
    """Read back from the newest id, or everything if ids do not follow time."""
    lowest, unread = conn.execute(
        "SELECT (SELECT MIN(rowid) FROM messages), (SELECT MAX(rowid) FROM messages)"
    ).fetchone()
    # Hermes copies old messages to new ids when it compresses a session, so read
    # some more than needed.
    wanted = limit + limit // 10
    step = limit
    rows: list[tuple] = []
    try:
        while len(rows) < wanted and unread >= lowest:
            rows += _read_tool_calls(conn, "AND rowid > ? AND rowid <= ?", unread - step, unread)
            unread -= step
            step += step // 2
        rows = sorted(rows, reverse=True)[:limit]
        if unread < lowest:
            return rows

        # An unread id can still have a newer timestamp. The index finds those
        # without reading the messages; the + keeps SQLite from using the id instead.
        oldest = rows[-1][0]
        if isinstance(oldest, (int, float)):
            late = conn.execute(
                """SELECT rowid
                   FROM messages INDEXED BY idx_messages_session
                   WHERE timestamp >= ? AND +rowid <= ?
                   LIMIT ?""",
                (oldest, unread, limit),
            ).fetchall()
            if len(late) < limit:
                ids = json.dumps([row[0] for row in late])
                rows += _read_tool_calls(
                    conn, "AND rowid IN (SELECT value FROM json_each(?))", ids
                )
                return sorted(rows, reverse=True)[:limit]
    except (sqlite3.OperationalError, TypeError):  # no index, or not only numbers
        logger.debug("Reading all messages for tool usage", exc_info=True)
    return _read_tool_calls(conn, "ORDER BY timestamp DESC, rowid LIMIT ?", limit)


def _remembered_tool_calls(conn: sqlite3.Connection, db_path: str, limit: int) -> list[tuple]:
    """Add the new messages to those of the last read; read again after other changes."""
    # Hermes edits tool calls in place, and counts edits per session since 0.22.3.
    # Without that count an edit would go unnoticed, so nothing is remembered.
    if not conn.execute(
        """SELECT 1 FROM sqlite_master
           WHERE type = 'trigger' AND name = 'messages_transcript_revision_update'"""
    ).fetchone():
        return _newest_tool_calls(conn, limit)
    # Not their sum, which stays the same if an edited session is deleted meanwhile
    edits = conn.execute(
        """SELECT group_concat(id || ':' || transcript_revision)
           FROM sessions WHERE transcript_revision > 0"""
    ).fetchone()
    # The index that _newest_tool_calls reads too: one less to load from disk
    index = conn.execute("PRAGMA index_info(idx_messages_session)").fetchone()
    count = f"SELECT COUNT(*) FROM messages {'INDEXED BY idx_messages_session' if index else ''}"
    newest = "SELECT rowid, timestamp FROM messages WHERE rowid ="
    stat = os.stat(db_path)
    source = (stat.st_dev, stat.st_ino, limit, edits)

    key = f"tool_usage:{db_path}"
    rows = total = None
    entry = _cache_store.get(key)
    if entry and entry[1][0] == source:
        known, (_, known_total, last), _ = entry
        if last and conn.execute(f"{newest} ?", last[:1]).fetchone() == last:
            total = conn.execute(count).fetchone()[0]
            added = conn.execute(
                "SELECT COUNT(*) FROM messages NOT INDEXED WHERE rowid > ?", last[:1]
            ).fetchone()[0]
            if known_total + added == total:  # else messages were deleted
                rows = known
                if new := _read_tool_calls(conn, "AND rowid > ?", last[0]):
                    try:
                        rows = sorted(rows + new, reverse=True)[:limit]
                    except TypeError:  # not only numbers among the timestamps
                        rows = None
    if rows is None:
        rows = _newest_tool_calls(conn, limit)
    if total is None:  # last, as reading the index first slows down a cold disk
        total = conn.execute(count).fetchone()[0]
    last = conn.execute(f"{newest} (SELECT MAX(rowid) FROM messages)").fetchone()
    _cache_store[key] = (rows, (source, total, last), time.time())
    return rows


def _extract_tool_usage(
    db_path: str, message_limit: int = TOOL_USAGE_MESSAGE_LIMIT
) -> dict[str, int]:
    """Extract recent tool usage without loading the full messages table."""
    usage: dict[str, int] = {}
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        conn.text_factory = bytes  # damaged text only spoils its own message
        # Requests that find the database locked wait here together, not in turn
        conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone()
        with _tool_usage_lock:
            conn.execute("BEGIN")  # all reads must see the same messages
            newest = _remembered_tool_calls(conn, db_path, message_limit)
        for _, _, tools in newest:
            for name, count in tools.items():
                usage[name] = usage.get(name, 0) + count
    except Exception:
        logger.debug("Could not read tool usage from state.db", exc_info=True)
    finally:
        if conn:
            conn.close()
    return usage


def _table_columns(cursor: sqlite3.Cursor, table: str) -> set[str]:
    """Return the column names for a SQLite table."""
    cursor.execute(f"PRAGMA table_info({table})")
    return {str(row[1]) for row in cursor.fetchall()}


def _optional_column(columns: set[str], name: str, default: str = "NULL") -> str:
    return name if name in columns else f"{default} AS {name}"


def _human_session_where(columns: set[str]) -> str:
    """Filter to user-facing sessions, matching Hermes' current deny-list."""
    clauses = ["LOWER(COALESCE(source, '')) != 'tool'"]
    if {"parent_session_id", "end_reason"}.issubset(columns):
        clauses.append("""
            (
              parent_session_id IS NULL
              OR EXISTS (
                  SELECT 1 FROM sessions p
                  WHERE p.id = sessions.parent_session_id
                    AND p.end_reason = 'branched'
                    AND sessions.started_at >= p.ended_at
              )
            )
        """)
    return " AND ".join(clauses)


def _compression_tip(conn: sqlite3.Connection, session_id: str) -> str:
    """Mirror Hermes' compression-chain projection for session lists."""
    current = session_id
    for _ in range(100):
        row = conn.execute(
            """SELECT child.id
               FROM sessions parent
               JOIN sessions child ON child.parent_session_id = parent.id
               WHERE parent.id = ?
                 AND parent.end_reason = 'compression'
                 AND child.started_at >= COALESCE(parent.ended_at, 0)
               ORDER BY child.started_at DESC
               LIMIT 1""",
            (current,),
        ).fetchone()
        if row is None:
            return current
        current = row["id"]
    return current


def _parse_model(row: sqlite3.Row) -> str | None:
    """Prefer Hermes' direct model column, falling back to old model_config JSON."""
    model = safe_get(row, "model")
    if model:
        return model

    mc_raw = safe_get(row, "model_config")
    if mc_raw:
        try:
            mc = json.loads(mc_raw)
            return mc.get("model") or mc.get("default")
        except (json.JSONDecodeError, TypeError):
            pass
    return None


def _session_from_row(row: sqlite3.Row) -> SessionInfo:
    started_raw = safe_get(row, "started_at", 0)
    started = datetime.fromtimestamp(started_raw)
    ended_raw = safe_get(row, "ended_at")
    ended = datetime.fromtimestamp(ended_raw) if ended_raw else None

    last_activity_raw = safe_get(row, "last_activity_at")
    last_activity = (
        datetime.fromtimestamp(last_activity_raw) if last_activity_raw else None
    )
    return SessionInfo(
        id=safe_get(row, "id", ""),
        source=safe_get(row, "source", "unknown"),
        title=safe_get(row, "title"),
        started_at=started,
        ended_at=ended,
        message_count=safe_get(row, "message_count", 0),
        tool_call_count=safe_get(row, "tool_call_count", 0),
        input_tokens=safe_get(row, "input_tokens", 0),
        output_tokens=safe_get(row, "output_tokens", 0),
        cache_read_tokens=safe_get(row, "cache_read_tokens", 0),
        cache_write_tokens=safe_get(row, "cache_write_tokens", 0),
        reasoning_tokens=safe_get(row, "reasoning_tokens", 0),
        estimated_cost_usd=safe_get(row, "estimated_cost_usd", 0.0),
        model=_parse_model(row),
        profile_name=safe_get(row, "profile_name"),
        hidden=bool(safe_get(row, "hidden", 0)),
        pinned=bool(safe_get(row, "pinned", 0)),
        last_activity_at=last_activity,
        last_activity_description=safe_get(row, "last_activity_description"),
        handoff_state=safe_get(row, "handoff_state"),
        handoff_platform=safe_get(row, "handoff_platform"),
        billing_provider=safe_get(row, "billing_provider"),
        git_branch=safe_get(row, "git_branch"),
    )


def iter_recent_sessions(
    conn: sqlite3.Connection, limit: int = SESSION_LIST_LIMIT
) -> Iterator[SessionInfo]:
    """Yield user-facing sessions newest first, reading rows only as consumed.

    Compressed sessions are replaced by their live continuation and unparseable
    rows are skipped; both still count toward ``limit``.
    """
    columns = _table_columns(conn.cursor(), "sessions")
    select = """
        SELECT id, source, title, started_at, ended_at,
               message_count, tool_call_count,
               input_tokens, output_tokens,
               cache_read_tokens, cache_write_tokens,
               reasoning_tokens, estimated_cost_usd, model_config,
               {model},
               {parent_session_id},
               {end_reason},
               {profile_name},
               {hidden},
               {pinned},
               {last_activity_at},
               {last_activity_description},
               {handoff_state},
               {handoff_platform},
               {billing_provider},
               {git_branch}
        FROM sessions
    """.format(
        model=_optional_column(columns, "model"),
        parent_session_id=_optional_column(columns, "parent_session_id"),
        end_reason=_optional_column(columns, "end_reason"),
        profile_name=_optional_column(columns, "profile_name"),
        hidden=_optional_column(columns, "hidden", "0"),
        pinned=_optional_column(columns, "pinned", "0"),
        last_activity_at=_optional_column(columns, "last_activity_at"),
        last_activity_description=_optional_column(
            columns, "last_activity_description"
        ),
        handoff_state=_optional_column(columns, "handoff_state"),
        handoff_platform=_optional_column(columns, "handoff_platform"),
        billing_provider=_optional_column(columns, "billing_provider"),
        git_branch=_optional_column(columns, "git_branch"),
    )
    rows = conn.execute(
        f"{select} WHERE {_human_session_where(columns)}"
        " ORDER BY started_at DESC LIMIT ?",
        (limit,),
    )
    for row in rows:
        try:
            if safe_get(row, "end_reason") == "compression":
                tip_id = _compression_tip(conn, safe_get(row, "id", ""))
                if tip_id != safe_get(row, "id", ""):
                    tip = conn.execute(f"{select} WHERE id = ?", (tip_id,)).fetchone()
                    if tip:
                        row = tip
            session = _session_from_row(row)
        except Exception:
            logger.warning("Skipping unparseable session row", exc_info=True)
            continue
        yield session


def _do_collect_sessions(
    db_path: str,
    session_limit: int = SESSION_LIST_LIMIT,
    totals_only: bool = False,
) -> SessionsState:
    """Actually read sessions from SQLite (internal, uncached)."""
    sessions: list[SessionInfo] = []
    daily_stats: list[DailyStats] = []
    aggregate_by_source: dict[str, int] = {}
    earliest_started_at: datetime | None = None
    latest_started_at: datetime | None = None

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        columns = _table_columns(cursor, "sessions")
        human_session_where = _human_session_where(columns)

        if not totals_only:
            sessions.extend(iter_recent_sessions(conn, session_limit))

        cursor.execute(
            """
            SELECT source, COUNT(*) AS count,
                   MIN(started_at) AS earliest_started_at,
                   MAX(started_at) AS latest_started_at
            FROM sessions
            WHERE {human_session_where}
            GROUP BY source
        """.format(human_session_where=human_session_where)
        )
        for row in cursor.fetchall():
            source = safe_get(row, "source", "unknown")
            aggregate_by_source[source] = safe_get(row, "count", 0)
            earliest = safe_get(row, "earliest_started_at")
            latest = safe_get(row, "latest_started_at")
            if earliest:
                parsed = datetime.fromtimestamp(earliest)
                earliest_started_at = (
                    parsed
                    if earliest_started_at is None
                    else min(earliest_started_at, parsed)
                )
            if latest:
                parsed = datetime.fromtimestamp(latest)
                latest_started_at = (
                    parsed
                    if latest_started_at is None
                    else max(latest_started_at, parsed)
                )

        # Daily stats
        cursor.execute(
            """
            SELECT date(started_at, 'unixepoch') as day,
                   COUNT(*) as sessions,
                   SUM(message_count) as msgs,
                   SUM(tool_call_count) as tools,
                   SUM(input_tokens + output_tokens) as tokens
            FROM sessions
            WHERE {human_session_where}
            GROUP BY day
            ORDER BY day
        """.format(human_session_where=human_session_where)
        )

        for row in cursor.fetchall():
            try:
                daily_stats.append(
                    DailyStats(
                        date=safe_get(row, "day", ""),
                        sessions=safe_get(row, "sessions", 0),
                        messages=safe_get(row, "msgs", 0),
                        tool_calls=safe_get(row, "tools", 0),
                        tokens=safe_get(row, "tokens", 0),
                    )
                )
            except Exception:
                logger.warning("Skipping unparseable daily stats row", exc_info=True)
                continue

        conn.close()
    except Exception:
        if totals_only:
            raise  # a failed refresh must not replace good totals with zeros
        logger.warning("Error reading sessions from state.db", exc_info=True)

    # Tool usage
    tool_usage = {} if totals_only else _extract_tool_usage(db_path)

    return SessionsState(
        sessions=sessions,
        daily_stats=daily_stats,
        tool_usage=tool_usage,
        aggregate_by_source=aggregate_by_source,
        earliest_started_at=earliest_started_at,
        latest_started_at=latest_started_at,
    )


def collect_session_totals(hermes_dir: str | None = None) -> SessionsState:
    """Collect totals without the session list and tool usage: quick, so not cached."""
    db_path = Path(default_hermes_dir(hermes_dir)) / "state.db"
    if not db_path.exists():
        return SessionsState()
    return _do_collect_sessions(str(db_path), totals_only=True)


def collect_sessions(hermes_dir: str | None = None) -> SessionsState:
    """Collect session data from state.db (cached, invalidates on db change)."""
    if hermes_dir is None:
        hermes_dir = default_hermes_dir(hermes_dir)

    db_path = Path(hermes_dir) / "state.db"
    if not db_path.exists():
        return SessionsState()

    return get_cached_or_compute(
        cache_key=f"sessions:{hermes_dir}",
        compute_fn=lambda: _do_collect_sessions(str(db_path)),
        file_paths=[db_path],
        ttl=30,  # 30 second cache even if file unchanged
    )
