"""The Sessions and Skills tabs ask for part of what the default responses hold.

Whatever they leave out, the parts they do request must match the default
response, which other consumers keep using.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import Request

from backend.api.sessions import get_sessions
from backend.api.skills import get_skills
from backend.cache import clear_cache
from backend.collectors.models import SessionInfo, SessionsState


@pytest.fixture(autouse=True)
def hermes_home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    clear_cache()
    yield tmp_path
    clear_cache()


def _poll_skills(etag: str = "", grouped: bool = True):
    headers = [(b"if-none-match", etag.encode())] if etag else []
    return get_skills(Request({"type": "http", "headers": headers}), grouped=grouped)


def _write_skill(home: Path, rel: str, description: str) -> Path:
    path = home / "skills" / rel / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ndescription: {description}\n---\n")
    return path


def test_session_limit_caps_the_list_but_not_the_totals(monkeypatch) -> None:
    # No daily stats (that query failed): totals fall back to adding up the
    # sessions and must still count the ones the limit leaves out.
    state = SessionsState(
        sessions=[
            SessionInfo(
                id=f"s{i}",
                source="cli",
                title=None,
                started_at=datetime(2026, 1, 9 - i),
                ended_at=None,
                message_count=2,
                tool_call_count=1,
                input_tokens=10,
                output_tokens=0,
            )
            for i in range(5)
        ]
    )
    monkeypatch.setattr("backend.api.sessions.collect_sessions", lambda: state)

    everything = get_sessions(limit=None)
    limited = get_sessions(limit=2)

    assert (everything["total_sessions"], everything["total_tokens"]) == (5, 50)
    assert [s["id"] for s in everything["sessions"]] == ["s0", "s1", "s2", "s3", "s4"]
    assert limited == {**everything, "sessions": everything["sessions"][:2]}


def test_grouped_skills_leave_out_only_the_repeated_list(hermes_home: Path) -> None:
    _write_skill(hermes_home, "web/a", "first")
    _write_skill(hermes_home, "R&D 100%/b", "second")

    everything = json.loads(_poll_skills(grouped=False).body)
    grouped = json.loads(_poll_skills().body)

    assert everything["category_counts"] == {"web": 1, "R&D 100%": 1}
    listed = sorted(everything.pop("skills"), key=lambda s: s["name"])
    repeated = sorted(sum(grouped["by_category"].values(), []), key=lambda s: s["name"])
    assert listed == repeated
    assert grouped == everything


def test_skills_poll_is_empty_until_any_skill_changes(hermes_home: Path) -> None:
    path = _write_skill(hermes_home, "web/a", "first")
    known = _poll_skills().headers["etag"]

    unchanged = _poll_skills(known)
    assert (unchanged.status_code, unchanged.body) == (304, b"")
    assert unchanged.headers["etag"] == known

    # Same size and modification time: only the description differs.
    stat = path.stat()
    _write_skill(hermes_home, "web/a", "other")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    clear_cache()

    changed = _poll_skills(known)
    assert changed.status_code == 200
    assert json.loads(changed.body)["by_category"]["web"][0]["description"] == "other"
