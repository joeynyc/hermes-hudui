import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from backend.chat.live_tools import _MARK, LiveTools
from backend.chat.streamer import ChatStreamer

SCHEMA = """
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
    content TEXT, tool_calls TEXT, tool_call_id TEXT, reasoning TEXT, timestamp REAL);
"""


class Hermes:
    """What Hermes leaves in its database while it works."""

    def __init__(self, folder):
        self.folder = folder
        self.db = sqlite3.connect(folder / "state.db", isolation_level=None)
        self.db.executescript(SCHEMA)
        self.clock = time.time()

    def session(self, name, env=None, prompt="hi"):
        """Create a session for a process that was started with ``env``."""
        kept = {k: v for k, v in (env or {}).items() if k.startswith("NODE_")}
        self.created_with(name, {"policy": {"client_env_json": json.dumps(kept)}})
        self.message(name, "user", content=prompt)

    def created_with(self, name, receipt):
        value = receipt if isinstance(receipt, str) else json.dumps(receipt)
        self.db.execute(
            "INSERT INTO state_meta VALUES (?, ?)", (f"gateway.local_policy.v1:{name}", value)
        )

    def message(self, session, role, at=None, **columns):
        self.clock += 0.001
        row = {"session_id": session, "role": role, "timestamp": at or self.clock, **columns}
        self.db.execute(
            f"INSERT INTO messages ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
            list(row.values()),
        )

    def call(self, session, *ids, **columns):
        calls = [
            {"id": i, "function": {"name": "terminal", "arguments": '{"n": 1}'}} for i in ids
        ]
        self.message(session, "assistant", tool_calls=json.dumps(calls), **columns)


@pytest.fixture
def hermes(tmp_path):
    return Hermes(tmp_path)


def turn(hermes, prompt="hi", session_id=None):
    """A turn whose hermes process has started; polled by the test, not a thread."""
    live = LiveTools(ChatStreamer(), hermes.folder, prompt, session_id)
    live._run = lambda: None
    live.start()
    return live


def shown(live):
    names = {
        "tool-input-available": "start",
        "tool-output-available": "end",
        "reasoning-delta": "reasoning",
    }
    events = []
    while not live._streamer._queue.empty():
        event = live._streamer._queue.get()
        if event.type in names:
            data = event.data
            events.append((names[event.type], data.get("toolCallId") or data.get("delta")))
    return events


def test_cards_follow_the_tools_and_are_not_repeated_after_the_turn(hermes, monkeypatch):
    import backend.chat.engine as engine

    live = turn(hermes)
    live._try_poll()  # before hermes has done anything
    hermes.session("s", live.env)
    live._try_poll()
    hermes.call("s", "a", "b", reasoning="plan")
    live._try_poll()
    assert shown(live) == [("reasoning", "plan"), ("start", "a"), ("start", "b")]

    hermes.message("s", "tool", tool_call_id="b")
    live._try_poll()
    assert shown(live) == [("end", "b")]

    # "a" gets no result, e.g. because it was blocked
    hermes.message("s", "assistant", reasoning="more")
    hermes.call("s", "c")
    live._try_poll()
    assert shown(live) == [("end", "a"), ("reasoning", "more"), ("start", "c")]

    hermes.message("s", "assistant", reasoning="answer")
    live.stop()
    assert shown(live) == [("end", "c")]

    monkeypatch.setattr(engine, "default_hermes_dir", lambda *args: str(hermes.folder))
    engine._emit_tool_events(live._streamer, "s", live=live)
    assert shown(live) == [("reasoning", "answer")]  # below the answer, as always


def outside_chat(hermes, live):  # e.g. any program, also with --source tool
    hermes.session("other")


def outside_chat_before_ours(hermes, live):
    hermes.session("other")
    hermes.session("ours", live.env)


def outside_chat_after_ours(hermes, live):
    hermes.session("ours", live.env)
    hermes.session("other")


def chat_of_another_turn(hermes, live):
    hermes.session("other", turn(hermes).env)


def chat_started_by_a_tool_of_ours(hermes, live):
    hermes.session("ours", live.env)
    hermes.session("other", live.env, prompt="another question")


def same_chat_started_by_a_tool_of_ours(hermes, live):
    hermes.session("ours", live.env)
    hermes.session("other", live.env)


def lost_link(hermes, live):  # also what a Hermes before 0.22.3 leaves
    hermes.message("other", "user", content="hi")


def link_without_environment(hermes, live):
    hermes.created_with("other", {"policy": {"client_env_json": None}})
    hermes.message("other", "user", content="hi")


def link_in_another_format(hermes, live):
    hermes.created_with("other", ["policy"])
    hermes.message("other", "user", content="hi")


def broken_link(hermes, live):
    hermes.created_with("other", '{"policy": {')
    hermes.message("other", "user", content="hi")


def no_links_at_all(hermes, live):
    hermes.db.execute("DROP TABLE state_meta")
    hermes.message("other", "user", content="hi")


@pytest.mark.parametrize(
    "situation",
    [
        outside_chat, outside_chat_before_ours, outside_chat_after_ours, chat_of_another_turn,
        chat_started_by_a_tool_of_ours, same_chat_started_by_a_tool_of_ours, lost_link,
        link_without_environment, link_in_another_format, broken_link, no_links_at_all,
    ],
)
def test_only_the_session_of_our_own_process_is_shown(hermes, situation):
    live = turn(hermes)
    situation(hermes, live)
    hermes.call("other", "x")
    hermes.call("ours", "a")
    live._try_poll()
    live.stop()
    certain = (outside_chat_before_ours, outside_chat_after_ours, chat_started_by_a_tool_of_ours)
    assert shown(live) == ([("start", "a"), ("end", "a")] if situation in certain else [])


def test_the_same_message_in_several_chats_at_once(hermes):
    turns = {name: turn(hermes) for name in "abc"}
    for name, live in turns.items():
        hermes.session(name, live.env)
        hermes.call(name, f"call-{name}")
    for name, live in turns.items():
        live._try_poll()
        assert shown(live) == [("start", f"call-{name}")]


@pytest.mark.parametrize("jump", [-86400, 86400])
@pytest.mark.parametrize("resumed", [False, True])
def test_clock_changes_during_a_turn(hermes, monkeypatch, jump, resumed):
    started = hermes.clock
    if resumed:
        hermes.session("s")
        hermes.call("s", "old", at=started)
    live = turn(hermes, session_id="s" if resumed else None)
    if resumed:
        hermes.message("s", "user", content="hi")
    else:
        hermes.session("s", live.env)
    hermes.call("s", "a")
    live._try_poll()
    assert shown(live) == [("start", "a")]

    hermes.clock = started + jump
    monkeypatch.setattr(time, "time", lambda: started + jump)
    hermes.message("s", "tool", tool_call_id="a")
    hermes.session("other")
    hermes.call("other", "x")
    if resumed:
        hermes.call("s", "old", at=started)  # copied by compression
    hermes.call("s", "b")
    live._try_poll()
    assert shown(live) == [("end", "a"), ("start", "b")]


def test_a_known_chat_starts_hermes_with_an_unchanged_environment(hermes, monkeypatch):
    monkeypatch.setenv("SOME_SETTING", "1")
    assert turn(hermes, session_id="s").env is None
    env = turn(hermes).env
    assert env.pop(_MARK)
    assert env == os.environ


def test_resumed_chat_shows_only_this_turn(hermes):
    hermes.session("s")
    hermes.call("s", "old", reasoning="old", at=100)
    live = turn(hermes, "next", session_id="s")
    hermes.message("s", "user", content="next")
    hermes.call("s", "old", reasoning="old", at=100)  # copied by compression
    hermes.call("s", "new", at=200)
    hermes.call("s", "new", at=200)  # copied as well
    hermes.call("someone-else", "x")
    live._try_poll()
    assert shown(live) == [("start", "new")]


def test_unusable_database_leaves_the_calls_for_after_the_turn(hermes, tmp_path):
    live = turn(hermes, session_id="s")
    hermes.call("s", "a")
    hermes.db.execute("BEGIN EXCLUSIVE")
    live._try_poll()
    assert shown(live) == []
    hermes.db.execute("COMMIT")
    live._try_poll()
    assert shown(live) == [("start", "a")]

    empty = tmp_path / "empty"
    empty.mkdir()
    live = LiveTools(ChatStreamer(), empty, "hi", "s")
    live.start()
    live.stop()
    assert not (empty / "state.db").exists()


# A Hermes whose gateway runs the tools. Text mode has it end the run on SIGTERM.
GATEWAY = """
import os, subprocess, time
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
CLI = """#!{python}
import json, os, signal, sqlite3, sys, time
if "--version" in sys.argv:
    print("Hermes Agent v1.0.2 (2026.9.24)")
    sys.exit()
assert sys.argv[1:3] == ["chat", "-q"] and sys.argv[4:] == ["-Q", "--source", "tool"], sys.argv
run = sys.argv[3]
def interrupt(*_):
    open("{home}/interrupt-" + run, "w").close()
    time.sleep(0.2)
    os._exit(130)
signal.signal(signal.SIGTERM, interrupt)
db = sqlite3.connect("{home}/state.db", isolation_level=None)
session = "local-" + run
def add(role, **columns):
    row = dict(columns, session_id=session, role=role, timestamp=time.time())
    db.execute("INSERT INTO messages (" + ",".join(row) + ") VALUES (" + ",".join("?" * len(row)) + ")", list(row.values()))
kept = {{k: v for k, v in os.environ.items() if k.startswith("NODE_")}}
receipt = json.dumps({{"policy": {{"client_env_json": json.dumps(kept)}}}})
db.execute("INSERT INTO state_meta VALUES (?, ?)", ("gateway.local_policy.v1:" + session, receipt))
add("user", content=run)
add("assistant", tool_calls=json.dumps([{{"id": "call-" + run, "function": {{"name": "terminal", "arguments": "{{}}"}}}}]))
open("{home}/start-" + run, "w").close()
while not os.path.exists("{home}/finish-" + run):
    time.sleep(0.01)
add("tool", tool_call_id="call-" + run)
add("assistant", content="All done")
print("All done")
print("\\nsession_id: " + session, file=sys.stderr)
"""


@pytest.fixture
def gateway_chat(monkeypatch, tmp_path):
    import backend.api.chat as chat_api
    import backend.chat.engine as engine_module

    with sqlite3.connect(tmp_path / "state.db") as db:
        db.executescript(SCHEMA)
    db.close()
    launcher = tmp_path / "hermes"
    launcher.write_text(CLI.format(python=sys.executable, home=tmp_path))
    launcher.chmod(0o755)
    monkeypatch.setattr(engine_module.ChatEngine, "_instance", None)
    monkeypatch.setattr(engine_module.shutil, "which", lambda name: str(launcher))
    monkeypatch.setattr(engine_module, "default_hermes_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr("backend.chat.live_tools._POLL_S", 0.01)
    engine = engine_module.ChatEngine()
    monkeypatch.setattr(chat_api, "chat_engine", engine)
    monkeypatch.setattr(chat_api, "_ABANDON_GRACE_S", 0)
    gateway = subprocess.Popen(
        [sys.executable, "-c", GATEWAY.format(home=tmp_path)], start_new_session=True
    )
    yield engine, chat_api, gateway
    engine.cleanup_all()
    os.killpg(gateway.pid, signal.SIGKILL)
    gateway.wait()


def wait_for_card(streamer, tool_id):
    while True:
        event = streamer._queue.get(timeout=5)
        if event.type == "tool-input-available":
            assert event.data["toolCallId"] == tool_id
            return


def test_new_chat_shows_the_card_while_the_tool_runs(gateway_chat, tmp_path):
    engine, _, _ = gateway_chat
    session = engine.create_session()
    streamer = engine.send_message(session.id, "mine")
    wait_for_card(streamer, "call-mine")
    (tmp_path / "finish-mine").touch()  # only now can the tool end
    rest = [event.type for event in streamer.iter_events()]
    assert rest == [
        "tool-output-available", "text-start", "text-delta", "text-end", "finish",
    ]
    assert session.hermes_session_id == "local-mine"


def _is_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize(
    "ending", ["stop", "delete", "new message", "browser gone", "server shutdown"]
)
def test_every_ending_still_ends_the_tool(gateway_chat, tmp_path, ending):
    engine, chat_api, gateway = gateway_chat

    def tool_of(run):
        deadline = time.time() + 5
        while not (tmp_path / f"tool-{run}").exists():
            assert time.time() < deadline, f"the tool of {run} did not start"
            time.sleep(0.01)
        return int((tmp_path / f"tool-{run}").read_text())

    session = engine.create_session()
    streamer = engine.send_message(session.id, "mine")
    mine = tool_of("mine")
    wait_for_card(streamer, "call-mine")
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
    engine.cleanup_all()
    deadline = time.time() + 5
    while any("(_run)" in thread.name for thread in threading.enumerate()):
        assert time.time() < deadline, "a follower outlived its turn"
        time.sleep(0.01)
