import asyncio
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


class FakeStdout:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read1(self, _size):
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class FakeProcess:
    def __init__(self, stdout_chunks=None, stderr_lines=None, returncode=0):
        self.stdout = FakeStdout(stdout_chunks or [])
        self.stderr = iter(stderr_lines or [])
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return None if not (self.terminated or self.killed) else self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def fresh_engine(monkeypatch):
    import backend.chat.engine as engine_module

    engine_module.ChatEngine._instance = None
    monkeypatch.setattr(engine_module.shutil, "which", lambda name: "/usr/bin/hermes")
    monkeypatch.setattr(
        engine_module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    return engine_module.ChatEngine()


def collect_events(streamer, timeout=2):
    deadline = time.time() + timeout
    events = []
    for event in streamer.iter_events():
        events.append(event)
        if time.time() > deadline:
            raise TimeoutError("stream did not finish")
    return events


def test_chat_availability_reports_only_engine_capability():
    api = (ROOT / "backend/api/chat.py").read_text()
    availability_block = api.split("def check_availability", 1)[1].split(
        "def check_diagnostics", 1
    )[0]

    assert '"available": cli_available' in availability_block
    assert "TmuxChatFallback" not in availability_block
    assert "from run_agent import AIAgent" not in availability_block


def test_chat_diagnostics_keeps_tmux_and_direct_import_detail():
    api = (ROOT / "backend/api/chat.py").read_text()
    diagnostics_block = api.split("def check_diagnostics", 1)[1]

    assert '@router.get("/diagnostics")' in api
    assert "from run_agent import AIAgent" in diagnostics_block
    assert "TmuxChatFallback.is_available()" in diagnostics_block
    assert "TmuxChatFallback.find_hermes_pane()" in diagnostics_block
    assert '"tmux_pane_id": tmux_pane' in diagnostics_block


def test_send_message_resumes_captured_hermes_session(monkeypatch):
    engine = fresh_engine(monkeypatch)
    session = engine.create_session()
    commands = []
    processes = [
        FakeProcess(
            stdout_chunks=[b"first\n"],
            stderr_lines=[b"session_id: hermes-123\n"],
        ),
        FakeProcess(
            stdout_chunks=[b"second\n"],
            stderr_lines=[b"session_id: hermes-123\n"],
        ),
    ]

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return processes.pop(0)

    monkeypatch.setattr("backend.chat.engine.subprocess.Popen", fake_popen)
    monkeypatch.setattr("backend.chat.engine._emit_tool_events", lambda *args: None)

    collect_events(engine.send_message(session.id, "hello"))
    collect_events(engine.send_message(session.id, "again"))

    assert session.hermes_session_id == "hermes-123"
    assert "--resume" not in commands[0]
    assert commands[1][commands[1].index("--resume") + 1] == "hermes-123"


def test_completed_stream_is_removed_from_composer_state(monkeypatch):
    engine = fresh_engine(monkeypatch)
    session = engine.create_session(model="nous")

    monkeypatch.setattr(
        "backend.chat.engine.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(
            stdout_chunks=[b"done\n"],
            stderr_lines=[b"session_id: hermes-clean\n"],
        ),
    )
    monkeypatch.setattr("backend.chat.engine._emit_tool_events", lambda *args: None)

    collect_events(engine.send_message(session.id, "hello"))

    assert session.id not in engine._streamers
    assert engine.get_composer_state(session.id).is_streaming is False
    assert engine.get_composer_state(session.id).status == "complete"
    assert engine.get_composer_state(session.id).first_token_ms is not None
    assert engine.get_composer_state(session.id).total_ms is not None
    assert engine.get_composer_state(session.id).process_start_ms is not None
    assert engine.get_composer_state(session.id).recent_runs == 1
    assert engine.get_composer_state(session.id).recent_first_token_avg_ms is not None
    assert engine.get_composer_state(session.id).recent_total_avg_ms is not None


def test_composer_state_uses_configured_model_when_session_model_is_empty(
    monkeypatch, tmp_path
):
    engine = fresh_engine(monkeypatch)
    session = engine.create_session()
    config = tmp_path / "config.yaml"
    config.write_text(
        "model:\n  provider: openai-codex\n  default: gpt-5.5\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "backend.chat.engine.default_hermes_dir", lambda *args: str(tmp_path)
    )

    assert engine.get_composer_state(session.id).model == "gpt-5.5"


def test_nonzero_process_without_stderr_emits_error(monkeypatch):
    engine = fresh_engine(monkeypatch)
    session = engine.create_session()

    monkeypatch.setattr(
        "backend.chat.engine.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(returncode=2),
    )

    events = collect_events(engine.send_message(session.id, "fail"))

    errors = [event for event in events if event.type == "error"]
    assert errors
    assert "exited with code 2" in errors[0].data["errorText"]
    assert engine.get_composer_state(session.id).status == "error"


def _seed_state_db(path, rows):
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE messages "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, tool_calls TEXT, "
        "reasoning TEXT, timestamp REAL)"
    )
    conn.executemany(
        "INSERT INTO messages (session_id, tool_calls, reasoning, timestamp) "
        "VALUES (?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_emit_tool_events_emits_every_distinct_reasoning_block(monkeypatch, tmp_path):
    import backend.chat.engine as engine_module
    from backend.chat.streamer import ChatStreamer

    _seed_state_db(
        tmp_path / "state.db",
        [
            ("s1", None, "step one thinking", 1),
            (
                "s1",
                '[{"id": "c1", "function": {"name": "search", "arguments": "{}"}}]',
                None,
                2,
            ),
            ("s1", None, "step two thinking", 3),
            ("s1", None, "step two thinking", 4),  # exact duplicate — deduped
            ("other", None, "unrelated session", 5),  # different session — ignored
        ],
    )
    monkeypatch.setattr(
        engine_module, "default_hermes_dir", lambda *args: str(tmp_path)
    )

    streamer = ChatStreamer()
    engine_module._emit_tool_events(streamer, "s1")
    streamer.emit_done()
    events = collect_events(streamer)

    reasoning_deltas = [e for e in events if e.type == "reasoning-delta"]
    # all distinct reasoning is emitted (was previously truncated to the first block)
    assert [e.data["delta"] for e in reasoning_deltas] == [
        "step one thinking",
        "step two thinking",
    ]
    # each block gets a unique id so they don't collapse into one on the frontend
    assert len({e.data["id"] for e in reasoning_deltas}) == 2
    # reasoning stays interleaved with the tool call in timestamp order
    sequence = [
        e.type for e in events if e.type in ("reasoning-delta", "tool-input-start")
    ]
    assert sequence == ["reasoning-delta", "tool-input-start", "reasoning-delta"]


def _run_turns(monkeypatch, tmp_path, turns):
    """Run one chat; each turn is (session id, writer called when hermes starts).

    Returns the reasoning and tool call ids emitted per turn.
    """
    engine = fresh_engine(monkeypatch)
    session = engine.create_session()
    monkeypatch.setattr(
        "backend.chat.engine.default_hermes_dir", lambda *args: str(tmp_path)
    )
    pending = iter(turns)

    def fake_popen(cmd, **kwargs):
        hermes_session_id, write = next(pending)
        write()
        return FakeProcess(
            stdout_chunks=[b"answer\n"],
            stderr_lines=[f"session_id: {hermes_session_id}\n".encode()],
        )

    monkeypatch.setattr("backend.chat.engine.subprocess.Popen", fake_popen)
    return [
        [
            event.data.get("delta") or event.data["toolCallId"]
            for event in collect_events(engine.send_message(session.id, "go"))
            if event.type in ("reasoning-delta", "tool-input-start")
        ]
        for _ in turns
    ]


def _tool_call(call_id):
    return f'[{{"id": "{call_id}", "function": {{"name": "f", "arguments": "{{}}"}}}}]'


def _append(path, *rows):
    def write():
        conn = sqlite3.connect(str(path))
        conn.executemany(
            "INSERT INTO messages (session_id, tool_calls, reasoning, timestamp) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.close()

    return write


def test_resumed_turn_emits_only_its_own_tools_and_reasoning(monkeypatch, tmp_path):
    db = tmp_path / "state.db"
    _seed_state_db(db, [("other", _tool_call("unrelated"), None, 1.0)])

    turns = _run_turns(
        monkeypatch,
        tmp_path,
        [
            ("s1", _append(db, ("s1", _tool_call("c1"), "same thought", 10.0))),
            (
                "s1",
                _append(
                    db,
                    ("s1", _tool_call("c3"), None, 21.0),
                    ("s1", _tool_call("c2"), "same thought", 20.0),
                    ("other", _tool_call("concurrent"), None, 20.5),
                ),
            ),
            ("s1", lambda: None),
        ],
    )

    assert turns == [["same thought", "c1"], ["same thought", "c2", "c3"], []]


def test_rows_copied_by_compression_are_not_emitted_again(monkeypatch, tmp_path):
    db = tmp_path / "state.db"
    _seed_state_db(db, [])

    turns = _run_turns(
        monkeypatch,
        tmp_path,
        [
            ("s1", _append(db, ("s1", _tool_call("c1"), "one", 10.0))),
            # compressed in place: the old row reappears under a new id
            (
                "s1",
                _append(
                    db,
                    ("s1", _tool_call("c1"), "one", 10.0),
                    ("s1", _tool_call("c2"), "two", 20.0),
                ),
            ),
            # compressed into a new session, which starts with the old rows
            (
                "s2",
                _append(
                    db,
                    ("s2", _tool_call("c1"), "one", 10.0),
                    ("s2", _tool_call("c2"), "two", 20.0),
                    ("s2", _tool_call("c3"), "three", 30.0),
                ),
            ),
        ],
    )

    assert turns == [["one", "c1"], ["two", "c2"], ["three", "c3"]]


def test_resumed_turn_keeps_its_tools_when_old_rows_are_unreadable(
    monkeypatch, tmp_path
):
    import backend.chat.engine as engine_module

    db = tmp_path / "state.db"
    monkeypatch.setattr(
        engine_module, "default_hermes_dir", lambda *args: str(tmp_path)
    )
    assert engine_module._last_message_id() == 0
    assert not db.exists()

    turns = _run_turns(
        monkeypatch,
        tmp_path,
        [
            ("s1", lambda: None),
            ("s1", lambda: _seed_state_db(db, [("s1", _tool_call("c2"), "two", 20.0)])),
        ],
    )

    assert turns == [[], ["two", "c2"]]


def test_cancel_stream_escalates_to_kill(monkeypatch):
    engine = fresh_engine(monkeypatch)
    session = engine.create_session()

    class HangingProcess(FakeProcess):
        def poll(self):
            return None

        def wait(self, timeout=None):
            if timeout is not None and not self.killed:
                raise subprocess.TimeoutExpired("hermes", timeout)
            return self.returncode

    process = HangingProcess()
    engine._processes[session.id] = process

    class StopRecorder:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    streamer = StopRecorder()
    engine._streamers[session.id] = streamer

    engine.cancel_stream(session.id)

    assert process.terminated is True
    assert process.killed is True
    assert streamer.stopped is True
    assert session.id not in engine._processes
    assert session.id not in engine._streamers
    assert engine.get_composer_state(session.id).status == "cancelled"


def test_old_worker_cannot_remove_newer_process(monkeypatch):
    engine = fresh_engine(monkeypatch)
    session = engine.create_session()

    class BlockingStdout:
        def __init__(self):
            self.release = threading.Event()

        def read1(self, _size):
            self.release.wait(timeout=2)
            return b""

    class BlockingProcess(FakeProcess):
        def __init__(self):
            super().__init__()
            self.stdout = BlockingStdout()

    old_process = BlockingProcess()
    new_process = BlockingProcess()
    processes = iter([old_process, new_process])
    monkeypatch.setattr(
        "backend.chat.engine.subprocess.Popen",
        lambda *args, **kwargs: next(processes),
    )

    engine.send_message(session.id, "first")
    deadline = time.time() + 2
    while engine._processes.get(session.id) is not old_process:
        assert time.time() < deadline
        time.sleep(0.01)

    engine.send_message(session.id, "second")
    deadline = time.time() + 2
    while engine._processes.get(session.id) is not new_process:
        assert time.time() < deadline
        time.sleep(0.01)

    old_process.stdout.release.set()
    time.sleep(0.05)
    assert engine._processes.get(session.id) is new_process

    engine.cancel_stream(session.id)
    new_process.stdout.release.set()


def test_completed_sse_response_does_not_cancel_successful_run(monkeypatch):
    import backend.api.chat as chat_api

    class FinishedStreamer:
        def iter_events(self):
            return iter(())

        def to_sse(self, event):
            raise AssertionError(f"unexpected event: {event}")

    class FakeEngine:
        def __init__(self):
            self.streamer = FinishedStreamer()
            self.cancelled = []

        def get_session(self, _session_id):
            return SimpleNamespace(is_active=True)

        def send_message(self, _session_id, _content):
            return self.streamer

        def cancel_stream(self, session_id, expected_streamer=None):
            self.cancelled.append((session_id, expected_streamer))

    fake_engine = FakeEngine()
    monkeypatch.setattr(chat_api, "chat_engine", fake_engine)
    response = chat_api.send_and_stream(
        "session",
        chat_api.AISDKSendRequest(
            messages=[{"role": "user", "parts": [{"type": "text", "text": "hi"}]}]
        ),
    )

    async def consume_response():
        return [chunk async for chunk in response.body_iterator]

    chunks = asyncio.run(consume_response())

    assert chunks[-1] == "data: [DONE]\n\n"
    assert fake_engine.cancelled == []


class PipeProcess(FakeProcess):
    """Silent like a thinking Hermes until it finishes or is terminated."""

    def __init__(self):
        super().__init__()
        self._exited = threading.Event()
        self.stdout = SimpleNamespace(read1=self._read)
        self.stderr = self._stderr()
        self._output = []

    def _read(self, _size):
        self._exited.wait(timeout=5)
        return self._output.pop(0) if self._output else b""

    def _stderr(self):
        self._exited.wait(timeout=5)
        if not self.terminated:
            yield b"session_id: hermes-kept\n"

    def finish(self):
        self._output = [b"late ", b"answer\n"]
        self._exited.set()

    def terminate(self):
        super().terminate()
        self._exited.set()


class Page:
    """An open HUD page's /ws connection."""

    async def accept(self):
        pass


class DroppedStream:
    """One chat over the real SSE route and engine, with a fake CLI and clock."""

    def __init__(self, monkeypatch):
        import backend.api.chat as chat_api
        import backend.websocket_manager as ws_module

        self.api = chat_api
        self.now = 1000.0
        self.processes = []
        self.commands = []
        clock = SimpleNamespace(monotonic=lambda: self.now)
        self.engine = fresh_engine(monkeypatch)
        self.ws = ws_module.WebSocketManager()
        self.page = Page()
        self.streams = []

        def popen(cmd, **_kwargs):
            self.commands.append(cmd)
            self.processes.append(PipeProcess())
            return self.processes[-1]

        monkeypatch.setattr("backend.chat.engine.subprocess.Popen", popen)
        monkeypatch.setattr("backend.chat.streamer._HEARTBEAT_INTERVAL_S", 0.01)
        monkeypatch.setattr(ws_module, "time", clock)
        monkeypatch.setattr(chat_api, "time", clock)
        monkeypatch.setattr(chat_api, "chat_engine", self.engine)
        monkeypatch.setattr(chat_api, "ws_manager", self.ws)
        monkeypatch.setattr(chat_api, "_ABANDON_POLL_S", 0.005)
        monkeypatch.setattr(chat_api, "_abandon_checks", set())
        self.session = self.engine.create_session()

    async def open(self, spec_version="2.3"):
        """Send a message; return the function that drops its connection."""
        request = self.api.AISDKSendRequest(
            messages=[{"role": "user", "parts": [{"type": "text", "text": "hi"}]}]
        )
        count = len(self.processes)
        response = await asyncio.to_thread(
            self.api.send_and_stream, self.session.id, request
        )
        gone = asyncio.Event()
        sent = []

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if gone.is_set() and spec_version == "2.4":
                raise OSError("client disconnected")
            sent.append(message)

        scope = {"type": "http", "asgi": {"spec_version": spec_version}}
        stream = asyncio.create_task(response(scope, receive, send))
        self.streams.append(stream)
        await self.until(lambda: sent and len(self.processes) > count)
        process = self.processes[-1]
        await self.until(
            lambda: self.engine._processes.get(self.session.id) is process
        )

        async def drop():
            gone.set()
            await asyncio.wait([stream], timeout=2)
            assert stream.done()
            stream.exception()  # ASGI 2.4 servers get ClientDisconnect

        return drop

    def run(self, scenario):
        async def scenario_then_finish():
            await scenario()
            for process in self.processes:
                process.finish()
            await asyncio.wait(self.streams, timeout=2)
            await self.until(lambda: not self.api._abandon_checks)

        asyncio.run(scenario_then_finish())

    async def advance(self, seconds):
        self.now += seconds
        await asyncio.sleep(0.05)  # several polls

    @staticmethod
    async def until(condition):
        deadline = time.monotonic() + 2
        while not condition():
            assert time.monotonic() < deadline, "condition not reached"
            await asyncio.sleep(0.005)


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_silent_run_is_terminated_after_its_browser_is_gone(monkeypatch, spec_version):
    chat = DroppedStream(monkeypatch)

    async def scenario():
        await chat.ws.connect(chat.page)
        drop = await chat.open(spec_version)
        await chat.ws.disconnect(chat.page)
        await drop()
        await chat.advance(chat.api._ABANDON_GRACE_S - 1)
        assert not chat.processes[0].terminated
        await chat.advance(1)
        await chat.until(lambda: chat.processes[0].terminated)

    chat.run(scenario)


def test_run_survives_a_reload_and_keeps_its_hermes_session(monkeypatch):
    chat = DroppedStream(monkeypatch)

    async def scenario():
        await chat.ws.connect(chat.page)
        drop = await chat.open()
        await chat.ws.disconnect(chat.page)
        await drop()
        await chat.advance(chat.api._ABANDON_GRACE_S - 1)
        await chat.ws.connect(chat.page)
        await chat.advance(3600)
        assert not chat.processes[0].terminated

        chat.processes[0].finish()
        # The check must end with the run, not at the end of the grace period.
        await chat.until(lambda: not chat.api._abandon_checks)
        assert chat.engine.get_composer_state(chat.session.id).status == "complete"

        await chat.open()
        assert chat.commands[1][chat.commands[1].index("--resume") + 1] == "hermes-kept"

    chat.run(scenario)


def test_grace_period_restarts_when_a_page_connects_and_leaves(monkeypatch):
    chat = DroppedStream(monkeypatch)

    async def scenario():
        drop = await chat.open()
        await drop()
        await chat.advance(chat.api._ABANDON_GRACE_S - 1)
        # Shorter than one poll, so only the disconnect time can reveal it.
        await chat.ws.connect(chat.page)
        await chat.ws.disconnect(chat.page)
        await chat.advance(chat.api._ABANDON_GRACE_S - 1)
        assert not chat.processes[0].terminated
        await chat.advance(1)
        await chat.until(lambda: chat.processes[0].terminated)

    chat.run(scenario)


def test_connected_client_without_a_page_is_never_abandoned(monkeypatch):
    chat = DroppedStream(monkeypatch)

    async def scenario():
        await chat.open()
        await chat.advance(3600)
        assert not chat.processes[0].terminated

    chat.run(scenario)


def test_abandon_cleanup_cannot_kill_a_newer_run(monkeypatch):
    chat = DroppedStream(monkeypatch)
    run_in_threadpool = chat.api.run_in_threadpool
    cleanups = []

    async def newer_run_wins_the_race(func, *args, **kwargs):
        await chat.open()
        cleanups.append(await run_in_threadpool(func, *args, **kwargs))

    monkeypatch.setattr(chat.api, "run_in_threadpool", newer_run_wins_the_race)

    async def scenario():
        drop = await chat.open()
        await drop()
        await chat.advance(chat.api._ABANDON_GRACE_S)
        await chat.until(lambda: cleanups)
        assert cleanups == [False]
        assert chat.processes[0].terminated
        assert not chat.processes[1].terminated

    chat.run(scenario)


def test_stop_ends_a_dropped_run_without_waiting(monkeypatch):
    chat = DroppedStream(monkeypatch)

    async def scenario():
        await chat.ws.connect(chat.page)
        drop = await chat.open()
        await drop()
        chat.api.cancel_stream(chat.session.id)
        assert chat.processes[0].terminated
        await chat.until(lambda: not chat.api._abandon_checks)

    chat.run(scenario)


def test_forced_server_stop_leaves_no_hermes_process(tmp_path):
    hermes = tmp_path / "hermes"
    hermes.write_text('#!/bin/sh\n[ "$1" = --version ] || exec sleep 30\n')
    hermes.chmod(0o755)
    script = """
import asyncio, time
from backend.main import app, chat_engine, lifespan

async def serve():
    server = lifespan(app)
    await server.__aenter__()
    session = chat_engine.create_session()
    chat_engine.send_message(session.id, "hi")
    while session.id not in chat_engine._processes:
        time.sleep(0.01)
    print(chat_engine._processes[session.id].pid, flush=True)
    raise KeyboardInterrupt  # uvicorn's second Ctrl+C: no lifespan shutdown

asyncio.run(serve())
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "HERMES_HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    pid = int(result.stdout)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
