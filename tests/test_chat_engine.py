import asyncio
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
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


def install_hermes(tmp_path):
    """A git checkout and the launcher its installer writes to ~/.local/bin."""
    root = tmp_path / "hermes-agent"
    (root / "hermes_cli").mkdir(parents=True)
    (root / "hermes_cli" / "main.py").write_text("# one\n")
    launcher = tmp_path / "hermes"
    launcher.write_text(f'#!/bin/sh\nexec "{root}/venv/bin/python" "{root}/hermes" "$@"\n')
    return launcher, root


def fresh_engine(monkeypatch, version="0.21.3", install=("/usr/bin/hermes", "")):
    import backend.chat.engine as engine_module

    launcher, root = install
    engine_module.ChatEngine._instance = None
    monkeypatch.setattr(engine_module.shutil, "which", lambda name: str(launcher))
    monkeypatch.setattr(
        engine_module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=f"Hermes Agent v{version} (2026.9.14)\n"
            f"Install directory: {root}\nInstall method: git\n".encode(),
        ),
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
    monkeypatch.setattr("backend.chat.engine._emit_tool_events", lambda *args, **kwargs: None)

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
    monkeypatch.setattr("backend.chat.engine._emit_tool_events", lambda *args, **kwargs: None)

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


def test_restored_session_keeps_its_id_and_never_replaces_a_live_one(monkeypatch):
    engine = fresh_engine(monkeypatch)

    restored = engine.create_session(session_id="1a2b3c4d")
    assert (restored.id, restored.title) == ("1a2b3c4d", "Chat 1a2b3c4d")

    # A second tab restoring the same chat must not reset its Hermes session.
    restored.hermes_session_id = "hermes-kept"
    assert engine.create_session(session_id="1a2b3c4d") is restored
    assert engine.list_sessions() == [restored]


@pytest.mark.parametrize("bad_id", ["", "../x", "a b", "x" * 65])
def test_restored_session_id_must_be_plain(bad_id):
    from pydantic import ValidationError

    from backend.api.chat import CreateSessionRequest

    with pytest.raises(ValidationError):
        CreateSessionRequest(id=bad_id)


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
        "(session_id TEXT, tool_calls TEXT, reasoning TEXT, timestamp INTEGER)"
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


def run_live_turn(monkeypatch, tmp_path, steps, stderr=(), returncode=0):
    """Stream one turn from a CLI that supports stream-json.

    A step is an event, raw output bytes, or a function run at that moment.
    """
    install = install_hermes(tmp_path)
    engine = fresh_engine(monkeypatch, version="0.21.4", install=install)
    monkeypatch.setattr(
        "backend.chat.engine.default_hermes_dir", lambda *args: str(tmp_path)
    )
    session = engine.create_session()
    commands = []

    class LiveStdout:
        def __init__(self):
            self.steps = iter(steps)

        def read1(self, _size):
            for step in self.steps:
                if callable(step):
                    step()
                elif isinstance(step, bytes):
                    return step
                else:
                    return json.dumps(step).encode() + b"\n"
            return b""

    def popen(cmd, **_kwargs):
        commands.append(cmd)
        process = FakeProcess(stderr_lines=stderr, returncode=returncode)
        process.stdout = LiveStdout()
        return process

    monkeypatch.setattr("backend.chat.engine.subprocess.Popen", popen)
    events = collect_events(engine.send_message(session.id, "hi"))
    return engine, session, events, commands


def outline(events):
    """The turn as a page shows it, with streamed text joined per block."""
    shown = []
    for event in events:
        data = event.data
        if event.type == "text-start":
            shown.append("")
        elif event.type == "text-delta":
            shown[-1] += data["delta"]
        elif event.type == "reasoning-delta":
            shown.append(("reasoning", data["delta"]))
        elif event.type == "tool-input-available":
            shown.append(("start", data["toolCallId"]))
        elif event.type == "tool-output-available":
            shown.append(("end", data["toolCallId"]))
        elif event.type in ("finish", "error"):
            shown.append(event.type)
    return shown


INIT = {"type": "system", "subtype": "init", "session_id": "s1"}
SESSION_LINE = [b"\n", b"session_id: s1\n"]


def test_live_turn_shows_each_step_once_and_in_order(monkeypatch, tmp_path):
    now = time.time()
    _seed_state_db(tmp_path / "state.db", [])

    def save(calls, reasoning, timestamp):
        calls = [
            {"id": i, "function": {"name": name, "arguments": "{}"}}
            for i, name in calls
        ]
        with sqlite3.connect(tmp_path / "state.db") as conn:
            conn.execute(
                "INSERT INTO messages VALUES ('s1', ?, ?, ?)",
                (json.dumps(calls) if calls else None, reasoning, timestamp),
            )
        conn.close()

    batch = [("a", "read"), ("b", "read"), ("c", "blocked")]
    engine, session, events, commands = run_live_turn(
        monkeypatch,
        tmp_path,
        [
            b"a startup notice\n",
            INIT,
            {"type": "text", "text": "Let me "},
            {"type": "text", "text": "look."},
            lambda: save(batch, "plan", now + 10),
            {"type": "tool_use", "name": "read"},
            {"type": "tool_use", "name": "read"},
            {"type": "tool_result", "name": "read", "output": "x"},
            {"type": "tool_result", "name": "read", "output": "x"},
            {"type": "brand_new_event"},
            b'["not an object"]\n{"type": "text", "te',
            b'xt": "\\n\\nAll "}\n',
            {"type": "text", "text": "good \u26a0"},
            lambda: save(batch, "plan", now + 10),  # copied by compression
            lambda: save([], "last thought", now + 20),
            {"type": "result", "text": "All good \u26a0", "exit_code": 0},
        ],
        SESSION_LINE,
    )

    assert commands[0][-2:] == ["--format", "stream-json"]
    assert outline(events) == [
        "Let me look.",
        ("reasoning", "plan"),
        ("start", "a"),
        ("start", "b"),
        ("start", "c"),
        ("end", "a"),
        ("end", "b"),
        ("end", "c"),  # blocked calls have no result event
        "All good \u26a0",
        ("reasoning", "last thought"),
        "finish",
    ]
    assert session.hermes_session_id == "s1"
    assert engine.get_composer_state(session.id).first_token_ms is not None


# Hermes 1.0.2 runs tools in its gateway, not below the `hermes chat` process.
# On SIGTERM only text mode has the gateway end the run first; with stream-json
# the process just dies and the tool goes on.
GATEWAY = """
import os, signal, subprocess, time
tools = {{}}
while True:
    for name in os.listdir("{home}"):
        kind, _, run = name.partition("-")
        if kind == "start" and run not in tools:
            tools[run] = subprocess.Popen(["sleep", "60"])
            with open("{home}/tmp", "w") as file:
                file.write(str(tools[run].pid))
            os.rename("{home}/tmp", "{home}/tool-" + run)
        elif kind == "interrupt":
            tools[run].kill()
            tools[run].wait()
    time.sleep(0.01)
"""
GATEWAY_CLI = """#!{python}
import json, os, signal, sys, time
if "--version" in sys.argv:
    print("Hermes Agent v1.0.2 (2026.9.24)")
    sys.exit()
run = sys.argv[sys.argv.index("-q") + 1]
if "stream-json" in sys.argv:
    print(json.dumps({{"type": "system", "subtype": "init", "model": "", "session_id": ""}}), flush=True)
    print("Session: local-" + run, file=sys.stderr, flush=True)
else:
    def interrupt(*_):
        open("{home}/interrupt-" + run, "w").close()
        time.sleep(0.2)
        os._exit(130)
    signal.signal(signal.SIGTERM, interrupt)
open("{home}/start-" + run, "w").close()
time.sleep(60)
"""


def _is_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize(
    "ending", ["stop", "delete", "new message", "browser gone", "server shutdown"]
)
def test_ending_a_run_ends_its_tool_in_the_gateway(monkeypatch, tmp_path, ending):
    import backend.api.chat as chat_api
    import backend.chat.engine as engine_module

    hermes = tmp_path / "hermes"
    hermes.write_text(GATEWAY_CLI.format(python=sys.executable, home=tmp_path))
    hermes.chmod(0o755)
    monkeypatch.setattr(engine_module.ChatEngine, "_instance", None)
    monkeypatch.setattr(engine_module.shutil, "which", lambda name: str(hermes))
    monkeypatch.setattr(
        engine_module, "default_hermes_dir", lambda *args: str(tmp_path)
    )
    engine = engine_module.ChatEngine()
    monkeypatch.setattr(chat_api, "chat_engine", engine)
    monkeypatch.setattr(chat_api, "_ABANDON_GRACE_S", 0)

    def tool_of(run):
        deadline = time.time() + 5
        while not (tmp_path / f"tool-{run}").exists():
            assert time.time() < deadline, f"the tool of {run} did not start"
            time.sleep(0.01)
        return int((tmp_path / f"tool-{run}").read_text())

    gateway = subprocess.Popen(
        [sys.executable, "-c", GATEWAY.format(home=tmp_path)], start_new_session=True
    )
    try:
        session = engine.create_session()
        streamer = engine.send_message(session.id, "mine")
        mine = tool_of("mine")
        (tmp_path / "start-other").touch()  # a run the HUD did not start
        other = tool_of("other")

        if ending == "stop":
            chat_api.cancel_stream(session.id)
        elif ending == "delete":
            chat_api.end_session(session.id)
        elif ending == "new message":
            engine.send_message(session.id, "next")
        elif ending == "browser gone":
            asyncio.run(chat_api._cancel_if_abandoned(session.id, streamer))
        else:
            engine.cleanup_all()

        deadline = time.time() + 2
        while _is_running(mine) and time.time() < deadline:
            time.sleep(0.01)
        assert not _is_running(mine), "the tool is still running"
        assert _is_running(other)
        assert gateway.poll() is None
        if ending == "new message":
            assert _is_running(tool_of("next"))
    finally:
        engine.cleanup_all()
        os.killpg(gateway.pid, signal.SIGKILL)
        gateway.wait()


# Hermes 0.21.4 to 0.22.0: the call is in state.db just before its event.
LIVE_CLI = """#!{python}
import json, os, sqlite3, sys, time
if "--version" in sys.argv:
    print("Hermes Agent v0.22.0 (2026.10.14)")
    print("Install directory: {home}")
    sys.exit()
session = "20261014_120000_abcdef"
call = {{"command": "sleep 8; date ."}}

def out(kind, **data):
    print(json.dumps({{"type": kind, **data, "timestamp": int(time.time() * 1000)}}), flush=True)

out("system", subtype="init", model="m", session_id=session)
with sqlite3.connect("{home}/state.db") as db:
    db.execute("INSERT INTO messages VALUES (?, ?, NULL, ?)", (session, json.dumps(
        [{{"id": "call_1", "function": {{"name": "terminal", "arguments": json.dumps(call)}}}}]
    ), time.time()))
out("tool_use", name="terminal", tool_call_id="call_1", input=call)
while not os.path.exists("{home}/tool-may-end"):
    time.sleep(0.01)
out("tool_result", name="terminal", tool_call_id="call_1", output="...", duration_ms=8270, is_error=True)
out("text", text="All ")
out("text", text="done")
out("result", session_id=session, exit_code=0, text="All done", tokens={{"input": 1, "output": 2}}, duration_ms=9000)
print("\\nsession_id: " + session, file=sys.stderr)
"""


def test_tool_card_appears_while_the_tool_runs(monkeypatch, tmp_path):
    import backend.chat.engine as engine_module

    hermes = tmp_path / "hermes"
    hermes.write_text(LIVE_CLI.format(python=sys.executable, home=tmp_path))
    hermes.chmod(0o755)
    (tmp_path / "hermes_cli").mkdir()
    (tmp_path / "hermes_cli" / "main.py").touch()
    _seed_state_db(tmp_path / "state.db", [])
    monkeypatch.setattr(engine_module.ChatEngine, "_instance", None)
    monkeypatch.setattr(engine_module.shutil, "which", lambda name: str(hermes))
    monkeypatch.setattr(
        engine_module, "default_hermes_dir", lambda *args: str(tmp_path)
    )
    engine = engine_module.ChatEngine()
    session = engine.create_session()
    streamer = engine.send_message(session.id, "hi")

    try:
        # The tool is still running: it only ends once its card was seen.
        started = [streamer._queue.get(timeout=5).data for _ in range(2)][-1]
        assert started["toolCallId"] == "call_1"
        assert started["input"] == {"command": "sleep 8; date ."}
    finally:
        (tmp_path / "tool-may-end").touch()
    assert outline(collect_events(streamer, timeout=5)) == [
        ("end", "call_1"), "All done", "finish",
    ]
    assert session.hermes_session_id == "20261014_120000_abcdef"


@pytest.mark.parametrize(
    "streamed, shown",
    [([], ["42"]), (["Step 42.", "\n"], ["Step 42.\n\n\n42"])],
)
def test_answer_that_was_not_streamed_is_still_shown(
    monkeypatch, tmp_path, streamed, shown
):
    texts = [{"type": "text", "text": text} for text in streamed]
    result = {"type": "result", "text": "42", "exit_code": 0}
    _, _, events, _ = run_live_turn(
        monkeypatch, tmp_path, [INIT, *texts, result], SESSION_LINE
    )
    assert outline(events) == [*shown, "finish"]


@pytest.mark.parametrize(
    "last, stderr, message",
    [
        ({"type": "result", "text": "", "error": "no credit"}, [], "Error: no credit"),
        (b'{"type": "te', [b"Killed\n"], "Killed"),
    ],
)
def test_failed_live_turn_reports_the_error(
    monkeypatch, tmp_path, last, stderr, message
):
    _, _, events, commands = run_live_turn(
        monkeypatch, tmp_path, [INIT, last], stderr, returncode=1
    )
    assert events[-1].data["errorText"] == f"CLI error: {message}"
    assert len(commands) == 1  # a turn that may have run tools is never repeated


@pytest.mark.parametrize(
    "version, streams",
    [("0.21.3", False), ("0.21.4+12.gabc1234", True), ("0.22.0", True),
     ("0.22.1", False), ("1.0.2", False), ("git.abc1234", False)],
)
def test_streaming_is_only_requested_from_a_cli_that_can_stop_it(
    monkeypatch, tmp_path, version, streams
):
    install = install_hermes(tmp_path)
    engine = fresh_engine(monkeypatch, version=version, install=install)
    assert engine.is_available()
    assert engine._can_stream_json() is streams


def _replace(path, text):
    """Swap in a new file with the same size and times, as an installer may."""
    before = path.stat()
    new = path.with_name("new")
    new.write_text(text)
    os.utime(new, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(new, path)


@pytest.mark.parametrize("change", ["code", "launcher", "link", "unfinished", "removed"])
def test_first_message_after_an_upgrade_is_not_streamed(monkeypatch, tmp_path, change):
    launcher, root = install_hermes(tmp_path)
    code = root / "hermes_cli"
    link = tmp_path / "bin"
    link.symlink_to(launcher)
    engine = fresh_engine(monkeypatch, version="0.22.0", install=(link, root))
    commands = []

    def popen(cmd, **_kwargs):
        commands.append(cmd)
        return FakeProcess()

    monkeypatch.setattr("backend.chat.engine.subprocess.Popen", popen)
    session = engine.create_session()
    collect_events(engine.send_message(session.id, "before"))

    if change == "code":
        _replace(code / "main.py", "# two\n")
    elif change == "launcher":
        _replace(launcher, launcher.read_text())
    elif change == "link":  # the old version stays on disk, as with Nix
        other, _ = install_hermes(tmp_path / "v2")
        link.unlink()
        link.symlink_to(other)
    elif change == "unfinished":
        (code / "gateway_chat.py").touch()
    else:
        (code / "main.py").unlink()
    collect_events(engine.send_message(session.id, "after"))

    assert "--format" in commands[0]
    assert "--format" not in commands[1]


@pytest.mark.parametrize("unclear", ["shim", "no directory", "newer code"])
def test_plain_output_is_used_when_an_upgrade_could_go_unnoticed(
    monkeypatch, tmp_path, unclear
):
    launcher, root = install_hermes(tmp_path)
    if unclear == "shim":  # it may run another directory tomorrow
        launcher.write_text('#!/bin/sh\nexec version-manager exec hermes "$@"\n')
    elif unclear == "no directory":
        root = ""
    else:
        (root / "hermes_cli" / "gateway_chat.py").touch()
    engine = fresh_engine(monkeypatch, version="0.22.0", install=(launcher, root))
    assert engine.is_available()
    assert engine._can_stream_json() is False


def test_cli_upgraded_to_one_that_cannot_be_stopped_is_not_streamed_again(
    monkeypatch, tmp_path
):
    result = {"type": "result", "session_id": "s1", "exit_code": 0, "text": "Done"}
    engine, session, events, commands = run_live_turn(
        monkeypatch, tmp_path, [{**INIT, "session_id": ""}, result], SESSION_LINE
    )
    assert outline(events) == ["Done", "finish"]
    collect_events(engine.send_message(session.id, "again"))
    assert "--format" in commands[0]
    assert "--format" not in commands[1]


def test_other_errors_with_exit_code_2_keep_streaming(monkeypatch, tmp_path):
    error = "session not found"
    result = {"type": "result", "session_id": "", "text": "", "error": error}
    engine, session, events, commands = run_live_turn(
        monkeypatch, tmp_path, [INIT, result], [f"Error: {error}\n".encode()], returncode=2
    )
    assert events[-1].data["errorText"] == f"CLI error: Error: {error}"  # said once
    collect_events(engine.send_message(session.id, "again"))
    assert "--format" in commands[1]


def test_downgraded_cli_goes_back_to_plain_output(monkeypatch, tmp_path):
    stderr = [b"hermes: error: unrecognized arguments: --format stream-json\n"]
    engine, session, events, commands = run_live_turn(
        monkeypatch, tmp_path, [], stderr, returncode=2
    )
    assert events[-1].type == "error"
    collect_events(engine.send_message(session.id, "again"))
    assert "--format" in commands[0]
    assert "--format" not in commands[1]


@pytest.mark.parametrize("on_term", ["", "trap '' TERM; "], ids=["normal", "stubborn"])
def test_server_stop_ends_a_running_chat(tmp_path, on_term):
    hermes = tmp_path / "hermes"
    hermes.write_text(
        '#!/bin/sh\n[ "$1" = --version ] && exit\n'
        f'{on_term}echo "pid=$$"\nexec sleep 20\n'
    )
    hermes.chmod(0o755)
    log = tmp_path / "server.log"
    with log.open("w") as stderr:
        server = subprocess.Popen(
            [sys.executable, "-m", "backend.main", "--port", "0"],
            cwd=ROOT,
            env={
                **os.environ,
                "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "HERMES_HOME": str(tmp_path),
            },
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
    pid = None
    try:
        while not (url := re.search(r"running on (http://\S+)", log.read_text())):
            assert server.poll() is None, log.read_text()
            time.sleep(0.05)

        def post(path, body):
            request = urllib.request.Request(
                f"{url[1]}/api/chat/sessions{path}",
                json.dumps(body).encode(),
                {"Content-Type": "application/json"},
            )
            return urllib.request.urlopen(request, timeout=20)

        with post("", {}) as response:
            session_id = json.load(response)["id"]
        message = {"role": "user", "parts": [{"type": "text", "text": "hi"}]}
        with post(f"/{session_id}/message", {"messages": [message]}) as stream:
            while pid is None:
                if found := re.search(rb"pid=(\d+)", stream.readline()):
                    pid = int(found[1])
            server.send_signal(signal.SIGTERM)
            rest = stream.read()
        assert b'"finish"' not in rest, "the server let the run finish first"
        assert b"The HUD server was stopped" in rest
        assert rest.endswith(b"data: [DONE]\n\n")
        server.wait(timeout=20)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        server.kill()
        server.wait()
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
