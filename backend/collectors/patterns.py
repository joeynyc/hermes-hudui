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
from typing import Iterable, NamedTuple, Sequence

from ..cache import get_cached_or_compute
from .models import (
    HourlyActivity,
    PatternsState,
    RepeatedPrompt,
    TaskCluster,
    ToolWorkflow,
)
from .utils import default_hermes_dir, parse_timestamp, safe_get

# Reread everything this often: bounds how long an in-place edit of an old
# message can stay unseen.
MEMO_MAX_AGE = 3600  # seconds
RECENT_MESSAGES = 200  # Hermes may still rewrite the prompt it is working on
MAX_PARTIAL_READ = 500  # sessions; beyond this one full read is as fast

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

    label: str
    prompt: str | None  # first prompt, normalized; None if there is none
    example: str
    user_messages: int
    tools: tuple[str, ...]


def _read_facts(
    conn: sqlite3.Connection, titles: dict[str, str], only: list[str] | None
) -> dict[str, _SessionFacts]:
    """Read the messages of the given sessions, or of all of them for None."""
    chosen, params = "", ()
    if only is not None:
        chosen, params = f"AND session_id IN ({','.join('?' * len(only))})", only

    first = dict(
        conn.execute(
            f"""
            SELECT session_id, content FROM (
                SELECT session_id, content,
                       ROW_NUMBER() OVER (
                           PARTITION BY session_id ORDER BY timestamp ASC, rowid
                       ) AS rn
                FROM messages WHERE role = 'user' {chosen}
            ) WHERE rn = 1
            """,
            params,
        )
    )
    user_messages = dict(
        conn.execute(
            f"""
            SELECT session_id, COUNT(*) FROM messages
            WHERE role = 'user' {chosen} GROUP BY session_id
            """,
            params,
        )
    )
    tools: dict[str, list[str]] = defaultdict(list)
    names: dict[str, str] = {}  # one string per tool instead of one per call
    for sid, tc_json in conn.execute(
        f"""
        SELECT session_id, tool_calls FROM messages
        WHERE tool_calls IS NOT NULL AND tool_calls != '' {chosen}
        ORDER BY session_id, timestamp ASC, rowid
        """,
        params,
    ):
        try:
            calls = json.loads(tc_json)
            if isinstance(calls, list):
                for call in calls:
                    name = call.get("function", {}).get("name", "")
                    if name:
                        tools[sid].append(names.setdefault(name, name))
        except Exception:
            continue

    facts = {}
    for sid in titles.keys() | user_messages.keys() | tools.keys() if only is None else only:
        first_msg = first.get(sid) or ""
        facts[sid] = _SessionFacts(
            label=_classify(f"{first_msg} {titles.get(sid) or ''}"),
            prompt=_normalize_prompt(first_msg) if first_msg else None,
            example=first_msg[:50],
            user_messages=user_messages.get(sid, 0),
            tools=tuple(tools.get(sid, ())),
        )
    return facts


class _FactsMemo:
    """Facts of every session, reading only the sessions that changed.

    A session is read again when its message count, newest message id or title
    differs. Editing an old message in place moves none of these, so sessions
    with recent messages are always read again, and the memo is thrown away
    after MEMO_MAX_AGE.
    """

    def __init__(self, source: tuple | None = None) -> None:
        self.source = source
        self.created = time.monotonic()
        self.last_row: tuple | None = None
        self.counts: dict[str, tuple[int, int]] = {}  # messages, newest id
        self.titles: dict[str, str] = {}
        self.facts: dict[str, _SessionFacts] = {}

    def is_valid(self, conn: sqlite3.Connection, source: tuple) -> bool:
        if source != self.source or time.monotonic() - self.created >= MEMO_MAX_AGE:
            return False
        if self.last_row is None:
            return True
        # Ids only grow, unless an older copy was restored into the same file.
        # Then the newest row seen is gone, or its id belongs to another one.
        row = conn.execute(
            "SELECT rowid, session_id, timestamp FROM messages WHERE rowid = ?",
            self.last_row[:1],
        ).fetchone()
        return row is not None and tuple(row) == self.last_row

    def _message_counts(self, conn: sqlite3.Connection) -> dict[str, tuple[int, int]]:
        """Message count and newest id of each session."""
        query = "SELECT session_id, COUNT(*), MAX(rowid) FROM messages {} GROUP BY session_id"
        if self.last_row:
            counts = dict(self.counts)
            # NOT INDEXED: walk the few new rows, not the whole session index.
            added = conn.execute(
                query.format("NOT INDEXED WHERE rowid > ?"), self.last_row[:1]
            )
            for sid, count, newest in added:
                counts[sid] = (counts.get(sid, (0, 0))[0] + count, newest)
            total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            if total == sum(count for count, _ in counts.values()):
                return counts
        # First read, or older messages were deleted: count everything.
        return {sid: (count, newest) for sid, count, newest in conn.execute(query.format(""))}

    def refresh(
        self, conn: sqlite3.Connection, titles: dict[str, str]
    ) -> dict[str, _SessionFacts]:
        counts = self._message_counts(conn)
        last_row = conn.execute(
            "SELECT rowid, session_id, timestamp FROM messages ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        recent = last_row[0] - RECENT_MESSAGES if last_row else 0

        sessions = counts.keys() | titles.keys()
        changed = [
            sid
            for sid in sessions
            if sid not in self.facts
            or counts.get(sid) != self.counts.get(sid)
            or titles.get(sid) != self.titles.get(sid)
            or (sid in counts and counts[sid][1] > recent)
        ]
        # IN (...) never matches NULL, which old schemas allow as a session id
        if len(changed) > MAX_PARTIAL_READ or None in changed:
            facts = _read_facts(conn, titles, None)
        else:
            facts = {sid: fact for sid, fact in self.facts.items() if sid in sessions}
            facts.update(_read_facts(conn, titles, changed))

        # Only now that every read succeeded
        self.last_row = tuple(last_row) if last_row else None
        self.counts, self.titles, self.facts = counts, titles, facts
        return facts


_memo = _FactsMemo()  # only of the database read last, so memory stays bounded
_memo_lock = threading.Lock()


def _collect_facts(
    conn: sqlite3.Connection, source: tuple, titles: dict[str, str]
) -> dict[str, _SessionFacts]:
    global _memo
    with _memo_lock:
        if not _memo.is_valid(conn, source):
            _memo = _FactsMemo(source)
        return _memo.refresh(conn, titles)


def _do_collect_patterns(db_path: str) -> PatternsState:
    """Actually collect pattern analytics (internal, uncached)."""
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
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("BEGIN")  # every query below sees the same commit

        cur.execute("""
            SELECT id, title, message_count, tool_call_count, started_at
            FROM sessions
            ORDER BY started_at DESC
        """)
        session_rows = cur.fetchall()
        facts = _collect_facts(
            conn,
            (db_path, stat.st_dev, stat.st_ino),
            {row["id"]: row["title"] for row in session_rows},
        )

        # Task clustering + repeated prompts
        for sid, title, msg_count, tool_count, started_at in session_rows:
            try:
                fact = facts[sid]
                started = parse_timestamp(started_at) or datetime.now()

                bucket = cluster_buckets[fact.label]
                bucket["count"] += 1
                bucket["msg_sum"] += msg_count or 0
                bucket["tool_sum"] += tool_count or 0
                if fact.prompt is not None:
                    if len(bucket["titles"]) < 3:
                        bucket["titles"].append(title or fact.example)

                    norm = fact.prompt
                    prompt_counts[norm] += 1
                    if norm not in prompt_last_seen or started > prompt_last_seen[norm]:
                        prompt_last_seen[norm] = started
            except Exception:
                continue

        # Hourly activity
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
            conn.close()  # also ends the read transaction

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
    by_id = sorted(facts, key=lambda sid: (sid is not None, sid))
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
