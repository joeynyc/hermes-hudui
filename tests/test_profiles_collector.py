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
    for cache in ("_status_cache", "_session_stats_cache", "_skill_count_cache"):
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


@pytest.fixture
def db_opens(monkeypatch) -> list[str]:
    opened = []
    connect = sqlite3.connect

    def counting_connect(path, *args, **kwargs):
        opened.append(path)
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(profile_collector.sqlite3, "connect", counting_connect)
    return opened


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


def test_unchanged_data_is_reused_despite_unrelated_writes(
    tmp_path: Path, settled_files, db_opens, monkeypatch
) -> None:
    _create_db(tmp_path).close()
    _add_skill(tmp_path, "one")
    db_opens.clear()
    first = _collect(tmp_path)["default"]

    # The collector's own open left no WAL behind; agents write logs all day.
    (tmp_path / "agent.log").write_text("line\n", encoding="utf-8")
    monkeypatch.setattr(profile_collector.os, "scandir", None)

    assert _collect(tmp_path)["default"] == first
    assert (first.session_count, first.skill_count) == (1, 1)
    assert len(db_opens) == 1


def test_wal_commit_is_visible_while_the_writer_stays_open(
    tmp_path: Path, settled_files
) -> None:
    writer = _create_db(tmp_path)
    try:
        for expected in (1, 2, 3):
            assert _collect(tmp_path)["default"].session_count == expected
            time.sleep(0.02)  # past the file timestamp granularity
            _add_session(writer)
    finally:
        writer.close()


def test_recently_written_database_is_read_again(tmp_path: Path, db_opens) -> None:
    """A second write in the same timestamp tick must not be missed."""
    _create_db(tmp_path).close()
    db_opens.clear()

    _collect(tmp_path)
    _collect(tmp_path)

    assert len(db_opens) == 2


def test_failed_database_read_is_not_kept(
    tmp_path: Path, settled_files, monkeypatch
) -> None:
    _create_db(tmp_path).close()

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(profile_collector.sqlite3, "connect", locked)
        assert _collect(tmp_path)["default"].session_count == 0

    assert _collect(tmp_path)["default"].session_count == 1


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


def test_gateways_share_one_systemctl_call_until_the_status_expires(
    tmp_path: Path, fake_systemctl, monkeypatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(profile_collector.time, "monotonic", lambda: clock[0])
    for name in ("alpha", "work"):
        (tmp_path / "profiles" / name).mkdir(parents=True)

    profiles = _collect(tmp_path)
    assert {n: p.gateway_status for n, p in profiles.items()} == {
        "default": "inactive",
        "alpha": "inactive",
        "work": "active",
    }
    units = ["hermes-gateway", "hermes-gateway-alpha", "hermes-gateway-work"]
    assert fake_systemctl == [units]

    clock[0] += profile_collector._STATUS_TTL - 1
    _collect(tmp_path)
    assert fake_systemctl == [units]

    clock[0] += 1
    _collect(tmp_path)
    assert fake_systemctl == [units, units]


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
