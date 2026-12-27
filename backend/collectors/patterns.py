"""Collect prompt pattern analytics from Hermes state.db."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from itertools import chain
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple, Sequence

from ..cache import get_cached_or_compute
from .models import (
    HourlyActivity,
    PatternsState,
    RepeatedPrompt,
    TaskCluster,
    ToolWorkflow,
)
from .utils import default_hermes_dir, parse_timestamp, safe_get

MEMO_MAX_AGE = 3600  # seconds
SESSIONS_PER_READ = 200

# First match wins
_CLUSTERS = [
    (
        "git ops",
        [
            "commit",
            "push",
            "pull",
            "merge",
            "branch",
            "rebase",
            " pr ",
            "pull request",
            "release",
            "tag",
            "stash",
        ],
    ),
    (
        "debugging",
        [
            "fix",
            "bug",
            "error",
            "broken",
            "failing",
            "crash",
            "traceback",
            "exception",
            "not work",
            "doesn't work",
        ],
    ),
    (
        "code gen",
        [
            "create",
            "implement",
            "add feature",
            "build",
            "write a",
            "new function",
            "new class",
            "generate",
        ],
    ),
    (
        "refactor",
        [
            "refactor",
            "rename",
            "clean up",
            "simplify",
            "extract",
            "reorganize",
            "restructure",
            "move",
        ],
    ),
    (
        "research",
        [
            "explain",
            "how does",
            "what is",
            "what are",
            "find",
            "search",
            "look at",
            "investigate",
            "understand",
        ],
    ),
    (
        "config/ops",
        [
            "install",
            "configure",
            "setup",
            "deploy",
            "env",
            "systemd",
            "cron",
            "docker",
            "service",
        ],
    ),
    ("docs", ["readme", "documentation", "comment", "docstring", "document"]),
]


def _classify(text: str) -> str:
    lower = text.lower()
    for label, keywords in _CLUSTERS:
        if any(kw in lower for kw in keywords):
            return label
    return "other"


def _normalize_prompt(text: str) -> str:
    return text.strip().lower()[:80]


def _top_trigrams(sequences: Iterable[Sequence[str]], n: int = 10) -> list[ToolWorkflow]:
    """Find the most common 3-tool subsequences across all sessions."""
    counts = Counter(chain.from_iterable(zip(seq, seq[1:], seq[2:]) for seq in sequences))
    return [
        ToolWorkflow(tool_sequence=list(trigram), count=count)
        for trigram, count in counts.most_common(n)
    ]


class _SessionFacts(NamedTuple):
    """What the report needs from the messages of one session."""

    first_prompt: int | None  # message id; the text is read on every request
    user_messages: int
    tools: tuple[str, ...]


class _Memo(NamedTuple):
    source: tuple
    created: float
    total: int  # messages
    last_row: tuple | None
    revisions: dict[str, int]  # edits per session, as counted by Hermes
    facts: dict[str, _SessionFacts]


_memo: _Memo | None = None  # only of the database read last
_labels: dict[int, str] = {}  # by hash of prompt and title, of the last request
_memo_lock = threading.Lock()


def clear_memo() -> None:
    """Read every message again on the next request."""
    global _memo
    with _memo_lock:
        _memo = None


def _message_rows(
    conn: sqlite3.Connection, last_id: int | None, only: list[str] | None
) -> Iterator[tuple]:
    """Prompts and tool calls up to ``last_id``, in order within each session.

    Without WAL, Hermes cannot commit while a query runs. Then read a few sessions
    at a time, and let SQLite copy the rows: fetching them from Hermes' table
    would wait for Python's other threads at every row.
    """
    has_wal = conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    steps: list[tuple[str, tuple]] = [("1", ())]
    if only is not None:
        steps = [("session_id IN (SELECT value FROM json_each(?))", (json.dumps(only),))]
    elif not has_wal and conn.execute("PRAGMA index_info(idx_messages_session)").fetchone():
        ids = [row[0] for row in conn.execute("SELECT id FROM sessions WHERE id > '' ORDER BY id")]
        if ends := ids[SESSIONS_PER_READ::SESSIONS_PER_READ]:
            # Ranges, as messages can lack a session row; old schemas allow NULL
            steps = [
                ("session_id IS NULL", ()),
                ("session_id <= ?", (ends[0],)),
                *(("session_id > ? AND session_id <= ?", pair) for pair in zip(ends, ends[1:])),
                ("session_id > ?", (ends[-1],)),
            ]

    def read(chosen: str, values: tuple) -> sqlite3.Cursor:
        query = f"""
            SELECT session_id, rowid AS id, role = 'user', tool_calls
            FROM messages
            WHERE {chosen} AND +rowid <= ?
              AND (role = 'user' OR (tool_calls IS NOT NULL AND tool_calls != ''))
            ORDER BY session_id, timestamp ASC, rowid
        """
        if has_wal:
            return conn.execute(query, (*values, last_id))
        conn.execute("DROP TABLE IF EXISTS temp.message_rows")
        conn.execute(f"CREATE TEMP TABLE message_rows AS {query}", (*values, last_id))
        return conn.execute("SELECT * FROM temp.message_rows ORDER BY rowid")

    return chain.from_iterable(read(*step) for step in steps)


def _read_facts(
    conn: sqlite3.Connection, last_id: int | None, only: list[str] | None = None
) -> dict[str, _SessionFacts]:
    """Read the messages of the given sessions, or of all of them."""
    first: dict[str, int] = {}
    user_messages: Counter = Counter()
    tools: dict[str, list[str]] = defaultdict(list)
    names: dict[str, str] = {}  # one string per tool instead of one per call
    for sid, message_id, is_user, tc_json in _message_rows(conn, last_id, only):
        if is_user:
            first.setdefault(sid, message_id)
            user_messages[sid] += 1
        if not tc_json:
            continue
        try:
            calls = json.loads(tc_json)
            if isinstance(calls, list):
                for call in calls:
                    name = call.get("function", {}).get("name", "")
                    if name:
                        tools[sid].append(names.setdefault(name, name))
        except Exception:
            continue
    return {
        sid: _SessionFacts(first.get(sid), user_messages[sid], tuple(tools.get(sid, ())))
        for sid in first.keys() | tools.keys()
    }


def _message_facts(conn: sqlite3.Connection, source: tuple) -> dict[str, _SessionFacts]:
    """Facts per session, reading only the sessions that changed if possible.

    Hermes edits messages in place, tool calls included. Since 0.22.3 a trigger
    counts those edits per session; without it everything is read every time.
    """
    global _memo
    with _memo_lock:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master"
            " WHERE type = 'trigger' AND name = 'messages_transcript_revision_update'"
        ).fetchone():
            _memo = None
            last_id = conn.execute("SELECT MAX(rowid) FROM messages").fetchone()[0]
            return _read_facts(conn, last_id)

        # Before the messages: what changes from here on is read again next time
        revisions = dict(
            conn.execute(
                "SELECT id, transcript_revision FROM sessions WHERE transcript_revision > 0"
            )
        )
        created = time.monotonic()
        facts = None
        if _memo and _memo.source == source and created - _memo.created < MEMO_MAX_AGE:
            last_id = _memo.last_row[0] if _memo.last_row else 0
            if _message_row(conn, last_id) == _memo.last_row:  # else an older copy was restored
                # NOT INDEXED: walk the few new rows, not the whole session index
                added = conn.execute(
                    "SELECT session_id, COUNT(*), MAX(rowid) FROM messages NOT INDEXED"
                    " WHERE rowid > ? GROUP BY session_id",
                    (last_id,),
                ).fetchall()
                total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                if total == _memo.total + sum(row[1] for row in added):  # else some were deleted
                    created = _memo.created
                    last_id = max((row[2] for row in added), default=last_id)
                    last_row = _message_row(conn, last_id)
                    changed = {row[0] for row in added}
                    changed.update(sid for sid, _ in revisions.items() ^ _memo.revisions.items())
                    facts = {sid: f for sid, f in _memo.facts.items() if sid not in changed}
                    facts.update(_read_facts(conn, last_id, list(changed)))
        if facts is None:
            total, last_id = conn.execute("SELECT COUNT(*), MAX(rowid) FROM messages").fetchone()
            last_row = _message_row(conn, last_id)
            facts = _read_facts(conn, last_id)
        _memo = _Memo(source, created, total, last_row, revisions, facts)
        return facts


def _message_row(conn: sqlite3.Connection, message_id: int | None) -> tuple | None:
    row = conn.execute(
        "SELECT rowid, session_id, timestamp FROM messages WHERE rowid = ?", (message_id,)
    ).fetchone()
    return tuple(row) if row else None


def _do_collect_patterns(db_path: str) -> PatternsState:
    """Actually collect pattern analytics (internal, uncached)."""
    global _labels
    cluster_buckets: dict[str, dict] = {
        label: {"count": 0, "msg_sum": 0, "tool_sum": 0, "titles": []}
        for label, _ in _CLUSTERS
    }
    cluster_buckets["other"] = {"count": 0, "msg_sum": 0, "tool_sum": 0, "titles": []}

    prompt_counts: Counter = Counter()
    prompt_last_seen: dict[str, datetime] = {}

    conn = None
    try:
        stat = os.stat(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA temp_store = MEMORY")
        cur = conn.cursor()

        cur.execute("""
            SELECT id, title, message_count, tool_call_count, started_at
            FROM sessions
            ORDER BY started_at DESC
        """)
        session_rows = cur.fetchall()
        facts = _message_facts(conn, (db_path, stat.st_dev, stat.st_ino))
        first_prompts = [f.first_prompt for f in facts.values() if f.first_prompt is not None]
        prompts = dict(
            conn.execute(
                "SELECT session_id, content FROM messages"
                " WHERE rowid IN (SELECT value FROM json_each(?))",
                (json.dumps(first_prompts),),
            ).fetchall()
        )

        # Task clustering + repeated prompts
        known_labels, labels = _labels, {}
        for sid, title, msg_count, tool_count, started_at in session_rows:
            try:
                first_msg = prompts.get(sid) or ""
                title = title or ""
                started = parse_timestamp(started_at) or datetime.now()

                combined = f"{first_msg} {title}"
                text_hash = hash(combined)
                label = known_labels.get(text_hash) or _classify(combined)
                labels[text_hash] = label
                bucket = cluster_buckets[label]
                bucket["count"] += 1
                bucket["msg_sum"] += msg_count or 0
                bucket["tool_sum"] += tool_count or 0
                if first_msg and len(bucket["titles"]) < 3:
                    bucket["titles"].append(title or first_msg[:50])

                if first_msg:
                    norm = _normalize_prompt(first_msg)
                    prompt_counts[norm] += 1
                    if norm not in prompt_last_seen or started > prompt_last_seen[norm]:
                        prompt_last_seen[norm] = started
            except Exception:
                continue
        _labels = labels

        # Hourly activity
        cur.row_factory = sqlite3.Row
        cur.execute("""
            SELECT CAST(strftime('%H', started_at, 'unixepoch', 'localtime') AS INTEGER) as hour,
                   COUNT(*) as sessions,
                   COALESCE(SUM(message_count), 0) as messages
            FROM sessions
            GROUP BY hour
            ORDER BY hour
        """)
        hour_map: dict[int, HourlyActivity] = {}
        for row in cur:
            try:
                h = safe_get(row, "hour", 0)
                hour_map[h] = HourlyActivity(
                    hour=h,
                    sessions=safe_get(row, "sessions", 0),
                    messages=safe_get(row, "messages", 0),
                )
            except Exception:
                continue

    except Exception:
        return PatternsState()
    finally:
        if conn:
            conn.close()

    clusters = []
    for label, bucket in cluster_buckets.items():
        if bucket["count"] == 0:
            continue
        clusters.append(
            TaskCluster(
                label=label,
                count=bucket["count"],
                avg_messages=bucket["msg_sum"] / bucket["count"],
                avg_tool_calls=bucket["tool_sum"] / bucket["count"],
                example_titles=bucket["titles"],
            )
        )
    clusters.sort(key=lambda c: -c.count)

    repeated = []
    for norm, count in prompt_counts.most_common(15):
        if count < 2:
            break
        repeated.append(
            RepeatedPrompt(
                pattern=norm,
                count=count,
                last_seen=prompt_last_seen.get(norm, datetime.now()),
                could_be_skill=count >= 3,
            )
        )

    hourly = [
        hour_map.get(h, HourlyActivity(hour=h, sessions=0, messages=0))
        for h in range(24)
    ]
    # In session id order, as SQLite sorts it: NULL first
    by_id = sorted(facts, key=lambda sid: sid or "")
    workflows = _top_trigrams(facts[sid].tools for sid in by_id)

    return PatternsState(
        clusters=clusters,
        repeated_prompts=repeated,
        hourly_activity=hourly,
        tool_workflows=workflows,
        total_user_messages=sum(f.user_messages for f in facts.values()),
    )


def collect_patterns(hermes_dir: str | None = None) -> PatternsState:
    """Collect prompt pattern analytics from state.db (cached)."""
    if hermes_dir is None:
        hermes_dir = default_hermes_dir()

    db_path = Path(hermes_dir) / "state.db"
    if not db_path.exists():
        return PatternsState()

    return get_cached_or_compute(
        cache_key=f"patterns:{hermes_dir}",
        compute_fn=lambda: _do_collect_patterns(str(db_path)),
        file_paths=[db_path],
        ttl=60,  # 60 second cache
    )
