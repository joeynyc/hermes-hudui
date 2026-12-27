"""Tests for finding skills and noticing changes to them."""

import os
from pathlib import Path

import pytest

from backend.cache import clear_cache
from backend.collectors.skills import collect_skills

OLD = 1_700_000_000


def _add_skill(folder: Path, description: str = "old") -> Path:
    folder.mkdir(parents=True)
    skill_md = folder / "SKILL.md"
    skill_md.write_text(f"---\nname: {folder.name}\ndescription: {description}\n---\n")
    return skill_md


def _set_old(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        os.utime(path, (OLD, OLD), follow_symlinks=False)


@pytest.fixture
def home(tmp_path):
    clear_cache()
    _add_skill(tmp_path / "skills/dev/one")
    _add_skill(tmp_path / "skills/dev/two")
    yield tmp_path
    clear_cache()


def _names(home: Path) -> list[str]:
    return sorted(skill.name for skill in collect_skills(str(home)).skills)


@pytest.mark.parametrize("name", [".venv", "venv", "node_modules", ".git"])
def test_dependency_folders_are_not_searched(home, monkeypatch, name):
    package = home / "skills/dev/one" / name / "package"
    package.mkdir(parents=True)
    (package / "index.js").touch()
    searched = []
    scandir = os.scandir

    def recording_scandir(path="."):
        searched.append(str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", recording_scandir)

    assert _names(home) == ["one", "two"]
    assert _names(home) == ["one", "two"]  # checking the cache must not search it either
    assert searched
    assert not [path for path in searched if name in Path(path).parts]


def test_skills_inside_dependencies_are_not_listed(home):
    _add_skill(home / "skills/dev/one/node_modules/package/skill")
    assert _names(home) == ["one", "two"]


def test_hidden_and_nested_skills_are_still_listed(home):
    _add_skill(home / "skills/.archive/archived")
    _add_skill(home / "skills/dev/one/references/nested")
    _add_skill(home / "skills/plain")
    assert _names(home) == ["archived", "nested", "one", "plain", "two"]


def test_links_and_unreadable_folders(home, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    _add_skill(outside / "linked")
    (home / "skills/link").symlink_to(outside)
    (home / "skills/dev/broken").mkdir()
    (home / "skills/dev/broken/SKILL.md").symlink_to(outside / "missing")
    locked = _add_skill(home / "skills/locked/secret").parent.parent
    locked.chmod(0)
    try:
        # root can read the folder anyway
        expected = ["one", "two"] if not os.access(locked, os.R_OK) else ["one", "secret", "two"]
        assert _names(home) == expected
    finally:
        locked.chmod(0o755)


def _edit(skills: Path) -> None:
    (skills / "dev/one/SKILL.md").write_text("---\nname: edited\n---\n")


def _delete(skills: Path) -> None:
    (skills / "dev/one/SKILL.md").unlink()


def _rename(skills: Path) -> None:
    (skills / "dev").rename(skills / "ops")


def _add(skills: Path) -> None:
    _add_skill(skills / "dev/three")


def _add_with_old_times(skills: Path) -> None:
    """Like unpacking an archive, which keeps the times of its files."""
    _add_skill(skills / "new/three")
    _set_old(skills / "new")


@pytest.mark.parametrize("change", [_edit, _delete, _rename, _add, _add_with_old_times])
def test_cached_skills_notice_a_change(home, change):
    skills = home / "skills"
    _set_old(skills)
    before = collect_skills(str(home))
    assert collect_skills(str(home)) is before  # cached

    change(skills)

    after = collect_skills(str(home))
    assert after is not before
    clear_cache()
    assert after == collect_skills(str(home))
