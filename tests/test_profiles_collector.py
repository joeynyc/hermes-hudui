"""Freshness and reuse in the profiles collector (backend/collectors/profiles.py)."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend.collectors.profiles as profile_collector
from backend.api.cache import cache_clear, cache_stats
from backend.api.profiles import (
    ProfileCompressionEdit,
    ProfileEditBody,
    ProfileModelEdit,
    update_profile_edit,
)

SCHEMA = """
CREATE TABLE sessions (
    id TEXT, message_count INTEGER, tool_call_count INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, started_at REAL
)
"""


@pytest.fixture(autouse=True)
def fake_systemctl(monkeypatch) -> list[list[str]]:
    """Clear reused data and answer systemctl; returns the units of each call."""
    for cache in ("_skill_counts", "_timed_out_servers"):
        monkeypatch.setattr(profile_collector, cache, {})
    monkeypatch.setattr(profile_collector, "_ALIAS_BIN_DIRS", [])
    calls = []

    def run(cmd, **kwargs):
        units = cmd[3:]
        calls.append(units)
        lines = ["active" if "work" in unit else "inactive" for unit in units]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(lines) + "\n", "")

    monkeypatch.setattr(profile_collector.subprocess, "run", run)
    return calls


@pytest.fixture
def settled_files(monkeypatch) -> None:
    """Make files that were just written count as unchanged for a while."""
    real_time = time.time
    monkeypatch.setattr(profile_collector.time, "time", lambda: real_time() + 60)


def _create_db(profile_dir: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(profile_dir / "state.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(SCHEMA)
    _add_session(conn)
    return conn


def _add_session(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO sessions VALUES ('s', 1, 1, 1, 1, 1700000000)")
    conn.commit()


def _add_skill(profile_dir: Path, name: str) -> Path:
    skill = profile_dir / "skills" / "tools" / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
    return skill


def _collect(home: Path) -> dict:
    return {p.name: p for p in profile_collector.collect_profiles(str(home)).profiles}


def test_skills_are_not_walked_again_after_unrelated_writes(
    tmp_path: Path, settled_files, monkeypatch
) -> None:
    _create_db(tmp_path).close()
    _add_skill(tmp_path, "one")
    first = _collect(tmp_path)["default"]
    assert (first.session_count, first.skill_count) == (1, 1)

    (tmp_path / "agent.log").write_text("line\n", encoding="utf-8")
    monkeypatch.setattr(profile_collector.os, "scandir", None)

    assert _collect(tmp_path)["default"] == first


def test_wal_commit_is_visible_while_the_writer_stays_open(tmp_path: Path) -> None:
    writer = _create_db(tmp_path)
    try:
        for expected in (1, 2, 3):
            assert _collect(tmp_path)["default"].session_count == expected
            _add_session(writer)
    finally:
        writer.close()


def test_skill_added_within_one_timestamp_tick_is_visible(
    tmp_path: Path, monkeypatch
) -> None:
    now = time.time_ns()
    monkeypatch.setattr(profile_collector, "_change_time", lambda path: now)
    for expected in (1, 2):
        _add_skill(tmp_path, f"skill-{expected}")
        assert _collect(tmp_path)["default"].skill_count == expected


def test_skill_changes_are_visible(tmp_path: Path, settled_files) -> None:
    def count() -> int:
        result = _collect(tmp_path)["default"].skill_count
        time.sleep(0.02)  # past the file timestamp granularity
        return result

    assert count() == 0
    first = _add_skill(tmp_path, "one")
    assert count() == 1
    nested = _add_skill(tmp_path, "one/nested")
    assert count() == 2
    (nested / "SKILL.md").unlink()
    assert count() == 1
    (nested / "SKILL.md").write_text("# Back\n", encoding="utf-8")
    assert count() == 2
    first.rename(tmp_path / "elsewhere")
    assert count() == 0
    (tmp_path / "elsewhere").rename(first)
    assert count() == 2


@pytest.mark.parametrize(
    "file, text, field, value",
    [
        ("config.yaml", "model:\n  default: m2\n", "model", "m2"),
        ("SOUL.md", "New soul\n", "soul_summary", "New soul"),
        ("memories/MEMORY.md", "a\u00a7b", "memory_entries", 2),
        ("memories/USER.md", "a\u00a7b", "user_entries", 2),
        (".env", "NEW_API_KEY=x\n", "api_keys", ["NEW_API_KEY"]),
        ("cron/jobs.json", '{"jobs": [{}, {}]}', "cron_job_count", 2),
    ],
)
def test_file_changes_are_visible(
    tmp_path: Path, settled_files, file: str, text: str, field: str, value
) -> None:
    profile_dir = tmp_path / "profiles" / "work"
    path = profile_dir / file
    path.parent.mkdir(parents=True)
    assert getattr(_collect(tmp_path)["work"], field) != value

    path.write_text(text, encoding="utf-8")
    assert getattr(_collect(tmp_path)["work"], field) == value

    path.unlink()
    assert getattr(_collect(tmp_path)["work"], field) != value


def test_profile_edit_create_and_delete_are_visible(
    tmp_path: Path, settled_files, monkeypatch
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert list(_collect(tmp_path)) == ["default"]

    work = tmp_path / "profiles" / "work"
    work.mkdir(parents=True)
    assert _collect(tmp_path)["work"].gateway_status == "active"

    monkeypatch.setattr(
        profile_collector, "urlopen", lambda *a, **k: SimpleNamespace(status=200)
    )
    update_profile_edit(
        "work",
        ProfileEditBody(
            model=ProfileModelEdit(default="m", base_url="http://localhost:8080/v1"),
            compression=ProfileCompressionEdit(),
        ),
    )
    edited = _collect(tmp_path)["work"]
    assert (edited.model, edited.server_status) == ("m", "running")

    shutil.rmtree(work)
    assert list(_collect(tmp_path)) == ["default"]


def test_gateways_share_one_systemctl_call_and_are_never_stale(
    tmp_path: Path, monkeypatch
) -> None:
    for name in ("alpha", "work"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    calls = []
    running = {"hermes-gateway-work"}

    def run(cmd, **kwargs):
        calls.append(cmd[3:])
        lines = ["active" if u in running else "inactive" for u in cmd[3:]]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(lines), "")

    monkeypatch.setattr(profile_collector.subprocess, "run", run)

    def statuses() -> list[str]:
        return [p.gateway_status for p in _collect(tmp_path).values()]

    assert statuses() == ["inactive", "inactive", "active"]
    running.add("hermes-gateway-alpha")
    assert statuses() == ["inactive", "active", "active"]
    assert calls == [
        ["hermes-gateway", "hermes-gateway-alpha", "hermes-gateway-work"]
    ] * 2


def test_unanswered_systemctl_reports_unknown(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "profiles" / "work").mkdir(parents=True)

    def short_answer(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "active\n", "")

    def missing(cmd, **kwargs):
        raise FileNotFoundError

    for run in (short_answer, missing):
        monkeypatch.setattr(profile_collector.subprocess, "run", run)
        profiles = _collect(tmp_path).values()
        assert [p.gateway_status for p in profiles] == ["unknown", "unknown"]


def test_glob_profile_name_cannot_shift_other_gateway_statuses(
    tmp_path: Path, fake_systemctl
) -> None:
    for name in ("a*", "b"):
        (tmp_path / "profiles" / name).mkdir(parents=True)

    _collect(tmp_path)

    assert sorted(fake_systemctl) == [
        ["hermes-gateway", "hermes-gateway-b"],
        ["hermes-gateway-a*"],
    ]


def test_local_servers_are_checked_once_each_and_in_parallel(
    tmp_path: Path, monkeypatch
) -> None:
    urls = {
        "a": "http://localhost:8001/v1",
        "b": "http://localhost:8001/other",
        "c": "http://localhost:8002/v1",
    }
    for name, url in urls.items():
        profile_dir = tmp_path / "profiles" / name
        profile_dir.mkdir(parents=True)
        (profile_dir / "config.yaml").write_text(
            f"model:\n  default: m\n  base_url: {url}\n", encoding="utf-8"
        )
    both_waiting = threading.Barrier(2, timeout=5)
    checked = []

    def hung(url, timeout):
        checked.append(url)
        both_waiting.wait()
        raise TimeoutError

    monkeypatch.setattr(profile_collector, "urlopen", hung)
    profiles = _collect(tmp_path)

    assert sorted(checked) == [
        "http://localhost:8001/health",
        "http://localhost:8002/health",
    ]
    assert [profiles[n].server_status for n in "abc"] == ["stopped"] * 3
    assert profiles["default"].server_status == "n/a"


@pytest.fixture
def hung_server(tmp_path: Path, monkeypatch) -> SimpleNamespace:
    """One profile whose local server just timed out, on a fake clock."""
    (tmp_path / "config.yaml").write_text(
        "model:\n  default: m\n  base_url: http://localhost:8001/v1\n",
        encoding="utf-8",
    )
    server = SimpleNamespace(now=time.time(), answer=threading.Event(), checks=0)
    server.answer.set()
    server.healthy = False

    def urlopen(url, timeout):
        server.checks += 1
        assert server.answer.wait(5)
        if server.healthy:
            return SimpleNamespace(status=200)
        server.now += timeout
        raise TimeoutError

    monkeypatch.setattr(profile_collector, "urlopen", urlopen)
    monkeypatch.setattr(profile_collector.time, "time", lambda: server.now)
    assert _collect(tmp_path)["default"].server_status == "stopped"
    return server


def _join_background_checks() -> None:
    for thread in threading.enumerate():
        if getattr(thread, "_target", None) is profile_collector._check_server:
            thread.join(5)


def test_hung_server_is_rechecked_without_waiting(
    tmp_path: Path, hung_server
) -> None:
    hung_server.now += 30
    hung_server.answer.clear()  # a request that waited would fail the test
    hung_server.healthy = True
    assert _collect(tmp_path)["default"].server_status == "stopped"

    hung_server.answer.set()
    _join_background_checks()
    assert _collect(tmp_path)["default"].server_status == "running"


def test_old_timeout_is_not_reported_as_current(tmp_path: Path, hung_server) -> None:
    hung_server.healthy = True
    hung_server.now += profile_collector._TIMED_OUT_TTL
    assert _collect(tmp_path)["default"].server_status == "running"


def test_cache_endpoints_cover_reused_profile_data(
    tmp_path: Path, hung_server
) -> None:
    _add_skill(tmp_path, "one")
    hung_server.now += 60  # long enough after the change to keep the count
    _collect(tmp_path)
    keys = {entry["key"] for entry in cache_stats()["entries"]}
    assert {
        f"profile_skills:{tmp_path / 'skills'}",
        "profile_server:http://localhost:8001",
    } <= keys

    assert cache_clear()["cleared"] >= 2
    hung_server.healthy = True
    assert _collect(tmp_path)["default"].server_status == "running"
