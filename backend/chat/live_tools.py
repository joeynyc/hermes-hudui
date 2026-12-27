"""Show a turn's tool calls while Hermes works.

``hermes chat -Q`` prints nothing until the whole turn is over, but Hermes saves
each tool call to state.db before it runs it. This only reads the database.

Hermes prints the id of a new chat at the end, too. To know it earlier, the
process gets a random mark in its environment. Hermes 0.22.3 and later store the
toolchain variables of the client (``NODE_*`` and others) with the session that
they create for it, so the session with the mark is the one of this process. If
no session has it, the calls are shown after the turn.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path
from typing import Iterator

from .streamer import ChatStreamer

_POLL_S = 0.25
_MARK = "NODE_HUDUI_RUN"
# Where Hermes keeps what a session was created with, by session id.
_CREATED_WITH = "gateway.local_policy.v1:"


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

    def __init__(
        self,
        streamer: ChatStreamer,
        hermes_dir: Path,
        prompt: str,
        session_id: str | None,
    ):
        self.sent_rows: set[tuple] = set()
        self.sent_reasoning: set[str] = set()
        # What to start hermes with; None is the HUD's own environment.
        self.env: dict[str, str] | None = None
        self._streamer = streamer
        self._db = hermes_dir / "state.db"
        self._prompt = prompt
        self._session_id = session_id
        self._mark = uuid.uuid4().hex
        self._running: list[str] = []  # ids of unfinished cards
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_id: int | None = None
        # Compression copies the rows of earlier turns; these tell them apart.
        self._earlier: set[int] = set()
        if session_id is None:
            self.env = {**os.environ, _MARK: self._mark}
        try:
            with closing(self._connect()) as conn:
                self._last_id = (
                    conn.execute("SELECT MAX(rowid) FROM messages").fetchone()[0] or 0
                )
                if session_id is not None:
                    self._earlier = {
                        hash(row_key(row))
                        for row in conn.execute(
                            """SELECT timestamp, tool_calls, reasoning FROM messages
                               WHERE session_id = ? AND role = 'assistant'""",
                            (session_id,),
                        )
                    }
        except (sqlite3.Error, OSError):
            self._last_id = None  # not usable: the calls are shown after the turn

    def start(self) -> None:
        """Follow the turn that hermes was started for."""
        if self._last_id is not None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Show what is left and stop. Nothing is sent after this returns."""
        self._stop.set()
        if self._thread:
            self._thread.join()
            self._thread = None
            self._try_poll()
            self._finish_cards()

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
            elif hash(row_key(row)) not in self._earlier:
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
        """Return the session that Hermes created for our process, if it is certain.

        The tools of our turn inherit the mark. A chat that one of them starts is
        told apart by its first message.
        """
        # No DISTINCT: SQLite would then read an index of all messages.
        rows = conn.execute(
            """SELECT session_id FROM messages
               WHERE rowid > ? AND role = 'user' AND content = ?""",
            (self._last_id, self._prompt),
        )
        found = {row["session_id"] for row in rows}
        ours = [session_id for session_id in found if self._has_mark(conn, session_id)]
        return ours[0] if len(ours) == 1 else None

    def _has_mark(self, conn: sqlite3.Connection, session_id: str) -> bool:
        row = conn.execute(
            "SELECT value FROM state_meta WHERE key = ?", (_CREATED_WITH + session_id,)
        ).fetchone()
        if row is None:
            return False
        client_env = json.loads(row["value"])["policy"].get("client_env_json")
        return client_env is not None and json.loads(client_env).get(_MARK) == self._mark
