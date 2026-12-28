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

from backend.chat.streamer import ChatStreamer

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
        last_row = None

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

    hermes_session_id = "hermes-kept"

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
            yield f"session_id: {self.hermes_session_id}\n".encode()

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
        sent = self.sent = []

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


class ToolChat(DroppedStream):
    """A chat whose turns write tool calls to state.db."""

    def __init__(self, monkeypatch, tmp_path):
        super().__init__(monkeypatch)
        self.clock = 0
        self.db = tmp_path / "state.db"
        _seed_state_db(self.db, [])
        monkeypatch.setattr(
            "backend.chat.engine.default_hermes_dir", lambda *args: str(tmp_path)
        )

    def write(self, *calls, session_id="hermes-kept"):
        """Append one row per tool call, as Hermes does during a turn."""
        conn = sqlite3.connect(str(self.db))
        for call in calls:
            self.clock += 1
            conn.execute(
                "INSERT INTO messages VALUES (?, ?, NULL, ?)",
                (
                    session_id,
                    json.dumps([{"id": call, "function": {"name": "f"}}]),
                    self.clock,
                ),
            )
        conn.commit()
        conn.close()

    async def turn(self, *calls):
        """Run a whole turn; return the tool calls its answer carries."""
        await self.open()
        self.write(*calls)
        return await self.finish()

    async def finish(self):
        self.processes[-1].finish()
        await asyncio.wait([self.streams[-1]], timeout=2)
        body = b"".join(m.get("body", b"") for m in self.sent).decode()
        events = [json.loads(line[6:]) for line in body.split("\n") if '{"' in line]
        return [e["toolCallId"] for e in events if e["type"] == "tool-input-start"]


def test_resumed_turn_sends_only_new_tool_calls(monkeypatch, tmp_path):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        assert await chat.turn("a", "b") == ["a", "b"]
        chat.write("unrelated", session_id="other")
        # Some providers use the same call id again in every turn.
        assert await chat.turn("a", "c") == ["a", "c"]
        assert await chat.turn() == []
        assert await chat.turn("d") == ["d"]

    chat.run(scenario)


@pytest.mark.parametrize("how", ["finished unseen", "stopped", "replaced"])
def test_tool_calls_of_an_unseen_turn_come_with_the_next_answer(
    monkeypatch, tmp_path, how
):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        assert await chat.turn("a") == ["a"]
        drop = await chat.open()
        chat.write("missed")
        await drop()
        if how == "finished unseen":
            chat.processes[-1].finish()
            await chat.until(lambda: not chat.api._abandon_checks)
        elif how == "stopped":
            chat.api.cancel_stream(chat.session.id)
        assert await chat.turn("b") == ["missed", "b"]
        assert await chat.turn("c") == ["c"]

    chat.run(scenario)


def test_stream_stopped_while_sending_tool_calls_is_not_delivered(
    monkeypatch, tmp_path
):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        with monkeypatch.context() as patch:
            patch.setattr(ChatStreamer, "emit_done", ChatStreamer.stop)
            first = await chat.turn("a")  # sent or not, the stop decides
        assert first + await chat.turn("b") == ["a", "b"]

    chat.run(scenario)


def test_card_of_a_stopped_turn_does_not_come_again(monkeypatch, tmp_path):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        for calls in (["b"], ["a"]):  # "a": the same id again is a new call
            await chat.open()
            streamer = chat.engine._streamers[chat.session.id]
            chat.write("a", "unseen")
            streamer.emit_tool_start("a", "f", {})  # live, while the tool runs
            await chat.until(lambda: b"tool-input-available" in chat.sent[-1]["body"])
            chat.api.cancel_stream(chat.session.id)
            assert await chat.finish() == ["a"]
            assert await chat.turn(*calls) == ["unseen", *calls]
        assert await chat.turn("a") == ["a"]

    chat.run(scenario)


def test_stopped_card_does_not_hide_another_tool_with_the_same_id(monkeypatch, tmp_path):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        await chat.open()
        streamer = chat.engine._streamers[chat.session.id]
        streamer.emit_tool_start("a", "other", {})
        await chat.until(lambda: b"tool-input-available" in chat.sent[-1]["body"])
        chat.api.cancel_stream(chat.session.id)
        assert await chat.finish() == ["a"]

        # Stop preceded the CLI's session id. Only the new call is in this history.
        assert chat.session.hermes_session_id is None
        await chat.open()
        with sqlite3.connect(chat.db) as db:
            call = {"id": "a", "function": {"name": "f"}}
            db.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?)",
                ("hermes-kept", json.dumps([call]), "new thought", 1),
            )
        assert await chat.finish() == ["a"]
        assert b"new thought" in b"".join(m.get("body", b"") for m in chat.sent)
        assert await chat.turn() == []

    chat.run(scenario)


@pytest.mark.parametrize(
    "saved, shown, thoughts, commands",
    [
        (
            [["0:unseen"], ["0:shown"], ["0:new"]],
            "0:shown",
            ["t0", "t2"],
            ["unseen", "new"],
        ),
        ([["1:x"], ["2:y"]], "1:x changed by a plugin", ["t1"], ["y"]),
        ([["0:x"], ["0:y"]], "0:x changed by a plugin", ["t0", "t1"], ["x", "y"]),
        ([["1:x", "2:y"]], "1:x", ["t0"], ["y"]),
    ],
    ids=["reused id", "changed arguments", "in doubt", "one of two at once"],
)
def test_only_the_shown_call_is_left_out(
    monkeypatch, tmp_path, saved, shown, thoughts, commands
):
    import backend.chat.engine as engine_module

    def function(call):
        call_id, command = call.split(":")
        arguments = json.dumps({"command": command})
        return {"id": call_id, "function": {"name": "f", "arguments": arguments}}

    _seed_state_db(
        tmp_path / "state.db",
        [
            ("s", json.dumps([function(call) for call in calls]), f"t{i}", i)
            for i, calls in enumerate(saved)
        ],
    )
    monkeypatch.setattr(engine_module, "default_hermes_dir", lambda *_: str(tmp_path))
    streamer = ChatStreamer()
    call_id, command = shown.split(":")
    engine_module._emit_tool_events(
        streamer, "s", earlier_tools=((call_id, "f", {"command": command}),)
    )
    streamer.emit_done()
    events = list(streamer.iter_events())
    assert [e.data["delta"] for e in events if e.type == "reasoning-delta"] == thoughts
    assert [
        e.data["input"]["command"] for e in events if e.type == "tool-input-available"
    ] == commands


def test_recreated_state_db_does_not_hide_tool_calls(monkeypatch, tmp_path):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        assert await chat.turn("a", "b") == ["a", "b"]
        await chat.open()
        chat.db.unlink()
        _seed_state_db(chat.db, [])
        # Ids start over and pass the delivered one within the same turn.
        chat.write("other", session_id="other")
        chat.write("c", "d", "e")
        assert await chat.finish() == ["c", "d", "e"]
        assert await chat.turn("f") == ["f"]

    chat.run(scenario)


def test_session_that_another_client_moved_is_sent_whole(monkeypatch, tmp_path):
    chat = ToolChat(monkeypatch, tmp_path)

    async def scenario():
        await chat.open()
        # Another client compresses the chat into a new session meanwhile, so
        # that session has rows older than the last one of this turn.
        chat.write("a")
        chat.write("a", "theirs", session_id="hermes-new")
        chat.write("b")
        assert await chat.finish() == ["a", "b"]

        monkeypatch.setattr(PipeProcess, "hermes_session_id", "hermes-new")
        await chat.open()
        chat.write("c", session_id="hermes-new")
        assert await chat.finish() == ["a", "theirs", "c"]
        assert await chat.turn() == []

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
