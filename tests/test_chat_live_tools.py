import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from backend.chat.live_tools import LiveTools
from backend.chat.streamer import ChatStreamer

OURS = 1000  # process id of the turn under test
SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, created_source TEXT, started_at REAL);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
    content TEXT, tool_calls TEXT, tool_call_id TEXT, reasoning TEXT, timestamp REAL);
"""


@pytest.fixture(autouse=True)
def no_other_turns(monkeypatch):
    monkeypatch.setattr(LiveTools, "_turns", [])
    LiveTools._own_pids.clear()


class Hermes:
    """What Hermes leaves in its folder while it works."""

    def __init__(self, folder):
        self.folder = folder
        self.processes = []
        self.db = sqlite3.connect(folder / "state.db", isolation_level=None)
        self.db.executescript(SCHEMA)
        self.clock = time.time()
        self.process(1, started=-3600)  # an old terminal session

    def process(self, pid, started=0.0, purpose="cli"):
        created = started if started is None else time.time() + started
        self.processes.append({"pid": pid, "purpose": purpose, "create_time": created})
        self.save_processes()

    def save_processes(self):
        ledger = self.folder / "spawn-ledger.json"
        ledger.write_text(json.dumps(self.processes))

    def session(self, name, prompt="hi", source="local", created="tool", started=1.0):
        self.db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            (name, source, created, time.time() + started),
        )
        self.message(name, "user", content=prompt)

    def message(self, session, role, at=None, **columns):
        self.clock = max(self.clock, time.time()) + 0.001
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


def turn(hermes, prompt="hi", session_id=None, pid=OURS):
    """A turn whose hermes process has started; polled by the test, not a thread."""
    live = LiveTools(ChatStreamer(), hermes.folder, prompt, session_id)
    live._run = lambda: None
    live.start(pid)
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
    hermes.process(OURS)
    hermes.session("s")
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


def outside_process(hermes):
    hermes.process(2)
    hermes.session("other")


def outside_process_of_unknown_age(hermes):
    hermes.process(2, started=None)
    hermes.session("other")


def outside_process_and_ours(hermes):
    outside_process(hermes)
    hermes.session("ours")


def unlisted_program(hermes):  # no process entry, but two sessions fit
    hermes.session("other")
    hermes.session("ours")


def older_chat(hermes):
    hermes.session("other", started=-5)


def chat_from_elsewhere(hermes):
    hermes.session("other", source="cli", created="cli")


def prompt_was_rewritten(hermes):
    hermes.session("other", prompt="hi there")


def our_process_is_not_listed(hermes):  # a Hermes that keeps no list
    hermes.processes = []
    hermes.save_processes()
    hermes.session("other")


def broken_process_list(hermes):
    (hermes.folder / "spawn-ledger.json").write_text("[{")
    hermes.session("other")


@pytest.mark.parametrize(
    "situation",
    [
        outside_process, outside_process_of_unknown_age, outside_process_and_ours,
        unlisted_program, older_chat, chat_from_elsewhere, prompt_was_rewritten,
        our_process_is_not_listed, broken_process_list,
    ],
)
def test_calls_that_may_be_another_chats_are_never_shown(hermes, situation):
    live = turn(hermes)
    hermes.process(OURS)
    situation(hermes)
    live._try_poll()
    hermes.call("other", "x")
    live._try_poll()
    live.stop()
    assert shown(live) == []


def test_outside_process_is_remembered_after_it_ended(hermes):
    live = turn(hermes)
    hermes.process(OURS)
    outside_process(hermes)
    live._try_poll()
    hermes.processes = [p for p in hermes.processes if p["pid"] != 2]
    hermes.save_processes()
    hermes.call("other", "x")
    live._try_poll()
    assert shown(live) == []


def test_two_turns_with_the_same_prompt_never_mix(hermes):
    first = turn(hermes, "Do it.", pid=11)
    second = turn(hermes, "Do it. ", pid=12)  # Hermes may trim it
    for pid in (11, 12):
        hermes.process(pid)
    for name in ("one", "two"):
        hermes.session(name, prompt="Do it.")
        hermes.call(name, name)
        first._try_poll()
        second._try_poll()
    assert shown(first) == shown(second) == []

    # Stop, then the same again: the first session may still get rows.
    first.stop()
    second.stop()
    third = turn(hermes, "Do it.", pid=13)
    hermes.process(13)
    hermes.session("late", prompt="Do it.")
    hermes.call("late", "x")
    third._try_poll()
    assert shown(third) == []


def test_a_turn_does_not_take_the_session_of_an_earlier_one(hermes):
    first = turn(hermes, pid=11)
    second = turn(hermes, pid=12)
    for pid in (11, 12):
        hermes.process(pid)
    first._session_id = "one"
    hermes.session("one")
    hermes.call("one", "x")
    second._try_poll()
    assert shown(second) == []


def test_turns_with_different_prompts_run_side_by_side(hermes):
    turns = {name: turn(hermes, name, pid=pid) for pid, name in enumerate("ab", 11)}
    for pid, name in enumerate("ab", 11):
        hermes.process(pid)
        hermes.session(f"session-{name}", prompt=name)
        hermes.call(f"session-{name}", f"call-{name}")
    for name, live in turns.items():
        live._try_poll()
        assert shown(live) == [("start", f"call-{name}")]


def test_resumed_chat_shows_only_this_turn(hermes):
    hermes.session("s")
    hermes.call("s", "old", reasoning="old", at=100)
    live = turn(hermes, "next", session_id="s")
    hermes.message("s", "user", content="next")
    hermes.call("s", "old", reasoning="old", at=100)  # copied by compression
    hermes.call("s", "new", at=live._started_at + 1)
    hermes.call("s", "new", at=live._started_at + 1)  # copied as well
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
    live.start(OURS)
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
with open("{home}/ledger-" + run, "w") as file:
    json.dump([{{"pid": os.getpid(), "purpose": "cli", "create_time": time.time()}}], file)
os.rename("{home}/ledger-" + run, "{home}/spawn-ledger.json")
db = sqlite3.connect("{home}/state.db", isolation_level=None)
session = "local-" + run
def add(role, **columns):
    row = dict(columns, session_id=session, role=role, timestamp=time.time())
    db.execute("INSERT INTO messages (" + ",".join(row) + ") VALUES (" + ",".join("?" * len(row)) + ")", list(row.values()))
db.execute("INSERT INTO sessions VALUES (?, 'local', 'tool', ?)", (session, time.time()))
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
    while any(t._ended_at is None for t in LiveTools._turns):
        assert time.time() < deadline, "a follower outlived its turn"
        time.sleep(0.01)
