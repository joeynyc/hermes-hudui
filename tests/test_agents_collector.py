"""Tests for the agents collector: the /proc scan, macOS ps and recent sessions."""

from __future__ import annotations

import os
import sqlite3
import subprocess

import pytest

from backend.collectors import agents


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(agents.sys, "platform", "linux")


def _fake_proc(root, processes):
    for pid, (cmdline, comm) in processes.items():
        entry = root / str(pid)
        entry.mkdir()
        if cmdline is not None:
            (entry / "cmdline").write_bytes(cmdline)
        if comm is not None:
            (entry / "comm").write_bytes(comm)


def test_scan_reads_what_pgrep_searches(tmp_path, linux):
    limit = agents._PGREP_CMDLINE_LIMIT
    _fake_proc(tmp_path, {
        100: (b"node\0/opt/claude\0", b"node\n"),
        20: (b"", b"codex\n"),               # zombie: only the name is left
        3: (None, None),                     # exited after the listing
        40: (b"foo\0", b"claude\n"),         # the name is only a fallback
        50: (b"\xff\0" + b"x" * limit + b"claude\0", b"sh\n"),
    })
    (tmp_path / "uptime").write_text("1 1")

    scan = agents._read_proc_cmdlines(str(tmp_path))

    assert [pid for pid, _ in scan] == [20, 40, 50, 100]
    matches = {
        binary: [a.pid for a in agents._get_process_info_linux(binary, binary, scan)]
        for binary in ("claude", "codex", "opencode")
    }
    assert matches == {"claude": [100], "codex": [20], "opencode": [None]}


def test_collect_lists_each_process_once_and_skips_the_hud(tmp_path, monkeypatch, linux):
    scan = [
        (os.getppid(), b"hermes hud"),
        (os.getpid(), b"hermes hud"),
        (4000001, b"hermes --with claude"),
        (4000002, b"claude"),
    ]
    monkeypatch.setattr(agents, "_read_proc_cmdlines", lambda: scan)
    monkeypatch.setattr(agents, "_list_tmux_panes", lambda: [])

    state = agents.collect_agents(str(tmp_path))

    assert [(p.name, p.pid) for p in state.live()] == [
        ("hermes", 4000001),
        ("claude", 4000002),
    ]
    assert [p.name for p in state.idle()] == [
        name for name, _ in agents.AGENT_PROCESSES if name not in ("hermes", "claude")
    ]


def test_pgrep_is_used_without_proc(tmp_path, monkeypatch, linux):
    (tmp_path / "empty").mkdir()
    assert agents._read_proc_cmdlines(str(tmp_path / "missing")) is None
    assert agents._read_proc_cmdlines(str(tmp_path / "empty")) is None

    def fake_run(cmd, **kwargs):
        found = cmd == ["pgrep", "-f", "claude"]
        return subprocess.CompletedProcess(cmd, 0 if found else 1, "4000001\n4000002\n" if found else "", "")

    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    assert [a.pid for a in agents._get_process_info_linux("claude", "claude", None)] == [4000001, 4000002]
    assert [a.running for a in agents._get_process_info_linux("codex", "codex", None)] == [False]


# Layout of macOS ps with empty headers, from the printf formats in Apple's
# adv_cmds ps/print.c. A dynamic column is as wide as its widest value.
_MACOS_PS_WIDTHS = {"pid": "5", "ppid": "5", "rss": "6", "etime": "11", "tty": "-8", "command": "-0"}


@pytest.fixture
def macos(monkeypatch):
    """Fake macOS pgrep, ps and lsof; returns the process table and the commands run."""
    table: dict[int, dict[str, object]] = {}
    calls: list[str] = []

    def add(pid, command, ppid=1, rss=2048, etime="01:00", tty="??"):
        table[pid] = {"pid": pid, "ppid": ppid, "rss": rss, "etime": etime, "tty": tty, "command": command}

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == "pgrep":  # leaves out its ancestors
            hidden, pid = set(), os.getpid()
            while pid in table:
                hidden.add(pid)
                pid = table[pid]["ppid"]
            lines = [str(pid) for pid in table if cmd[2] in table[pid]["command"] and pid not in hidden]
        elif cmd[0] == "ps":
            columns = [column.rstrip("=") for column in cmd[2].split(",")]
            wanted = [int(cmd[4])] if "-p" in cmd else list(table)
            lines = [  # sorted by terminal first
                " ".join(f"%{_MACOS_PS_WIDTHS[c]}s" % table[pid][c] for c in columns)
                for pid in sorted(wanted, key=lambda pid: (table[pid]["tty"], pid))
            ]
        else:
            lines = [f"p{cmd[2]}", "fcwd", "n/Users/me/project", "ftxt", "n/usr/local/bin/hermes"]
        out = "".join(f"{line}\n" for line in lines).encode("utf-8", "surrogateescape")
        out = out.decode("utf-8", kwargs.get("errors") or "strict")
        return subprocess.CompletedProcess(cmd, 0 if lines else 1, out, "")

    monkeypatch.setattr(agents.sys, "platform", "darwin")
    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    monkeypatch.setattr(agents, "_list_tmux_panes", lambda: [])
    add(1, "/sbin/launchd", ppid=0)
    return add, calls


def test_macos_without_agents(tmp_path, macos):
    _, calls = macos
    state = agents.collect_agents(str(tmp_path))
    assert [(p.name, p.running) for p in state.processes] == [
        (name, False) for name, _ in agents.AGENT_PROCESSES
    ]
    assert calls == ["ps"]


@pytest.mark.parametrize("etime, seconds, uptime", [
    ("00:07", 7, "7s"),
    ("60:00", 3600, "1h"),
    ("03:25:10", 12310, "3h25m"),
    ("02-03:00:01", 183601, "2d3h"),
    ("123-04:05:06", 10641906, "123d4h"),
])
def test_macos_one_process(tmp_path, macos, etime, seconds, uptime):
    add, calls = macos
    add(4000001, "hermes chat", rss=65536, etime=etime, tty="ttys003")

    assert agents.collect_agents(str(tmp_path)).live() == [agents.AgentProcess(
        name="hermes", binary="hermes", running=True, pid=4000001,
        uptime=uptime, uptime_seconds=seconds, cmdline="hermes chat", mem_mb=64.0, tty="ttys003",
    )]
    assert calls == ["ps"]


def test_macos_reads_many_processes_with_one_ps(tmp_path, macos):
    add, calls = macos
    pids = list(range(4000001, 4000031))
    for i, pid in enumerate(pids):
        add(pid, f"hermes --with claude {i}" if i < 20 else f"claude {i}",
            rss=1024 * i, etime=f"00:{i:02d}", tty=f"ttys{99 - i:03d}" if i % 2 else "??")
    add(pids[3], "hermes --prompt  " + "x" * 5000)
    add(pids[4], "hermes \udcff")  # not valid UTF-8
    add(pids[5], "(hermes)")  # arguments could not be read
    add(4000031, "Hermes")
    add(4000032, "")

    live = agents.collect_agents(str(tmp_path)).live()

    assert calls == ["ps"]
    assert [p.pid for p in live] == pids
    assert [p.name for p in live] == ["hermes"] * 20 + ["claude"] * 10
    assert live[3].cmdline == "hermes --prompt  " + "x" * 60 + "..."
    assert live[4].cmdline == "hermes \ufffd"
    assert live[5].cmdline == "(hermes)"
    assert [(p.mem_mb, p.uptime_seconds, p.tty) for p in live[6:]] == [
        (float(i), i, f"ttys{99 - i:03d}" if i % 2 else None) for i in range(6, 30)
    ]


def test_macos_leaves_out_the_hud_and_its_ancestors(tmp_path, macos):
    add, calls = macos
    add(4000001, "claude")
    add(4000002, "zsh -c hermes-hud", ppid=4000001)
    add(os.getpid(), "python hermes-hud", ppid=4000002)
    add(4000003, "hermes chat", ppid=os.getpid())
    add(4000004, "claude", ppid=4000001)

    live = agents.collect_agents(str(tmp_path)).live()

    assert [(p.name, p.pid) for p in live] == [("hermes", 4000003), ("claude", 4000004)]
    assert calls == ["ps"]


@pytest.mark.parametrize("failure", ["timeout", "missing", "exit code"])
def test_macos_uses_pgrep_when_ps_fails(tmp_path, macos, monkeypatch, failure):
    add, _ = macos
    add(4000001, "codex")
    fake_run = agents.subprocess.run

    def failing_ps(cmd, **kwargs):
        if cmd[0] != "ps":
            return fake_run(cmd, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 5)
        if failure == "missing":
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, 1, "4000001 1 00:01 ?? codex\n", "")

    monkeypatch.setattr(agents.subprocess, "run", failing_ps)
    assert agents.collect_agents(str(tmp_path)).live() == [
        agents.AgentProcess(name="codex", binary="codex", running=True, pid=4000001)
    ]


def test_recent_sessions_order_and_counts(tmp_path):
    conn = sqlite3.connect(tmp_path / "state.db")
    conn.executescript("""
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT,
                               started_at REAL, ended_at REAL, model TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, tool_calls TEXT);
    """)
    conn.executemany(
        "INSERT INTO sessions VALUES (?, 'cli', NULL, ?, NULL, NULL)",
        [("no-start", None), ("tie-b", 200.0), ("old", 100.0), ("tie-a", 200.0), ("new", 300.0)],
    )
    conn.executemany(
        "INSERT INTO messages (session_id, tool_calls) VALUES (?, ?)",
        [("new", None), ("new", "[]"), ("new", '[{"id": "c1"}]'),
         ("tie-a", None), ("no-start", "[{}]"), ("orphan", "[{}]")],
    )
    conn.commit()
    conn.close()

    def rows(limit):
        return [
            (s.session_id, s.message_count, s.tool_call_count)
            for s in agents._get_recent_sessions(str(tmp_path), limit)
        ]

    expected = [("new", 3, 1), ("tie-a", 1, 0), ("tie-b", 0, 0), ("old", 0, 0), ("no-start", 1, 1)]
    assert rows(10) == expected
    assert rows(2) == expected[:2]
