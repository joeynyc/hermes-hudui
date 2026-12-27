"""Tests for the cron mutation API (backend/api/cron.py).

Cron create/delete shell out to the ``hermes`` CLI rather than writing
``jobs.json`` directly, so the surface this module owns — and the part worth
guarding — is argv construction, input validation (non-empty schedule,
positive repeat, absolute workdir), and subprocess error propagation. The
``hermes`` binary is faked so nothing real is scheduled.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time

import pytest
from fastapi import HTTPException

import backend.api.cron as cron
from backend.api.cron import CreateCronBody, create_job, delete_job, get_cron, run_job
from backend.websocket_manager import WebSocketManager


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stderr = stderr


@pytest.fixture
def captured_calls(monkeypatch):
    """Pretend the hermes CLI exists; capture each subprocess invocation."""
    monkeypatch.setattr(cron, "_HERMES_BIN", "/usr/bin/hermes")
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return _FakeCompleted(returncode=0)

    monkeypatch.setattr(cron.subprocess, "run", fake_run)
    return calls


def test_create_builds_minimal_command(captured_calls) -> None:
    result = create_job(CreateCronBody(schedule="@daily"))
    assert result == {"status": "ok"}

    cmd, kwargs = captured_calls[0]
    assert cmd == ["/usr/bin/hermes", "cron", "create", "--", "@daily"]
    assert kwargs.get("timeout") == 10
    assert kwargs.get("capture_output") is True


def test_create_builds_full_command_in_order(captured_calls) -> None:
    create_job(
        CreateCronBody(
            schedule="0 9 * * *",
            prompt="do the thing",
            name="morning",
            deliver="email",
            repeat=3,
            skills=["seo", "  ", "social"],  # blank entry is dropped
            script="/opt/run.sh",
            workdir="/home/user/proj",
        )
    )

    cmd, _ = captured_calls[0]
    assert cmd == [
        "/usr/bin/hermes",
        "cron",
        "create",
        "--name=morning",
        "--deliver=email",
        "--repeat=3",
        "--skill=seo",
        "--skill=social",
        "--script=/opt/run.sh",
        "--workdir=/home/user/proj",
        "--",
        "0 9 * * *",
        "do the thing",
    ]


def test_create_builds_agent_020_flags(captured_calls) -> None:
    create_job(
        CreateCronBody(
            schedule="30m",
            prompt="watch it",
            model="grok-4.6",
            provider="xai",
            continuity=True,
            monitor_url="https://example.com/status",
        )
    )
    cmd, _ = captured_calls[0]
    assert cmd == [
        "/usr/bin/hermes",
        "cron",
        "create",
        "--model=grok-4.6",
        "--provider=xai",
        "--continuity",
        "--monitor-url=https://example.com/status",
        "--",
        "30m",
        "watch it",
    ]


def test_create_rejects_monitor_with_no_agent(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily", no_agent=True, monitor_script="watch.py"))
    assert exc.value.status_code == 400
    assert captured_calls == []


def test_create_rejects_non_http_monitor_url(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily", monitor_url="ftp://example.com"))
    assert exc.value.status_code == 400
    assert captured_calls == []


def test_create_rejects_empty_schedule(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="   "))
    assert exc.value.status_code == 400
    assert captured_calls == []  # never shelled out


def test_create_rejects_nonpositive_repeat(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily", repeat=0))
    assert exc.value.status_code == 400
    assert captured_calls == []


def test_create_rejects_relative_workdir(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily", workdir="relative/path"))
    assert exc.value.status_code == 400
    assert captured_calls == []


def test_create_propagates_cli_failure(monkeypatch) -> None:
    monkeypatch.setattr(cron, "_HERMES_BIN", "/usr/bin/hermes")
    monkeypatch.setattr(
        cron.subprocess,
        "run",
        lambda cmd, **kw: _FakeCompleted(returncode=1, stderr=b"boom"),
    )
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily"))
    assert exc.value.status_code == 500
    assert "boom" in exc.value.detail


def test_delete_builds_remove_command(captured_calls) -> None:
    result = delete_job("job_42")
    assert result == {"status": "ok"}

    cmd, _ = captured_calls[0]
    assert cmd == ["/usr/bin/hermes", "cron", "remove", "--", "job_42"]


def test_delete_propagates_cli_failure(monkeypatch) -> None:
    monkeypatch.setattr(cron, "_HERMES_BIN", "/usr/bin/hermes")
    monkeypatch.setattr(
        cron.subprocess,
        "run",
        lambda cmd, **kw: _FakeCompleted(returncode=2, stderr=b"no such job"),
    )
    with pytest.raises(HTTPException) as exc:
        delete_job("ghost")
    assert exc.value.status_code == 500
    assert "no such job" in exc.value.detail


def test_delete_rejects_option_injection(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        delete_job("--help")
    assert exc.value.status_code == 400
    assert captured_calls == []


def test_create_terminates_options_before_user_positionals(captured_calls) -> None:
    create_job(CreateCronBody(schedule="--help", prompt="--version"))

    cmd, _ = captured_calls[0]
    assert cmd[-3:] == ["--", "--help", "--version"]


def test_create_rejects_nul_bytes(captured_calls) -> None:
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily", prompt="hello\x00world"))
    assert exc.value.status_code == 400
    assert captured_calls == []


def test_missing_hermes_binary_returns_503(monkeypatch) -> None:
    monkeypatch.setattr(cron, "_HERMES_BIN", None)
    with pytest.raises(HTTPException) as exc:
        create_job(CreateCronBody(schedule="@daily"))
    assert exc.value.status_code == 503


def test_cron_mutation_routes_are_registered(registered_routes) -> None:
    assert ("POST", "/api/cron") in registered_routes
    assert ("DELETE", "/api/cron/{job_id}") in registered_routes


# ``hermes cron run`` exits only when the job is done. This stand-in prints more
# than a pipe holds, then waits for ``finish`` to appear and exits with its content.
_FAKE_HERMES = """#!{python}
import os, pathlib, sys, time
home = pathlib.Path(os.environ["HERMES_HOME"])
job = sys.argv[-1]
print("secret-token " * 20000, flush=True)
print("secret-token " * 20000, file=sys.stderr, flush=True)
own_session = os.getsid(0) == os.getpid()
deadline = time.monotonic() + 20
while not (home / "finish").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
(home / f"{{job}}.done").write_text(f"{{sys.argv[1:]}} own_session={{own_session}}")
sys.exit(int((home / "finish").read_text()))
"""


@pytest.fixture
def slow_hermes(tmp_path, monkeypatch):
    """A real process as hermes, and a Hermes home with two jobs."""
    binary = tmp_path / "hermes"
    binary.write_text(_FAKE_HERMES.format(python=sys.executable))
    binary.chmod(0o755)
    (tmp_path / "cron").mkdir()
    (tmp_path / "cron" / "jobs.json").write_text(
        json.dumps({"jobs": [{"id": "job1"}, {"id": "job2"}]})
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(cron, "_HERMES_BIN", str(binary))
    monkeypatch.setattr(cron, "_manual_runs", {}, raising=False)
    yield tmp_path
    (tmp_path / "finish").write_text("0")


def _finish(home, exit_code: int = 0) -> None:
    (home / "finish.new").write_text(str(exit_code))
    (home / "finish.new").replace(home / "finish")


def _wait_for(condition) -> None:
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def _manual_run(job_id: str) -> dict | None:
    return next(j for j in get_cron()["jobs"] if j["id"] == job_id).get("manual_run")


def test_run_is_not_cut_off_when_the_job_outlasts_the_cli_limit(slow_hermes, monkeypatch) -> None:
    # Shorten the limit of the other actions instead of waiting 10 seconds for it.
    real_run = subprocess.run
    monkeypatch.setattr(
        cron.subprocess, "run", lambda *a, **kw: real_run(*a, **{**kw, "timeout": 0.5})
    )
    assert run_job("job1") == {"status": "ok"}
    time.sleep(1)
    _finish(slow_hermes)

    done = slow_hermes / "job1.done"
    _wait_for(done.exists)
    assert done.read_text() == "['cron', 'run', '--', 'job1'] own_session=True"
    _wait_for(lambda: not _manual_run("job1")["running"])
    assert _manual_run("job1")["failed_at"] is None


def test_run_refuses_a_second_start_of_the_same_job_only(slow_hermes) -> None:
    run_job("job1")
    assert _manual_run("job1")["running"] is True
    assert _manual_run("job2") is None
    with pytest.raises(HTTPException) as exc:
        run_job("job1")
    assert exc.value.status_code == 409
    run_job("job2")

    _finish(slow_hermes)
    _wait_for(lambda: not _manual_run("job1")["running"])
    assert run_job("job1") == {"status": "ok"}


def test_failed_run_is_reported_without_its_output(slow_hermes) -> None:
    _finish(slow_hermes, exit_code=3)
    run_job("job1")
    _wait_for(lambda: not _manual_run("job1")["running"])

    run = _manual_run("job1")
    assert run["exit_code"] == 3
    assert run["failed_at"]
    assert "secret" not in json.dumps(get_cron())

    _finish(slow_hermes)
    run_job("job1")
    _wait_for(lambda: not _manual_run("job1")["running"])
    assert _manual_run("job1")["failed_at"] is None


def test_open_pages_are_told_when_a_run_has_ended(slow_hermes, monkeypatch) -> None:
    class Page:
        def __init__(self) -> None:
            self.messages: asyncio.Queue = asyncio.Queue()

        async def accept(self) -> None:
            pass

        async def send_text(self, text: str) -> None:
            # What a page that refetches on this message would see
            self.messages.put_nowait((json.loads(text), _manual_run("job1")["running"]))

    async def scenario():
        manager, page = WebSocketManager(), Page()
        monkeypatch.setattr(cron, "ws_manager", manager)
        await manager.connect(page)
        await asyncio.to_thread(run_job, "job1")
        assert page.messages.empty()
        _finish(slow_hermes)
        return await asyncio.wait_for(page.messages.get(), 15)

    message, still_running = asyncio.run(scenario())
    assert message == {"type": "data_changed", "data_types": ["cron"]}
    assert still_running is False


def test_run_refuses_before_starting_anything(slow_hermes, monkeypatch) -> None:
    for job_id, status in (("--help", 400), ("ghost", 404)):
        with pytest.raises(HTTPException) as exc:
            run_job(job_id)
        assert exc.value.status_code == status
    monkeypatch.setattr(cron, "_HERMES_BIN", None)
    with pytest.raises(HTTPException) as exc:
        run_job("job1")
    assert exc.value.status_code == 503
    assert cron._manual_runs == {}
