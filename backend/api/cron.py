"""Cron jobs endpoints."""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.collectors.cron import collect_cron

from ..websocket_manager import ws_manager
from .serialize import to_dict

router = APIRouter()

_HERMES_BIN: str | None = shutil.which("hermes")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def _hermes() -> str:
    if not _HERMES_BIN:
        raise HTTPException(status_code=503, detail="hermes CLI not found")
    return _HERMES_BIN


def _run(action: str, job_id: str) -> None:
    if not _JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="invalid cron job id")
    result = subprocess.run(
        [_hermes(), "cron", action, "--", job_id],
        capture_output=True,
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip() or f"hermes cron {action} failed"
        raise HTTPException(status_code=500, detail=detail)


@dataclass
class _ManualRun:
    running: bool = True
    failed_at: str | None = None
    exit_code: int | None = None


# The latest run of each job that was started from the HUD, by job id
_manual_runs: dict[str, _ManualRun] = {}
_manual_runs_lock = threading.Lock()


def _start_run(job_id: str) -> None:
    """Start a job and return at once: ``hermes cron run`` exits when the job is done.

    The process gets its own session and no pipe to the HUD, so that the job
    outlives the server. Its output is dropped: it has no size limit and can hold
    secrets, and Hermes keeps its own record of every run.
    """
    if not _JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=400, detail="invalid cron job id")
    hermes = _hermes()
    if not any(job.id == job_id for job in collect_cron(history=False).jobs):
        raise HTTPException(status_code=404, detail="cron job not found")
    with _manual_runs_lock:
        previous = _manual_runs.get(job_id)
        if previous and previous.running:
            raise HTTPException(status_code=409, detail="this job is already running")
        process = subprocess.Popen(
            [hermes, "cron", "run", "--", job_id],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        run = _manual_runs[job_id] = _ManualRun()
    threading.Thread(target=_finish_run, args=(process, run), daemon=True).start()


def _finish_run(process: subprocess.Popen, run: _ManualRun) -> None:
    """Wait for a run to end, keep its failure for the Cron tab and refresh open pages."""
    exit_code = process.wait()
    if exit_code != 0:
        run.failed_at = datetime.now(timezone.utc).isoformat()
        run.exit_code = exit_code
    run.running = False
    ws_manager.broadcast_from_thread({"type": "data_changed", "data_types": ["cron"]})


class CreateCronBody(BaseModel):
    schedule: str = Field(min_length=1, max_length=256)
    prompt: str | None = Field(default=None, max_length=50_000)
    name: str | None = Field(default=None, max_length=200)
    deliver: str | None = Field(default=None, max_length=500)
    repeat: int | None = None
    skills: list[str] = Field(default_factory=list, max_length=64)
    script: str | None = Field(default=None, max_length=1024)
    workdir: str | None = Field(default=None, max_length=4096)
    model: str | None = Field(default=None, max_length=200)
    provider: str | None = Field(default=None, max_length=200)
    continuity: bool = False
    no_agent: bool = False
    monitor_script: str | None = Field(default=None, max_length=1024)
    monitor_url: str | None = Field(default=None, max_length=2048)


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _reject_nul(label: str, value: str | None) -> None:
    if value is not None and "\x00" in value:
        raise HTTPException(
            status_code=400,
            detail=f"{label} contains an invalid character",
        )


def _run_create(body: CreateCronBody) -> None:
    schedule = _clean_optional(body.schedule)
    if not schedule:
        raise HTTPException(status_code=400, detail="schedule cannot be empty")

    prompt = _clean_optional(body.prompt)
    name = _clean_optional(body.name)
    deliver = _clean_optional(body.deliver)
    script = _clean_optional(body.script)
    workdir = _clean_optional(body.workdir)
    model = _clean_optional(body.model)
    provider = _clean_optional(body.provider)
    monitor_script = _clean_optional(body.monitor_script)
    monitor_url = _clean_optional(body.monitor_url)
    skills = [skill.strip() for skill in body.skills if skill.strip()]

    for label, value in (
        ("schedule", schedule),
        ("prompt", prompt),
        ("name", name),
        ("deliver", deliver),
        ("script", script),
        ("workdir", workdir),
        ("model", model),
        ("provider", provider),
        ("monitor_script", monitor_script),
        ("monitor_url", monitor_url),
    ):
        _reject_nul(label, value)
    for skill in skills:
        _reject_nul("skill", skill)
        if len(skill) > 200:
            raise HTTPException(status_code=400, detail="skill name is too long")

    if body.repeat is not None and body.repeat < 1:
        raise HTTPException(status_code=400, detail="repeat must be a positive integer")

    if workdir and not Path(workdir).is_absolute():
        raise HTTPException(status_code=400, detail="workdir must be an absolute path")

    if monitor_script and monitor_url:
        raise HTTPException(status_code=400, detail="use only one of monitor_script or monitor_url")
    if body.no_agent and (monitor_script or monitor_url):
        raise HTTPException(status_code=400, detail="monitor mode is incompatible with no_agent")
    if monitor_url and not monitor_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="monitor_url must be an http(s) URL")

    cmd = [_hermes(), "cron", "create"]
    if name:
        cmd.append(f"--name={name}")
    if deliver:
        cmd.append(f"--deliver={deliver}")
    if body.repeat is not None:
        cmd.append(f"--repeat={body.repeat}")
    for skill in skills:
        cmd.append(f"--skill={skill}")
    if script:
        cmd.append(f"--script={script}")
    if workdir:
        cmd.append(f"--workdir={workdir}")
    if model:
        cmd.append(f"--model={model}")
    if provider:
        cmd.append(f"--provider={provider}")
    if body.continuity:
        cmd.append("--continuity")
    if body.no_agent:
        cmd.append("--no-agent")
    if monitor_script:
        cmd.append(f"--monitor-script={monitor_script}")
    if monitor_url:
        cmd.append(f"--monitor-url={monitor_url}")
    # Explicitly terminate option parsing before user-controlled positionals.
    cmd.extend(["--", schedule])
    if prompt:
        cmd.append(prompt)

    result = subprocess.run(
        cmd,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip() or "hermes cron create failed"
        raise HTTPException(status_code=500, detail=detail)


@router.get("/cron")
def get_cron():
    state = to_dict(collect_cron())
    for job in state["jobs"]:
        if run := _manual_runs.get(job["id"]):
            job["manual_run"] = to_dict(run)
    return state


@router.post("/cron")
def create_job(body: CreateCronBody):
    # Trust boundary: creating cron jobs can schedule Hermes to run in arbitrary workdirs.
    # Keep this HUD API bound to trusted localhost-only access.
    _run_create(body)
    return {"status": "ok"}


@router.post("/cron/{job_id}/pause")
def pause_job(job_id: str):
    _run("pause", job_id)
    return {"status": "ok"}


@router.post("/cron/{job_id}/resume")
def resume_job(job_id: str):
    _run("resume", job_id)
    return {"status": "ok"}


@router.post("/cron/{job_id}/run")
def run_job(job_id: str):
    _start_run(job_id)
    return {"status": "ok"}


@router.delete("/cron/{job_id}")
def delete_job(job_id: str):
    _run("remove", job_id)
    return {"status": "ok"}
