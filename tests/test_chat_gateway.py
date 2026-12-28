"""Chat over the open gateway connection, against a fake gateway.

The fake follows the hermes-gateway-v1 protocol of Hermes 1.0.2. Like Hermes it
refuses unknown parameters, used tickets and an Origin header.
"""

import json
import logging
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

ROOT = Path(__file__).resolve().parents[1]
CREATE = {"request_id", "source", "cwd", "row_cwd", "client_env"}
SUBMIT = {"session_id", "submission_id", "text", "finite"}
DONE = {"outcome": "completed", "text": "the answer"}


class FakeGateway:
    """Runs ``script`` for every message; a script publishes events and returns the end."""

    def __init__(self):
        self.calls = []  # (method, params) in order
        self.attached = []  # commands that asked for a ticket
        self.popened = []  # `hermes chat` commands
        self.script = lambda turn: DONE
        self.refuse = {}  # method -> reason
        self.absent = False
        self.versions = ("new", "new")
        self.protocol = "hermes-gateway-v1"
        self.pending = []
        self.sessions = {}
        self.receipts = {}
        self.submissions = {}  # submission_id -> the message it became
        self.sockets = []
        self._tickets = set()
        self.server = serve(
            self._client,
            "127.0.0.1",
            0,
            select_subprotocol=lambda _, offered: (
                self.protocol if self.protocol in offered else None
            ),
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def run_command(self, cmd, **kwargs):
        if cmd[1:] == ["--version"]:
            output = "Hermes Agent v1.0.2\n" if kwargs.get("text") else b"Hermes Agent v1.0.2\n"
            return SimpleNamespace(returncode=0, stdout=output, stderr="")
        assert cmd[1:4] == ["gateway", "attach", "--json"]
        self.attached.append(cmd[4:])
        if self.absent and "--start" not in cmd:
            return SimpleNamespace(returncode=5, stdout=b'{"state":"absent"}')
        if "attach" in self.refuse:
            return SimpleNamespace(returncode=2, stdout=b"usage: hermes")
        ticket = f"secret-ticket-{len(self.attached)}"
        self._tickets.add(ticket)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "url": f"ws://127.0.0.1:{self.server.socket.getsockname()[1]}/api/ws",
                    "protocol": "hermes-gateway-v1",
                    "protocols": ["hermes-gateway-v1", f"hermes-gateway-ticket.{ticket}"],
                    "ticket": ticket,
                    "client_code_sha": self.versions[0],
                    "endpoint": {
                        "profile_id": "home",
                        "instance_id": "i",
                        "code_sha": self.versions[1],
                    },
                }
            ).encode(),
        )

    def _client(self, ws):
        offered = ws.request.headers.get("Sec-WebSocket-Protocol", "")
        ticket = offered.split("hermes-gateway-ticket.")[-1]
        assert "Origin" not in ws.request.headers
        self._tickets.remove(ticket)  # single use
        self.sockets.append(ws)
        for raw in ws:
            frame = json.loads(raw)
            method, params = frame["method"], frame["params"]
            self.calls.append((method, params))
            if method in self.refuse:
                reply = {"error": {"code": -32602, "message": self.refuse[method]}}
            else:
                reply = {"result": self._answer(ws, method, params)}
            if reply["result" if "result" in reply else "error"] is not None:
                ws.send(json.dumps({"jsonrpc": "2.0", "id": frame["id"], **reply}))
                if method == "prompt.submit" and "result" in reply:
                    self.turn.confirmed.set()

    def _answer(self, ws, method, params):
        if method == "runtime.describe":
            return {
                "profile_id": "home",
                "instance_id": "i",
                "session_create": {"sources": ["cli", "tool"], "parameters": sorted(CREATE)},
            }
        if method in ("session.create", "session.resume"):
            if method == "session.create":
                assert set(params) == CREATE and params["source"] == "tool"
            sid = params.get("session_id") or f"local-{len(self.sessions) + 1}"
            self.sessions[sid] = ws
            return {"session_id": sid, "subscription_id": "sub", "pending": self.pending}
        if method == "prompt.submit":
            assert set(params) == SUBMIT and params["finite"] is True
            if known := self.submissions.get(params["submission_id"]):
                return {"admission_id": known.id, "status": self.receipts[known.id]["status"]}
            turn = FakeTurn(self, ws, params, f"a{len(self.receipts) + 1}")
            self.receipts[turn.id] = {"status": "started"}
            self.submissions[params["submission_id"]] = turn
            self.turn = turn
            threading.Thread(target=turn.run, daemon=True).start()
            return {"admission_id": turn.id, "status": "queued"}
        if method == "prompt.receipt":
            return self.receipts[params["admission_id"]]
        if method == "session.detach":
            self.sessions[params["session_id"]] = None  # one subscription per session
        if method == "prompt.cancel":
            for turn in self.submissions.values():
                if turn.id == params["admission_id"]:
                    turn.cancelled.set()
        if method in ("approval.respond", "clarify.respond"):
            self.turn.answers.put(params)
        return {}

    def sent(self, method):
        return [params for name, params in self.calls if name == method]


class FakeTurn:
    def __init__(self, gateway, ws, params, admission_id):
        self.gateway, self.ws, self.id = gateway, ws, admission_id
        self.sid, self.text = params["session_id"], params["text"]
        self.confirmed = threading.Event()
        self.cancelled = threading.Event()
        self.answers = queue.Queue()

    def event(self, kind, payload=None, admission=...):
        params = {
            "type": kind,
            "session_id": self.sid,
            "execution_generation": 1,
            "payload": payload or {},
        }
        if admission is not None:
            params["admission_id"] = self.id if admission is ... else admission
        if ws := self.gateway.sessions[self.sid]:
            with suppress(ConnectionClosed):  # Hermes works on without its clients
                ws.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": params}))

    def say(self, *parts):
        for text in parts:
            self.event("message.delta", {"text": text})

    def tool(self, call_id="c1"):
        call = {"tool_call_id": call_id, "tool_name": "terminal"}
        self.event("tool.start", {**call, "args": {"command": "date"}})
        self.event("tool.complete", {**call, "result": "ok"})

    def run(self):
        end = self.gateway.script(self)
        if end is None:
            return
        end = {**end}
        result = end.pop("result", {"final_response": end.get("text")})
        self.gateway.receipts[self.id] = {
            "status": "terminal",
            "outcome": end["outcome"],
            "result": result,
        }
        self.event("message.complete", end)


@pytest.fixture
def chat(monkeypatch, tmp_path):
    import backend.chat.engine as engine_module
    import backend.chat.gateway_link as link_module

    gateway = FakeGateway()

    class Command:
        """`hermes chat` as a fallback."""

        def __init__(self, cmd, **_kwargs):
            gateway.popened.append(cmd)
            output = [b"", b"from the command\n"]
            self.stdout = SimpleNamespace(read1=lambda _size: output.pop())
            self.stderr = iter([b"session_id: from-command\n"])
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        poll = terminate = kill = wait

    monkeypatch.setenv("HERMES_HUD_CHAT_GATEWAY", "1")
    hermes = tmp_path / "hermes"
    hermes.touch(0o755)
    monkeypatch.setattr(engine_module.shutil, "which", lambda _name: str(hermes))
    monkeypatch.setattr(subprocess, "run", gateway.run_command)
    monkeypatch.setattr(subprocess, "Popen", Command)
    for module in (engine_module, link_module):
        monkeypatch.setattr(module, "default_hermes_dir", lambda *_: str(tmp_path))
    monkeypatch.setattr(engine_module.ChatEngine, "_instance", None)
    engine = engine_module.ChatEngine()
    yield SimpleNamespace(
        engine=engine,
        gateway=gateway,
        home=tmp_path,
        session=engine.create_session(),
        link=engine._gateway,
    )
    for ws in gateway.sockets:
        ws.close()
    gateway.server.shutdown()


def send(chat, text="hi", session=None):
    return page(list(chat.engine.send_message((session or chat.session).id, text).iter_events()))


def page(events):
    """What the page shows, in order."""
    parts = []
    for event in events:
        kind, data = event.type, event.data
        if kind == "text-start":
            parts.append("")
        elif kind == "text-delta":
            parts[-1] += data["delta"]
        elif kind == "tool-input-available":
            parts.append(("tool", data["toolCallId"]))
        elif kind == "reasoning-delta":
            parts.append(("reasoning", data["delta"]))
        elif kind == "error":
            parts.append(("error", data["errorText"]))
        elif kind == "data-replaced":
            while parts and isinstance(parts[-1], str):
                parts.pop()
        elif kind == "finish":
            parts.append("finish")
    return parts


def wait_for(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.005)


def test_text_and_tools_arrive_live_over_one_connection(chat):
    release = threading.Event()

    def script(turn):
        turn.say("Let me ", "look.")
        turn.tool()
        assert release.wait(5)
        turn.say("the ", "answer")
        return DONE

    chat.gateway.script = script
    events = chat.engine.send_message(chat.session.id, "hi").iter_events()
    seen = []
    while not seen or seen[-1].type != "tool-output-available":
        seen.append(next(events))  # before the turn is over
    assert page(seen) == ["Let me look.", ("tool", "c1")]
    release.set()
    assert page([*seen, *events]) == ["Let me look.", ("tool", "c1"), "the answer", "finish"]
    assert chat.engine.get_composer_state(chat.session.id).status == "complete"

    assert send(chat)[-1] == "finish"
    assert chat.gateway.sent("session.resume")[0]["session_id"] == "local-1"
    assert len(chat.gateway.attached) == 1 and not chat.gateway.popened
    assert [p["end_reason"] for p in chat.gateway.sent("session.detach")] == ["cli_close"] * 2


@pytest.mark.parametrize(
    "script, shown",
    [
        # The model's stream broke; Hermes streams the whole answer again.
        (lambda t: t.say("the an", "the answer"), ["the answer"]),
        (lambda t: (t.say("the an"), t.event("message.delta"), t.say("other")), ["the answer"]),
        # Only text since the last tool call can be a first attempt at the answer.
        (lambda t: (t.say("note"), t.tool(), t.say("the a", "the answer")), ["note", ("tool", "c1"), "the answer"]),
        (lambda t: t.say("the ", "\n\nanswer\n"), ["the \n\nanswer\n"]),
        # An answer that Hermes joined from two blocks.
        (lambda t: (t.say("the "), t.event("message.interim"), t.say("answer")), ["the ", "answer"]),
        # Commentary, then the answer in its own block.
        (lambda t: (t.say("Hm."), t.event("message.interim"), t.say("the answer")), ["Hm.", "the answer"]),
        (lambda t: None, ["the answer"]),
        (lambda t: (t.say("the answer"), t.tool()), ["the answer", ("tool", "c1"), "the answer"]),
    ],
    ids=["retry", "retry-new-block", "after-tool", "spacing", "joined", "commentary", "unstreamed", "same-after-tool"],
)  # fmt: skip
def test_page_ends_with_the_final_answer(chat, script, shown):
    chat.gateway.script = lambda turn: script(turn) and None or DONE
    assert send(chat) == [*shown, "finish"]


def test_answer_that_was_already_shown_before_a_tool_is_not_repeated(chat):
    def script(turn):
        turn.say("the answer")
        turn.tool()
        return {**DONE, "response_reused": True}

    chat.gateway.script = script
    assert send(chat) == ["the answer", ("tool", "c1"), "finish"]


def test_reasoning_comes_from_the_database_and_no_card_twice(chat):
    conn = sqlite3.connect(chat.home / "state.db")
    conn.execute(
        "CREATE TABLE messages (session_id TEXT, tool_calls TEXT, reasoning TEXT, timestamp REAL)"
    )
    call = json.dumps([{"id": i, "function": {"name": "terminal"}} for i in ("c1", "c2")])
    conn.execute("INSERT INTO messages VALUES ('local-1', ?, 'thinking', 1)", (call,))
    conn.commit()
    conn.close()
    # c2 is a call whose event did not arrive
    chat.gateway.script = lambda turn: turn.tool("c1") or DONE
    assert send(chat) == [
        ("tool", "c1"),
        "the answer",
        ("reasoning", "thinking"),
        ("tool", "c2"),
        "finish",
    ]


@pytest.mark.parametrize(
    "end, shown",
    [
        (
            {"outcome": "failed", "text": "Sorry", "result": {"error": "No LLM provider configured. Run `hermes setup`"}},
            [("error", "CLI error: No LLM provider configured. Run `hermes setup`")],
        ),
        ({"outcome": "failed", "text": "Went wrong", "result": {}}, [("error", "CLI error: Went wrong")]),
        (
            {"outcome": "completed", "text": "half", "result": {"completed": False, "final_response": "half", "error": "limit"}},
            ["half", ("error", "CLI error: limit")],
        ),
        (
            {"outcome": "cancelled", "text": None, "warning": "Gateway restarting", "result": {}},
            [("error", "CLI error: Gateway restarting")],
        ),
    ],
    ids=["no-provider", "text-only", "partial", "interrupted"],
)  # fmt: skip
def test_failed_turn_shows_what_hermes_says(chat, end, shown):
    chat.gateway.script = lambda turn: end
    assert send(chat) == shown
    assert not chat.gateway.popened


@pytest.mark.parametrize(
    "broken",
    [
        lambda g: g.refuse.update({"attach": "old"}),
        lambda g: setattr(g, "versions", ("new", "old")),
        lambda g: setattr(g, "protocol", None),
        lambda g: g.refuse.update({"runtime.describe": "no"}),
        lambda g: g.refuse.update({"session.create": "no"}),
        lambda g: setattr(g, "pending", [{"status": "unknown"}]),
    ],
    ids=["no-attach", "outlived-update", "protocol", "describe", "create", "paused"],
)
def test_command_sends_the_message_if_the_gateway_cannot(chat, broken):
    broken(chat.gateway)
    assert send(chat) == ["from the command\n", "finish"]
    assert not chat.gateway.sent("prompt.submit")
    command = [str(chat.home / "hermes"), "chat", "-q", "hi", "-Q", "--source", "tool"]
    assert chat.gateway.popened == [command]


def test_refused_attach_is_not_repeated_for_every_message(chat):
    chat.gateway.refuse["attach"] = "old"
    send(chat)
    send(chat)
    assert len(chat.gateway.popened) == 2
    assert len(chat.gateway.attached) == 1


def test_chat_with_its_own_model_or_profile_uses_the_command(chat):
    for choice in ({"model": "m"}, {"profile": "p"}):
        send(chat, session=chat.engine.create_session(**choice))
    assert len(chat.gateway.popened) == 2
    assert not chat.gateway.attached


def lose_connection(turn):
    assert turn.confirmed.wait(5)
    turn.say("half")
    turn.ws.close()


@pytest.mark.parametrize(
    "script, refuse",
    [(lose_connection, {}), (lambda t: None, {"prompt.submit": "session_busy"})],
    ids=["lost", "refused"],
)
def test_message_is_never_sent_twice(chat, script, refuse):
    chat.gateway.script = script
    chat.gateway.refuse = refuse
    shown = send(chat)
    assert shown[-1][0] == "error"
    assert "finish" not in shown
    assert len(chat.gateway.sent("prompt.submit")) == 1
    assert not chat.gateway.popened

    chat.gateway.script, chat.gateway.refuse = lambda turn: DONE, {}
    assert send(chat) == ["the answer", "finish"]
    if script is lose_connection:
        assert len(chat.gateway.attached) == 2  # a new ticket


def test_unanswered_submit_is_not_sent_again(chat, monkeypatch):
    answer = chat.gateway._answer
    monkeypatch.setattr(
        chat.gateway,
        "_answer",
        lambda ws, method, params: (
            ws.close() if method == "prompt.submit" else answer(ws, method, params)
        ),
    )
    assert "lost" in send(chat)[-1][1]
    assert not chat.gateway.popened


def lose_submits(chat, monkeypatch, how, times=1):
    """Lose Hermes' answer to the first ``times`` attempts to send a message."""
    import backend.chat.gateway_link as link_module

    answer, left = chat.gateway._answer, iter(range(times))
    if how == "silent":
        monkeypatch.setattr(link_module, "_SUBMIT_TIMEOUT_S", 0.2)

    def lossy(ws, method, params):
        if method != "prompt.submit" or next(left, None) is None:
            return answer(ws, method, params)
        if how != "never arrived":
            answer(ws, method, params)
        if how != "silent":
            ws.close()
        return None

    monkeypatch.setattr(chat.gateway, "_answer", lossy)


@pytest.mark.parametrize("how", ["accepted", "never arrived", "silent"])
@pytest.mark.parametrize("ends", ["before the retry", "after the retry"])
def test_message_survives_a_lost_answer_and_runs_once(chat, monkeypatch, how, ends):
    def script(turn):
        if ends == "after the retry":
            wait_for(lambda: len(chat.gateway.sent("prompt.submit")) == 2)
            time.sleep(0.1)
        return DONE

    chat.gateway.script = script
    lose_submits(chat, monkeypatch, how)
    assert send(chat) == ["the answer", "finish"]
    assert len({p["submission_id"] for p in chat.gateway.sent("prompt.submit")}) == 1
    assert len(chat.gateway.submissions) == 1
    assert not chat.gateway.popened


def test_tool_that_started_while_the_answer_was_lost_gets_no_lone_end(chat, monkeypatch):
    def script(turn):
        call = {"tool_call_id": "c1", "tool_name": "terminal"}
        turn.event("tool.start", {**call, "args": {}})
        wait_for(lambda: len(chat.gateway.sent("prompt.submit")) == 2)
        time.sleep(0.1)
        turn.event("tool.complete", {**call, "result": "ok"})
        return DONE

    chat.gateway.script = script
    lose_submits(chat, monkeypatch, "silent")
    events = list(chat.engine.send_message(chat.session.id, "hi").iter_events())
    started = {e.data["toolCallId"] for e in events if e.type == "tool-input-available"}
    ended = {e.data["toolCallId"] for e in events if e.type == "tool-output-available"}
    assert ended <= started
    assert page(events) == ["the answer", "finish"]


def test_chat_keeps_its_session_if_hermes_never_confirms(chat, monkeypatch):
    lose_submits(chat, monkeypatch, "accepted", times=2)
    assert "lost" in send(chat)[-1][1]
    assert send(chat, "again") == ["the answer", "finish"]
    assert len(chat.gateway.sent("session.create")) == 1
    assert chat.gateway.sent("prompt.submit")[-1]["session_id"] == "local-1"


@pytest.mark.parametrize("how", ["accepted", "silent"])
def test_stop_reaches_a_message_whose_answer_was_lost(chat, monkeypatch, how):
    release, connect = threading.Event(), chat.link.connect
    chat.gateway.script = cancelled_while_running
    lose_submits(chat, monkeypatch, how)

    def slow_reconnect():
        if chat.gateway.submissions:
            assert release.wait(5)
        connect()

    monkeypatch.setattr(chat.link, "connect", slow_reconnect)
    chat.engine.send_message(chat.session.id, "hi")
    wait_for(lambda: chat.gateway.submissions)
    turn = chat.engine._processes[chat.session.id]
    turn.terminate()
    release.set()
    wait_for(lambda: turn.poll() == 0)
    assert chat.gateway.sent("prompt.cancel") == [{"session_id": "local-1", "admission_id": "a1"}]
    assert len(chat.gateway.submissions) == 1


def test_stop_reaches_hermes_after_the_connection_dropped(chat, monkeypatch):
    chat.gateway.script = cancelled_while_running
    answer = chat.gateway._answer

    def lossy(ws, method, params):
        if method == "prompt.cancel" and len(chat.gateway.sent(method)) == 1:
            return ws.close()
        return answer(ws, method, params)

    monkeypatch.setattr(chat.gateway, "_answer", lossy)
    chat.engine.send_message(chat.session.id, "hi")
    wait_for(lambda: chat.gateway.submissions)
    turn = chat.engine._processes[chat.session.id]
    wait_for(lambda: turn._admission)
    chat.engine.cancel_stream(chat.session.id)
    assert chat.gateway.turn.cancelled.wait(5)
    wait_for(lambda: turn.poll() == 0)


def test_new_message_is_answered_while_a_stopped_one_still_ends(chat):
    first_may_end, first_ended = threading.Event(), threading.Event()

    def first(turn):
        assert turn.cancelled.wait(5) and first_may_end.wait(5)
        return {"outcome": "cancelled", "text": ""}

    def second(turn):
        first_may_end.set()
        assert first_ended.wait(5)
        time.sleep(0.1)  # the first turn has left by now
        turn.say("the ", "answer")
        return DONE

    scripts = {"one": first, "two": second}
    chat.gateway.script = lambda turn: scripts[turn.text](turn)
    chat.engine.send_message(chat.session.id, "one")
    wait_for(lambda: chat.gateway.submissions)
    turn = chat.engine._processes[chat.session.id]
    wait_for(lambda: turn._admission)
    stop = threading.Thread(target=chat.engine.cancel_stream, args=(chat.session.id,))
    stop.start()
    threading.Thread(target=lambda: turn.wait(5) or first_ended.set()).start()
    wait_for(lambda: chat.session.id not in chat.engine._processes)
    shown = []
    reader = threading.Thread(target=lambda: shown.extend(send(chat, "two")), daemon=True)
    reader.start()
    reader.join(8)
    stop.join()
    assert shown == ["the answer", "finish"]


def test_unreadable_answer_to_submit_is_not_sent_again(chat, monkeypatch):
    answer = chat.gateway._answer
    monkeypatch.setattr(
        chat.gateway,
        "_answer",
        lambda ws, method, params: (
            [] if method == "prompt.submit" else answer(ws, method, params)
        ),
    )
    assert send(chat)[-1][0] == "error"
    assert not chat.gateway.popened


def test_stop_before_hermes_confirms_the_message(chat, monkeypatch):
    answer, asked, release = chat.gateway._answer, threading.Event(), threading.Event()

    def slow_submit(ws, method, params):
        if method == "prompt.submit":
            asked.set()
            assert release.wait(5)
        return answer(ws, method, params)

    monkeypatch.setattr(chat.gateway, "_answer", slow_submit)
    chat.gateway.script = cancelled_while_running
    chat.engine.send_message(chat.session.id, "hi")
    assert asked.wait(5)
    turn = chat.engine._processes[chat.session.id]
    turn.terminate()  # there is nothing to cancel by name yet
    release.set()
    wait_for(lambda: turn.poll() == 0)
    assert chat.gateway.sent("prompt.cancel") == [{"session_id": "local-1", "admission_id": "a1"}]


def test_result_is_read_after_hermes_dropped_events(chat):
    def script(turn):
        turn.say("the")
        chat.gateway.receipts[turn.id] = {
            "status": "terminal",
            "outcome": "completed",
            "result": {"final_response": "the answer"},
        }
        turn.event("session.replay_gap", admission=None)

    chat.gateway.script = script
    assert send(chat) == ["the answer", "finish"]


def test_another_message_in_the_same_chat_is_left_alone(chat):
    def script(turn):
        turn.event("message.delta", {"text": "from a terminal"}, admission="other")
        turn.event("message.complete", {"outcome": "completed", "text": "x"}, admission="other")
        return DONE

    chat.gateway.script = script
    assert send(chat) == ["the answer", "finish"]


def test_requests_for_approval_are_denied(chat):
    def script(turn):
        turn.event("approval.request", {"prompt_id": "p1", "execution_generation": 1})
        turn.event("clarify.request", {"prompt_id": "p2", "execution_generation": 1})
        assert turn.answers.get(timeout=5)["choice"] == "deny"
        assert turn.answers.get(timeout=5)["answer"] == ""
        return DONE

    chat.gateway.script = script
    assert send(chat) == ["the answer", "finish"]


def cancelled_while_running(turn):
    turn.tool()
    assert turn.cancelled.wait(5)
    return {"outcome": "cancelled", "text": ""}


def cancelled_in_queue(turn):
    """Hermes names a message that never ran only in the payload."""
    assert turn.cancelled.wait(5)
    turn.event("message.complete", {"admission_id": turn.id, "outcome": "cancelled"}, None)


@pytest.mark.parametrize("script", [cancelled_while_running, cancelled_in_queue])
@pytest.mark.parametrize("how", ["stop", "delete", "replace", "shutdown"])
def test_every_way_to_end_a_run_cancels_exactly_it(chat, how, script):
    scripts = iter([script, lambda turn: DONE])
    chat.gateway.script = lambda turn: next(scripts)(turn)
    chat.engine.send_message(chat.session.id, "hi")
    wait_for(lambda: chat.gateway.sent("prompt.submit"))
    turn = chat.engine._processes[chat.session.id]
    wait_for(lambda: turn._admission)
    if how == "stop":
        assert chat.engine.cancel_stream(chat.session.id)
        assert chat.engine.get_composer_state(chat.session.id).status == "cancelled"
    elif how == "delete":
        chat.engine.end_session(chat.session.id)
    elif how == "replace":
        assert send(chat, "again") == ["the answer", "finish"]
    else:
        chat.engine.cleanup_all()
    assert turn.poll() == 0
    assert chat.gateway.sent("prompt.cancel") == [{"session_id": "local-1", "admission_id": "a1"}]
    assert not chat.gateway.popened


def test_stop_before_the_message_is_sent_keeps_it_unsent(chat, monkeypatch):
    connecting, release = threading.Event(), threading.Event()
    connect = chat.link.connect

    def slow_connect():
        connecting.set()
        assert release.wait(5)
        connect()

    monkeypatch.setattr(chat.link, "connect", slow_connect)
    chat.engine.send_message(chat.session.id, "hi")
    assert connecting.wait(5)
    turn = chat.engine._processes[chat.session.id]
    chat.engine.cancel_stream(chat.session.id)
    release.set()
    wait_for(lambda: chat.gateway.sent("session.detach"))
    assert turn.poll() == 0
    assert not chat.gateway.sent("prompt.submit") and not chat.gateway.popened


def test_opening_chat_never_starts_a_gateway(chat):
    chat.gateway.absent = True
    chat.engine.list_sessions()
    wait_for(lambda: chat.gateway.attached)
    assert chat.gateway.attached == [[]]
    send(chat)
    assert chat.gateway.attached == [[], ["--start"]]


def test_new_chat_carries_the_shell_settings_but_no_secrets(chat, monkeypatch):
    (chat.home / "config.yaml").write_text(
        "terminal:\n  client_env_passthrough: [MY_SDK, MY_SDK_TOKEN]\n"
    )
    for name in ("NODE_OPTIONS", "NODE_AUTH_TOKEN", "MY_SDK", "MY_SDK_TOKEN", "UNRELATED"):
        monkeypatch.setenv(name, "x")
    send(chat)
    env = chat.gateway.sent("session.create")[0]["client_env"]
    assert {"PATH", "NODE_OPTIONS", "MY_SDK"} <= set(env)
    assert not {"NODE_AUTH_TOKEN", "MY_SDK_TOKEN", "UNRELATED"} & set(env)


def test_ticket_is_never_logged(chat, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    shown = [send(chat)]
    chat.gateway.script = lose_connection
    shown.append(send(chat))
    chat.gateway.protocol = None
    shown.append(send(chat))
    assert len(chat.gateway.attached) == 2
    output = "".join(capfd.readouterr())
    # the server side of this test logs its handshake; the HUD's side must not
    ours = [r.getMessage() for r in caplog.records if r.name != "websockets.server"]
    assert "secret-ticket" not in f"{shown}{output}{ours}"


def test_connection_closes_when_idle(chat, monkeypatch):
    monkeypatch.setattr("backend.chat.gateway_link._IDLE_S", 0.05)
    send(chat)
    wait_for(lambda: chat.link._ws is None)
    assert send(chat) == ["the answer", "finish"]
    assert len(chat.gateway.attached) == 2


def test_nothing_is_loaded_without_the_setting():
    script = """
import sys
import backend.main
from backend.chat import chat_engine
assert chat_engine._gateway is None
print(sorted(m for m in sys.modules if "gateway_link" in m or m.startswith("websockets")))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.stdout == "[]\n", result.stderr
