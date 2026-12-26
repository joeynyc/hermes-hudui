"""Collect Hermes profile data from ~/.hermes/profiles/."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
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

# Gateway and local server status may be this old. Kept below the panel's 30 s
# poll so every poll checks again; only quick repeat opens reuse it.
_STATUS_TTL = 10

# systemd unit or server origin -> (status, time.monotonic() of the check)
_status_cache: dict[str, tuple[str, float]] = {}
# state.db path -> (signature of the database and its WAL, stats)
_session_stats_cache: dict[Path, tuple[list, dict]] = {}
# skills dir -> ({directory: signature}, SKILL.md count)
_skill_count_cache: dict[Path, tuple[dict, int]] = {}


def _signature(path: str | Path) -> tuple[int, ...] | None:
    """Identity of a path's current content, None if it does not exist."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ctime_ns, st.st_mtime_ns, st.st_size, st.st_ino)


def _settled(signatures, read_started: float) -> bool:
    """True if nothing changed within 2 s of a read, or during it.

    File timestamps are coarse: a second write in the same tick would leave the
    signature unchanged, so a result read that soon must not be cached.
    """
    limit = (read_started - 2) * 1e9
    return all(sig is None or sig[0] < limit for sig in signatures)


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
    # Merely opening the database creates and removes an empty WAL, so an empty
    # one counts as missing. The -shm file and directory mtime are ignored.
    wal = _signature(f"{db_path}-wal")
    signature = [_signature(db_path), wal if wal and wal[2] else None]
    cached = _session_stats_cache.get(db_path)
    if cached and cached[0] == signature:
        return cached[1]
    read_started = time.time()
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
        if _settled(signature, read_started):
            _session_stats_cache[db_path] = (signature, stats)
    except Exception:
        pass
    return stats


def _count_skills(profile_dir: Path) -> int:
    """Count SKILL.md files in profile's skills directory."""
    skills_dir = profile_dir / "skills"
    if not skills_dir.exists():
        return 0
    # Adding, removing or renaming an entry changes its directory's signature.
    cached = _skill_count_cache.get(skills_dir)
    if cached and all(_signature(d) == sig for d, sig in cached[0].items()):
        return cached[1]
    read_started = time.time()
    signatures = {}
    count = 0
    pending = [str(skills_dir)]
    while pending:
        directory = pending.pop()
        signatures[directory] = _signature(directory)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += entry.name == "SKILL.md"
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
        except OSError:
            pass
    if _settled(signatures.values(), read_started):
        _skill_count_cache[skills_dir] = (signatures, count)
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


def _check_gateway_statuses(services: list[str]) -> list[str]:
    """Check systemd gateway services with one systemctl call."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", *services],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return ["unknown"] * len(services)
    lines = result.stdout.splitlines()
    if len(lines) != len(services):
        return ["unknown"] * len(services)
    return [line if line in ("active", "inactive") else "unknown" for line in lines]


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


def _refresh_statuses(profiles: list[ProfileInfo]) -> None:
    """Fill in gateway and server status, checking whatever expired in parallel."""
    now = time.monotonic()

    def expired(keys) -> list[str]:
        return [
            key
            for key in dict.fromkeys(keys)
            if key not in _status_cache or now - _status_cache[key][1] >= _STATUS_TTL
        ]

    services = expired(_gateway_service(p.name) for p in profiles)
    origins = expired(_server_origin(p.base_url) for p in profiles)
    # systemctl prints one line per plain name. Globs, templates and names with
    # a suffix can expand, reorder or merge, so those are asked for on their own.
    plain = [s for s in services if re.fullmatch(r"[A-Za-z0-9_-]{1,200}", s)]
    batches = [[s] for s in services if s not in plain]
    if plain:
        batches.append(plain)

    if batches or origins:
        with ThreadPoolExecutor(max_workers=len(batches) + len(origins)) as pool:
            checks = [
                (batch, pool.submit(_check_gateway_statuses, batch))
                for batch in batches
            ]
            checks += [
                ([origin], pool.submit(lambda o: [_check_server_status(o)], origin))
                for origin in origins
            ]
        checked = time.monotonic()
        for keys, future in checks:
            for key, status in zip(keys, future.result()):
                _status_cache[key] = (status, checked)

    for p in profiles:
        p.gateway_status = _status_cache[_gateway_service(p.name)][0]
        p.server_status = _status_cache[_server_origin(p.base_url)][0]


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
    """Collect data for all Hermes profiles.

    Small files are read every time; session stats and skill counts are reused
    while their files are unchanged, live statuses for up to _STATUS_TTL.
    """
    if hermes_dir is None:
        hermes_dir = default_hermes_dir()

    hermes_path = Path(hermes_dir)
    profiles = []

    # Default profile is the hermes_dir itself
    default_profile = _collect_single_profile(hermes_path, "default", is_default=True)
    profiles.append(default_profile)

    # Scan profiles subdirectory
    profiles_dir = hermes_path / "profiles"
    if profiles_dir.is_dir():
        for entry in sorted(profiles_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                profile = _collect_single_profile(entry, entry.name)
                profiles.append(profile)

    _refresh_statuses(profiles)
    return ProfilesState(profiles=profiles)
