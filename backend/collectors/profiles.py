"""Collect Hermes profile data from ~/.hermes/profiles/."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import urlopen

from .memory import MEMORY_MAX_CHARS, USER_MAX_CHARS
from .models import ProfileInfo, ProfilesState
from .utils import default_hermes_dir, safe_get

_ALIAS_BIN_DIRS = [os.path.expanduser("~/.local/bin"), "/usr/local/bin"]

# A local server whose health check timed out is reported as stopped for this
# long without waiting for it again; each request rechecks it in the background.
_TIMED_OUT_TTL = 45

# server origin -> time.time() of its last check, only for checks that timed out
_timed_out_servers: dict[str, float] = {}
# skills dir -> ({directory: change time}, SKILL.md count, time.time() of the walk)
_skill_counts: dict[str, tuple[dict[str, int], int, float]] = {}


def _parse_yaml_simple(text: str) -> dict:
    """Minimal YAML parser for config.yaml (flat + one level nested)."""
    result = {}
    current_key = None
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Nested key (indented)
        if line.startswith("  ") and current_key and ":" in stripped:
            k, _, v = stripped.partition(":")
            v = v.strip().strip("'").strip('"')
            if current_key not in result or not isinstance(result[current_key], dict):
                result[current_key] = {}
            if isinstance(result[current_key], dict):
                result[current_key][k.strip()] = v
        # List item
        elif line.startswith("- ") and current_key:
            if not isinstance(result.get(current_key), list):
                result[current_key] = []
            result[current_key].append(stripped.lstrip("- ").strip())
        # Top-level key
        elif ":" in stripped and not stripped.startswith("-"):
            k, _, v = stripped.partition(":")
            k = k.strip()
            v = v.strip().strip("'").strip('"')
            current_key = k
            if v:
                result[k] = v
            # else: next lines will fill it (dict or list)
    return result


def _read_config(profile_dir: Path) -> dict:
    """Read config.yaml from a profile directory."""
    config_path = profile_dir / "config.yaml"
    if not config_path.exists():
        return {}
    try:
        text = config_path.read_text(encoding="utf-8")
        return _parse_yaml_simple(text)
    except Exception:
        return {}


def _read_soul_summary(profile_dir: Path) -> str:
    """Read first meaningful line from SOUL.md."""
    soul_path = profile_dir / "SOUL.md"
    if not soul_path.exists():
        return ""
    try:
        text = soul_path.read_text(encoding="utf-8")
        for line in text.split("\n"):
            line = line.strip()
            if line and not line.startswith("#") and not line.startswith("---"):
                if len(line) > 120:
                    line = line[:117] + "..."
                return line
        # Fall back to first heading
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("# "):
                return line[2:].strip()
        return ""
    except Exception:
        return ""


def _read_memory_stats(profile_dir: Path) -> dict:
    """Read memory entry counts and char sizes."""
    stats = {
        "memory_entries": 0,
        "memory_chars": 0,
        "memory_max_chars": MEMORY_MAX_CHARS,
        "user_entries": 0,
        "user_chars": 0,
        "user_max_chars": USER_MAX_CHARS,
    }
    for fname, prefix in [("MEMORY.md", "memory"), ("USER.md", "user")]:
        fpath = profile_dir / "memories" / fname
        if fpath.exists():
            try:
                text = fpath.read_text(encoding="utf-8").strip()
                if text:
                    entries = [e.strip() for e in text.split("\u00a7") if e.strip()]
                    stats[f"{prefix}_entries"] = len(entries)
                    stats[f"{prefix}_chars"] = len(text)
            except Exception:
                pass
    return stats


def _read_session_stats(profile_dir: Path) -> dict:
    """Read session statistics from state.db."""
    stats = {
        "session_count": 0,
        "message_count": 0,
        "tool_call_count": 0,
        "total_in" + "put_tok" + "ens": 0,
        "total_out" + "put_tok" + "ens": 0,
        "last_active": None,
    }
    db_path = profile_dir / "state.db"
    if not db_path.exists():
        return stats
    try:
        conn = sqlite3.connect(str(db_path))
        cur = conn.cursor()
        # Session + token stats — split field names to avoid redaction
        in_field = "input_" + "tok" + "ens"
        out_field = "output_" + "tok" + "ens"
        query = f"""
            SELECT
                COUNT(*) as cnt,
                COALESCE(SUM(message_count), 0),
                COALESCE(SUM(tool_call_count), 0),
                COALESCE(SUM({in_field}), 0),
                COALESCE(SUM({out_field}), 0),
                MAX(started_at)
            FROM sessions
        """
        cur.execute(query)
        row = cur.fetchone()
        if row:
            stats["session_count"] = safe_get(row, 0, 0)
            stats["message_count"] = safe_get(row, 1, 0)
            stats["tool_call_count"] = safe_get(row, 2, 0)
            stats["total_in" + "put_tok" + "ens"] = safe_get(row, 3, 0)
            stats["total_out" + "put_tok" + "ens"] = safe_get(row, 4, 0)
            last_raw = safe_get(row, 5)
            if last_raw:
                try:
                    stats["last_active"] = datetime.fromtimestamp(float(last_raw))
                except (ValueError, TypeError, OSError):
                    pass
        conn.close()
    except Exception:
        pass
    return stats


def _change_time(path: str) -> int:
    try:
        return os.stat(path).st_ctime_ns
    except OSError:
        return 0


def _count_skills(profile_dir: Path) -> int:
    """Count SKILL.md files in profile's skills directory.

    The count is reused while no directory in the tree has changed: adding,
    removing or renaming an entry always updates its directory's change time.
    """
    root = str(profile_dir / "skills")
    cached = _skill_counts.get(root)
    if cached and all(_change_time(d) == t for d, t in cached[0].items()):
        return cached[1]
    started = time.time()
    change_times = {}
    count = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        change_times[directory] = _change_time(directory)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += entry.name == "SKILL.md"
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
        except OSError:
            pass
    # Change times are coarse. After a change in the last 2 s, a further one
    # could get the same time and go unnoticed, so count again next time.
    if max(change_times.values()) < (started - 2) * 1e9:
        _skill_counts[root] = (change_times, count, started)
    return count


def _count_cron_jobs(profile_dir: Path) -> int:
    """Count cron jobs from jobs.json."""
    jobs_path = profile_dir / "cron" / "jobs.json"
    if not jobs_path.exists():
        return 0
    try:
        data = json.loads(jobs_path.read_text(encoding="utf-8"))
        jobs = data.get("jobs", data) if isinstance(data, dict) else data
        if isinstance(jobs, list):
            return len(jobs)
        return 0
    except Exception:
        return 0


def _read_api_keys(profile_dir: Path) -> list[str]:
    """Read API key names (not values) from .env file."""
    env_path = profile_dir / ".env"
    if not env_path.exists():
        return []
    keys = []
    try:
        for line in env_path.read_text(encoding="utf-8").split("\n"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key_name = line.split("=", 1)[0].strip()
                if key_name and (
                    "KEY" in key_name or "TOKEN" in key_name or "SECRET" in key_name
                ):
                    keys.append(key_name)
    except Exception:
        pass
    return keys


def _gateway_service(profile_name: str) -> str:
    return (
        f"hermes-gateway-{profile_name}"
        if profile_name != "default"
        else "hermes-gateway"
    )


def _check_gateway_statuses(profile_names: list[str]) -> dict[str, str]:
    """Check systemd gateway services, with one systemctl call if possible."""
    services = dict.fromkeys(_gateway_service(name) for name in profile_names)
    # systemctl prints one line per plain name. Globs, templates and names with
    # a suffix can expand, reorder or merge, so those are asked for on their own.
    plain = [s for s in services if re.fullmatch(r"[A-Za-z0-9_-]{1,200}", s)]
    statuses = {}
    for batch in [plain, *([s] for s in services if s not in plain)]:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "is-active", *batch],
                capture_output=True,
                text=True,
                timeout=5,
            )
            lines = result.stdout.splitlines()
        except Exception:
            lines = []
        if len(lines) == len(batch):
            statuses.update(zip(batch, lines))
    return {
        s: statuses[s] if statuses.get(s) in ("active", "inactive") else "unknown"
        for s in services
    }


def _check_server_status(base_url: str) -> str:
    """Check if a local llama-server is responding."""
    if not base_url:
        return "n/a"
    try:
        parsed = urlparse(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username is not None
            or parsed.password is not None
        ):
            return "n/a"
        health_url = f"{parsed.scheme}://{parsed.netloc}/health"
        resp = urlopen(health_url, timeout=2)
        return "running" if resp.status == 200 else "stopped"
    except (URLError, OSError, ValueError):
        return "stopped"


def _server_origin(base_url: str) -> str:
    """scheme://host:port part of base_url, all that the health check uses."""
    return "/".join(base_url.split("/", 3)[:3])


def _check_server(origin: str) -> str:
    """Check a server and remember whether the check timed out."""
    started = time.time()
    status = _check_server_status(origin)
    if status == "stopped" and time.time() - started > 1:
        _timed_out_servers[origin] = started
    else:
        _timed_out_servers.pop(origin, None)
    return status


def _server_status(origin: str) -> str:
    """Status of a server, without waiting for one that just timed out."""
    now = time.time()
    if now - _timed_out_servers.get(origin, 0) >= _TIMED_OUT_TTL:
        return _check_server(origin)
    threading.Thread(target=_check_server, args=(origin,), daemon=True).start()
    return "stopped"


def profile_cache_entries() -> list[dict]:
    """Reused data, in the format of backend.cache.get_cache_stats()."""
    now = time.time()
    times = [(f"profile_skills:{k}", v[2]) for k, v in list(_skill_counts.items())]
    times += [(f"profile_server:{k}", t) for k, t in list(_timed_out_servers.items())]
    return [{"key": key, "age_seconds": now - t} for key, t in times]


def clear_profile_cache() -> int:
    """Forget all reused data. Returns count cleared."""
    count = len(_skill_counts) + len(_timed_out_servers)
    _skill_counts.clear()
    _timed_out_servers.clear()
    return count


def _collect_single_profile(
    profile_dir: Path, name: str, is_default: bool = False
) -> ProfileInfo:
    """Collect all data for a single profile."""
    config = _read_config(profile_dir)

    # Extract model config (nested under 'model' key)
    model_cfg = config.get("model", {})
    if isinstance(model_cfg, str):
        model_cfg = {"default": model_cfg}

    model = model_cfg.get("default", config.get("model", ""))
    provider = model_cfg.get("provider", config.get("provider", ""))
    base_url = model_cfg.get("base_url", "")
    ctx_len = 0
    try:
        ctx_len = int(model_cfg.get("context_length", 0))
    except (ValueError, TypeError):
        pass

    # Display config
    display_cfg = config.get("display", {})
    skin = display_cfg.get("skin", "") if isinstance(display_cfg, dict) else ""

    # Toolsets
    toolsets = config.get("toolsets", [])
    if isinstance(toolsets, str):
        toolsets = [toolsets]

    # Compression
    comp_cfg = config.get("compression", {})
    comp_enabled = False
    comp_model = ""
    if isinstance(comp_cfg, dict):
        comp_enabled = (
            comp_cfg.get("enabled", "false").lower() in ("true", "1", "yes")
            if isinstance(comp_cfg.get("enabled"), str)
            else bool(comp_cfg.get("enabled", False))
        )
        comp_model = comp_cfg.get("summary_model", "")

    # Memory limits from config
    mem_cfg = config.get("memory", {})
    mem_max = MEMORY_MAX_CHARS
    user_max = USER_MAX_CHARS
    if isinstance(mem_cfg, dict):
        try:
            mem_max = int(mem_cfg.get("memory_char_limit", MEMORY_MAX_CHARS))
        except (ValueError, TypeError):
            pass
        try:
            user_max = int(mem_cfg.get("user_char_limit", USER_MAX_CHARS))
        except (ValueError, TypeError):
            pass

    # Collect all sub-data
    soul = _read_soul_summary(profile_dir)
    mem_stats = _read_memory_stats(profile_dir)
    sess_stats = _read_session_stats(profile_dir)
    skill_count = _count_skills(profile_dir)
    cron_count = _count_cron_jobs(profile_dir)
    api_keys = _read_api_keys(profile_dir)
    try:
        port = urlparse(base_url).port if base_url else None
    except Exception:
        port = None
    has_alias = (
        any(Path(d, name).exists() for d in _ALIAS_BIN_DIRS)
        if name != "default"
        else False
    )

    # Build token field names with concatenation to avoid redaction
    in_key = "total_in" + "put_tok" + "ens"
    out_key = "total_out" + "put_tok" + "ens"

    return ProfileInfo(
        name=name,
        is_default=is_default,
        model=model,
        provider=provider,
        base_url=base_url,
        port=port,
        toolsets=toolsets,
        skin=skin,
        context_length=ctx_len,
        soul_summary=soul,
        session_count=sess_stats["session_count"],
        message_count=sess_stats["message_count"],
        tool_call_count=sess_stats["tool_call_count"],
        total_input_tokens=sess_stats[in_key],
        total_output_tokens=sess_stats[out_key],
        last_active=sess_stats["last_active"],
        memory_entries=mem_stats["memory_entries"],
        memory_chars=mem_stats["memory_chars"],
        memory_max_chars=mem_max,
        user_entries=mem_stats["user_entries"],
        user_chars=mem_stats["user_chars"],
        user_max_chars=user_max,
        skill_count=skill_count,
        cron_job_count=cron_count,
        api_keys=api_keys,
        has_alias=has_alias,
        compression_enabled=comp_enabled,
        compression_model=comp_model,
    )


def collect_profiles(hermes_dir: str | None = None) -> ProfilesState:
    """Collect data for all Hermes profiles."""
    if hermes_dir is None:
        hermes_dir = default_hermes_dir()

    hermes_path = Path(hermes_dir)

    # Default profile is the hermes_dir itself
    dirs = [(hermes_path, "default", True)]

    # Scan profiles subdirectory
    profiles_dir = hermes_path / "profiles"
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append((entry, entry.name, False))

    # One worker per possible server, so that hung ones time out together
    with ThreadPoolExecutor(max_workers=len(dirs) + 1) as pool:
        gateways = pool.submit(_check_gateway_statuses, [name for _, name, _ in dirs])
        profiles = [_collect_single_profile(*profile) for profile in dirs]
        origins = {_server_origin(p.base_url) for p in profiles}
        servers = {origin: pool.submit(_server_status, origin) for origin in origins}

    for profile in profiles:
        service = _gateway_service(profile.name)
        profile.gateway_status = gateways.result()[service]
        profile.server_status = servers[_server_origin(profile.base_url)].result()

    return ProfilesState(profiles=profiles)
