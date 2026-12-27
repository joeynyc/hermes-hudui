import os
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

from backend.collectors import projects
from backend.collectors.projects import collect_projects


def test_collect_projects_prefers_agent_db(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "projects.db")
    conn.executescript(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            description TEXT,
            board_slug TEXT,
            primary_path TEXT,
            created_at INTEGER NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE project_folders (
            project_id TEXT NOT NULL,
            path TEXT NOT NULL,
            label TEXT,
            is_primary INTEGER NOT NULL DEFAULT 0,
            added_at INTEGER NOT NULL,
            PRIMARY KEY (project_id, path)
        );
        """
    )
    conn.execute(
        """INSERT INTO projects
           (id, slug, name, description, board_slug, primary_path, created_at, archived)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ("p_1", "hud", "Hermes HUD", "operator monitor", "ops", "/tmp/hud", 1_700_000_000, 0),
    )
    conn.execute(
        "INSERT INTO project_folders VALUES (?, ?, ?, ?, ?)",
        ("p_1", "/tmp/hud", "app", 1, 1_700_000_000),
    )
    conn.execute(
        """INSERT INTO projects
           (id, slug, name, description, board_slug, primary_path, created_at, archived)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ("p_old", "archived", "Old", None, None, None, 1, 1),
    )
    conn.commit()
    conn.close()

    folders = tmp_path / "projects"
    folders.mkdir()
    (folders / "ignored-folder").mkdir()

    state = collect_projects(projects_dir=str(folders), hermes_dir=str(tmp_path))
    assert [p.name for p in state.projects] == ["Hermes HUD"]
    project = state.projects[0]
    assert project.slug == "hud"
    assert project.source == "agent"
    assert project.board_slug == "ops"
    assert project.folder_count == 1
    assert project.description == "operator monitor"


def test_collect_projects_falls_back_to_folder_scan(tmp_path: Path) -> None:
    folders = tmp_path / "projects"
    folders.mkdir()
    (folders / "alpha").mkdir()
    (folders / "alpha" / "README.md").write_text("hi")

    state = collect_projects(projects_dir=str(folders), hermes_dir=str(tmp_path))
    assert [p.name for p in state.projects] == ["alpha"]
    assert state.projects[0].source == "folder"
    assert state.projects[0].has_readme is True


def _git(repo: Path, *args: str) -> str:
    identity = {f"GIT_{role}_{key}": "test" for role in ("AUTHOR", "COMMITTER") for key in ("NAME", "EMAIL")}
    env = {**os.environ, **identity, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _repo_with_commits(path: Path, count: int) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    for number in range(count):
        _git(path, "commit", "-q", "--allow-empty", "-m", f"commit | {number}")
    return path


@pytest.fixture
def git_commands(monkeypatch) -> list[str]:
    """Git commands run by the collector."""
    commands: list[str] = []
    run_git = projects._run_git

    def record(repo_path, args):
        commands.append(" ".join(args))
        return run_git(repo_path, args)

    monkeypatch.setattr(projects, "_run_git", record)
    return commands


def _collect_one(folders: Path) -> projects.ProjectInfo:
    [project] = collect_projects(str(folders), hermes_dir=str(folders)).projects
    return project


def test_the_whole_history_is_counted_only_once(tmp_path: Path, git_commands) -> None:
    repo = _repo_with_commits(tmp_path / "repo", 3)
    first = _collect_one(tmp_path)
    assert first.total_commits == 3

    git_commands.clear()
    (repo / "new.py").write_text("")
    _git(repo, "checkout", "-q", "-b", "other")
    second = _collect_one(tmp_path)
    assert not [command for command in git_commands if command.startswith("rev-list")]
    # Everything that can change without a commit is still current
    assert (second.total_commits, second.dirty_files, second.branch) == (3, 1, "other")

    _git(repo, "commit", "-q", "--allow-empty", "-m", "fourth")
    assert _collect_one(tmp_path).total_commits == 4
    _git(repo, "reset", "-q", "--hard", "HEAD~2")
    assert _collect_one(tmp_path).total_commits == 2
    _git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", "amended")
    assert _collect_one(tmp_path).total_commits == 2
    assert not [command for command in git_commands if command.startswith("rev-list --count")]

    # The last counted commit is gone
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-q", "-D", "other")
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    _git(repo, "prune", "--expire=now")
    assert _collect_one(tmp_path).total_commits == 3


def test_commit_count_follows_history_that_changes_without_a_commit(tmp_path: Path) -> None:
    origin = _repo_with_commits(tmp_path / "origin", 5)
    folders = tmp_path / "projects"
    folders.mkdir()
    _git(tmp_path, "clone", "-q", "--depth", "2", origin.as_uri(), str(folders / "clone"))
    clone = folders / "clone"
    assert _collect_one(folders).total_commits == 2

    _git(clone, "fetch", "-q", "--unshallow")
    assert _collect_one(folders).total_commits == 5

    _git(clone, "replace", "--graft", "HEAD~1")
    assert _collect_one(folders).total_commits == 2

    _git(clone, "replace", "-d", _git(clone, "rev-parse", "HEAD~1"))
    assert _collect_one(folders).total_commits == 5


def test_a_failed_commit_count_is_tried_again(tmp_path: Path, monkeypatch) -> None:
    _repo_with_commits(tmp_path / "repo", 2)
    run_git = projects._run_git
    with monkeypatch.context() as patch:
        patch.setattr(
            projects, "_run_git",
            lambda path, args: "" if args[0] == "rev-list" else run_git(path, args),
        )
        assert _collect_one(tmp_path).total_commits == 0

    assert _collect_one(tmp_path).total_commits == 2


def test_a_hanging_repository_does_not_hold_up_the_next(tmp_path: Path, monkeypatch) -> None:
    for name in ("a-hanging", "b-fine"):
        (tmp_path / name / ".git").mkdir(parents=True)
    fine_was_read = threading.Event()
    order: list[bool] = []

    def run_git(repo_path, args):
        if repo_path.endswith("b-fine"):
            fine_was_read.set()
        elif not order:
            order.append(fine_was_read.wait(timeout=10))
        return ""

    monkeypatch.setattr(projects, "_run_git", run_git)
    state = collect_projects(str(tmp_path), hermes_dir=str(tmp_path))

    assert order == [True]
    assert [project.name for project in state.projects] == ["a-hanging", "b-fine"]
