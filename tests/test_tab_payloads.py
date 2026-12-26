"""The Sessions and Skills tabs ask for part of what the default responses hold.

Whatever they leave out, the parts they do request must match the default
response, which other consumers keep using.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest

from backend.api.sessions import get_sessions
from backend.api.skills import get_skills, get_skills_in_category
from backend.cache import clear_cache
from backend.collectors.models import SessionInfo, SessionsState


@pytest.fixture(autouse=True)
def hermes_home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    clear_cache()
    yield tmp_path
    clear_cache()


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


def test_skill_summary_and_categories_match_the_full_response(hermes_home: Path) -> None:
    for i, rel in enumerate(["web/a", "web/b", "R&D 100%/c", "loose"]):
        skill = hermes_home / "skills" / rel / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\ndescription: skill {i}\n---\n")
        os.utime(skill, (1_700_000_000 + i * 60,) * 2)

    everything = get_skills(summary=False)
    summary = get_skills(summary=True)

    assert everything["category_counts"] == {"web": 2, "R&D 100%": 1, "uncategorized": 1}
    assert summary == {key: everything[key] for key in summary}
    assert summary.keys() == everything.keys() - {"skills", "by_category"}
    for category, skills in everything["by_category"].items():
        assert get_skills_in_category(category) == skills
    assert get_skills_in_category("missing") == []
