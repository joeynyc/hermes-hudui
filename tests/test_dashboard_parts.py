import sqlite3
import time

import pytest

from backend import cache
from backend.api import dashboard


def test_overview_and_details_show_the_same_values_as_the_full_dashboard(
    tmp_path, monkeypatch
) -> None:
    """Both read their data in their own way; the page must not depend on which."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HUD_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(
        "backend.collectors.health._hermes_cli_info", lambda: ("ok", "hermes", "1")
    )
    cache.clear_cache()
    (tmp_path / "config.yaml").write_text("model:\n  default: m\n  provider: p\n")
    (tmp_path / ".env").write_text("OPENROUTER_API_KEY=x\nEXTRA_TOKEN=x\n")
    (tmp_path / "memories").mkdir()
    (tmp_path / "memories/MEMORY.md").write_text("gotcha: verify before you trust")
    now = time.time()
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.executescript(
            """
            CREATE TABLE sessions(
                id TEXT, source TEXT, title TEXT, model TEXT, model_config TEXT,
                parent_session_id TEXT, end_reason TEXT, started_at REAL, ended_at REAL,
                message_count INT, tool_call_count INT, input_tokens INT, output_tokens INT,
                cache_read_tokens INT, cache_write_tokens INT, reasoning_tokens INT,
                estimated_cost_usd REAL
            );
            CREATE TABLE messages(
                id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
                tool_calls TEXT, timestamp REAL
            );
            """
        )
        conn.executemany(
            "INSERT INTO sessions(id, source, started_at, message_count, tool_call_count,"
            " input_tokens, output_tokens) VALUES(?, ?, ?, ?, ?, ?, ?)",
            [
                ("a", "cli", now - 60, 5, 2, 10, 20),
                ("b", "telegram", now - 9 * 86400, None, 1, 7, 1),
                ("c", "tool", now - 30, 99, 99, 99, 99),
            ],
        )
        conn.execute(
            "INSERT INTO messages VALUES(1, 'a', 'assistant', '', ?, ?)",
            ('[{"function": {"name": "terminal"}}]', now),
        )

    def assert_subset(part, whole) -> None:
        if isinstance(part, dict):
            for key, value in part.items():
                assert_subset(value, whole[key])
        elif isinstance(part, list):
            assert len(part) == len(whole)
            for item, whole_item in zip(part, whole):
                assert_subset(item, whole_item)
        else:
            assert part == whole

    full = dashboard.get_dashboard()
    details = dashboard.get_dashboard_details()

    assert full["state"]["sessions"]["total_messages"] == 5
    assert_subset(dashboard.get_dashboard_overview(), full)
    assert details.pop("tool_usage") == full["state"]["sessions"]["tool_usage"] == {"terminal": 1}
    assert_subset(details, full)


def test_overview_fails_instead_of_reporting_zero_sessions(tmp_path, monkeypatch) -> None:
    """The page keeps its last totals when a refresh fails, but would show zeros."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "state.db").write_bytes(b"not a database" * 100)

    with pytest.raises(sqlite3.DatabaseError):
        dashboard.get_dashboard_overview()
