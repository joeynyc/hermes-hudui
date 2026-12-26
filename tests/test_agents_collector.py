"""Tests for the agents collector: the /proc scan and recent sessions."""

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
