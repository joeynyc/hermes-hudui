"""Show a turn's tool calls while Hermes works.

``hermes chat -Q`` prints nothing until the whole turn is over, but Hermes saves
each tool call to state.db before it runs it. This only reads: the hermes command
and the way it is stopped do not depend on it.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from pathlib import Path
from typing import Iterator

from .streamer import ChatStreamer

_POLL_S = 0.25
# Another hermes process this much older than ours has long created its session.
# Also how long an ended turn still counts as a possible owner of a new session.
_OVERLAP_S = 60


def tool_calls(raw: str) -> Iterator[tuple[str, str, dict]]:
    """Yield (id, name, arguments) for a message's ``tool_calls`` column."""
    calls = json.loads(raw)
    for call in calls if isinstance(calls, list) else [calls]:
        fn = call.get("function", {})
        try:
            args = json.loads(fn.get("arguments", "{}"))
        except Exception:
            args = {}
        yield (
            call.get("id") or call.get("call_id") or fn.get("name", "tool"),
            fn.get("name", "unknown"),
            args,
        )


def row_key(row: sqlite3.Row) -> tuple:
    """Identify a message; context compression copies rows but keeps these."""
    return row["timestamp"], row["tool_calls"], row["reasoning"]


class LiveTools:
    """Follows one turn in state.db from before Hermes starts until it answers."""

    _lock = threading.Lock()
    _turns: list["LiveTools"] = []  # running and recently ended ones
    _own_pids: deque[int] = deque(maxlen=200)

    def __init__(
        self,
        streamer: ChatStreamer,
        hermes_dir: Path,
        prompt: str,
        session_id: str | None,
    ):
        self.sent_rows: set[tuple] = set()
        self.sent_reasoning: set[str] = set()
        self._streamer = streamer
        self._db = hermes_dir / "state.db"
        self._prompt = prompt
        self._session_id = session_id
        self._pid = 0
        self._started_at = time.time()
        self._ended_at: float | None = None  # monotonic
        self._uncertain = False
        self._running: list[str] = []  # ids of unfinished cards
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Before the last row id is read: a turn that does not see this one yet
        # can then only claim a session that this one does not consider.
        with self._lock:
            now = time.monotonic()
            self._turns[:] = [
                t for t in self._turns
                if t._ended_at is None or now - t._ended_at < _OVERLAP_S
            ]
            self._turns.append(self)
        self._last_id: int | None = None
        try:
            with closing(self._connect()) as conn:
                row = conn.execute("SELECT MAX(rowid) FROM messages").fetchone()
            self._last_id = row[0] or 0
        except (sqlite3.Error, OSError):
            pass  # no usable database: the calls are shown after the turn

    def start(self, pid: int) -> None:
        """Follow the turn that the hermes process ``pid`` was started for."""
        self._pid = pid
        with self._lock:
            self._own_pids.append(pid)
        if self._last_id is not None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Show what is left and stop. Nothing is sent after this returns."""
        if self._ended_at is not None:
            return
        self._stop.set()
        if self._thread:
            self._thread.join()
            self._try_poll()
        self._finish_cards()
        self._ended_at = time.monotonic()

    def _run(self) -> None:
        last = None
        changed = False
        while not self._stop.wait(_POLL_S):
            state = self._db_state()
            # Once more after a change: a write can follow the read within the
            # resolution of the file times.
            if state != last or changed:
                changed = state != last
                last = state
                self._try_poll()
                if self._uncertain:
                    return

    def _db_state(self) -> list:
        """Tell cheaply whether anything was written, without opening the database."""
        state = []
        for name in ("state.db", "state.db-wal"):
            try:
                stat = self._db.with_name(name).stat()
                state.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
            except OSError:
                state.append(None)
        return state

    def _connect(self) -> sqlite3.Connection:
        uri = f"{self._db.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.1)
        conn.row_factory = sqlite3.Row
        return conn

    def _try_poll(self) -> None:
        try:
            with closing(self._connect()) as conn:
                self._poll(conn)
        except Exception:
            pass  # e.g. locked: the next poll or the read after the turn shows it

    def _poll(self, conn: sqlite3.Connection) -> None:
        if self._session_id is None:
            self._session_id = self._find_session(conn)
            if self._session_id is None:
                return
        rows = conn.execute(
            """SELECT rowid AS id, role, timestamp, tool_calls, tool_call_id, reasoning
               FROM messages WHERE session_id = ? AND rowid > ? ORDER BY rowid""",
            (self._session_id, self._last_id),
        ).fetchall()
        # Reasoning without a tool call may belong to the answer, which it
        # follows on the page. Hold it back until another call shows it does not.
        held: list[sqlite3.Row] = []
        for row in rows:
            if row["role"] == "tool":
                if row["tool_call_id"] in self._running:
                    self._running.remove(row["tool_call_id"])
                    self._streamer.emit_tool_end(row["tool_call_id"])
            elif row["timestamp"] >= self._started_at:  # not a copy of an older turn
                if row["tool_calls"]:
                    for shown in (*held, row):
                        self._show(shown)
                    held = []
                elif row["reasoning"]:
                    held.append(row)
            if not held:
                self._last_id = row["id"]

    def _show(self, row: sqlite3.Row) -> None:
        if row_key(row) in self.sent_rows:
            return
        self.sent_rows.add(row_key(row))
        self._finish_cards()  # of a call that got no result
        if row["reasoning"] and row["reasoning"] not in self.sent_reasoning:
            self.sent_reasoning.add(row["reasoning"])
            self._streamer.emit_reasoning(row["reasoning"])
        if row["tool_calls"]:
            for tool_id, name, args in tool_calls(row["tool_calls"]):
                self._running.append(tool_id)
                self._streamer.emit_tool_start(tool_id, name, args)

    def _finish_cards(self) -> None:
        for tool_id in self._running:
            self._streamer.emit_tool_end(tool_id)
        self._running.clear()

    def _find_session(self, conn: sqlite3.Connection) -> str | None:
        """Return the new session of this turn, but only when it cannot be another's.

        Hermes prints the id of a new session only at the end. Until then the
        session is known by its first message. Every ``hermes chat`` registers its
        process before it creates a session, so if none but the HUD's own ran at
        this time, and no other turn of the HUD has this prompt, it is ours.
        """
        if self._uncertain:
            return None
        found = conn.execute(
            """SELECT DISTINCT session_id FROM messages
               WHERE rowid > ? AND role = 'user' AND content = ? AND timestamp >= ?
               LIMIT 2""",
            (self._last_id, self._prompt, self._started_at),
        ).fetchall()
        # After the search: whoever created a session was known before it did.
        # An ended process may be gone from the list next time, so remember it.
        self._uncertain = len(found) > 1 or self._others_running()
        if self._uncertain or not found:
            return None
        session = conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (found[0]["session_id"],)
        ).fetchone()
        if session is None or session["started_at"] < self._started_at:
            return None
        # A session that a gateway runs can have the source "local"; the --source
        # of the command is then in created_source.
        sources = [session[k] for k in ("source", "created_source") if k in session.keys()]
        if "tool" not in sources:
            return None
        with self._lock:
            if any(t._session_id == session["id"] for t in self._turns):
                return None
            # Set here, so that no other turn can take it from now on.
            self._session_id = session["id"]
        return session["id"]

    def _others_running(self) -> bool:
        """Whether something else may be creating a session with the same prompt."""
        def letters(text: str) -> str:  # Hermes may clean up a prompt
            return "".join(filter(str.isalnum, text))

        with self._lock:
            own_pids = set(self._own_pids)
            for turn in self._turns:
                if (
                    turn is not self
                    and turn._session_id is None
                    and letters(turn._prompt) == letters(self._prompt)
                ):
                    return True
        ledger = self._db.with_name("spawn-ledger.json")
        entries = [
            e for e in json.loads(ledger.read_text(encoding="utf-8-sig"))
            if e.get("purpose") == "cli"
        ]
        ours = next(e for e in entries if e["pid"] == self._pid)
        return any(
            e["pid"] not in own_pids
            and (
                e.get("create_time") is None
                or e["create_time"] > ours["create_time"] - _OVERLAP_S
            )
            for e in entries
        )
