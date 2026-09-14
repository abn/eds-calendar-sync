"""
Tests for the bundled agent-skill helpers and the `skills` subcommand.

Default root is ~/.agents/skills; --dir and EDS_CALENDAR_SYNC_SKILLS_DIR override.
"""

import json

import pytest
from typer.testing import CliRunner

from eds_calendar_sync import skills
from eds_calendar_sync.cli import app
from eds_calendar_sync.exit_codes import ExitCode

runner = CliRunner()


def test_list_skills_has_name_and_description():
    items = skills.list_skills()
    assert [s.name for s in items] == [skills.SKILL_NAME]
    assert items[0].description
    assert items[0].version == skills.__version__


def test_skill_content_has_frontmatter():
    content = skills.skill_content()
    assert content.startswith("---\n")
    assert f"name: {skills.SKILL_NAME}" in content


def test_skills_root_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("EDS_CALENDAR_SYNC_SKILLS_DIR", str(tmp_path / "env"))
    assert skills.skills_root() == tmp_path / "env"
    assert skills.skills_root(tmp_path / "explicit") == tmp_path / "explicit"

    monkeypatch.delenv("EDS_CALENDAR_SYNC_SKILLS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert skills.skills_root() == tmp_path / "home" / ".agents" / "skills"


def test_install_is_idempotent(tmp_path):
    dest, written = skills.install(directory=tmp_path)
    assert written is True
    assert dest == tmp_path / skills.SKILL_NAME / "SKILL.md"
    assert dest.read_text() == skills.skill_content()

    dest2, written2 = skills.install(directory=tmp_path)
    assert written2 is False
    assert dest2 == dest


def test_install_refuses_overwrite_without_force(tmp_path):
    skills.install(directory=tmp_path)
    dest = tmp_path / skills.SKILL_NAME / "SKILL.md"
    dest.write_text("locally edited")

    with pytest.raises(skills.SkillError) as exc:
        skills.install(directory=tmp_path)
    assert exc.value.code == "exists"

    _, written = skills.install(directory=tmp_path, force=True)
    assert written is True
    assert dest.read_text() == skills.skill_content()


def test_uninstall_removes_and_refuses_edits(tmp_path):
    skills.install(directory=tmp_path)
    _, removed = skills.uninstall(directory=tmp_path)
    assert removed is True
    assert not (tmp_path / skills.SKILL_NAME).exists()

    # Nothing to remove now.
    _, removed_again = skills.uninstall(directory=tmp_path)
    assert removed_again is False

    # Edited file is protected unless forced.
    skills.install(directory=tmp_path)
    dest = tmp_path / skills.SKILL_NAME / "SKILL.md"
    dest.write_text("hand written")
    with pytest.raises(skills.SkillError) as exc:
        skills.uninstall(directory=tmp_path)
    assert exc.value.code == "modified"
    _, removed_forced = skills.uninstall(directory=tmp_path, force=True)
    assert removed_forced is True


def test_cli_print_emits_raw_markdown():
    result = runner.invoke(app, ["skills", "print"])
    assert result.exit_code == 0
    assert result.stdout.startswith("---\n")
    assert f"name: {skills.SKILL_NAME}" in result.stdout


def test_cli_list_json():
    result = runner.invoke(app, ["--output", "json", "skills", "list"])
    assert result.exit_code == 0
    doc = json.loads(result.stdout)
    assert doc["command"] == "skills"
    assert doc["data"]["skills"][0]["name"] == skills.SKILL_NAME


def test_cli_install_and_uninstall_json(tmp_path):
    install = runner.invoke(app, ["--output", "json", "skills", "install", "--dir", str(tmp_path)])
    assert install.exit_code == 0, install.stderr
    doc = json.loads(install.stdout)
    assert doc["data"]["written"] is True
    assert (tmp_path / skills.SKILL_NAME / "SKILL.md").exists()

    uninstall = runner.invoke(
        app, ["--output", "json", "skills", "uninstall", "--dir", str(tmp_path)]
    )
    assert uninstall.exit_code == 0
    assert json.loads(uninstall.stdout)["data"]["removed"] is True


def test_cli_install_refuses_without_force(tmp_path):
    runner.invoke(app, ["skills", "install", "--dir", str(tmp_path)])
    dest = tmp_path / skills.SKILL_NAME / "SKILL.md"
    dest.write_text("edited")

    result = runner.invoke(app, ["--output", "json", "skills", "install", "--dir", str(tmp_path)])
    assert result.exit_code == int(ExitCode.USAGE)
    assert json.loads(result.stdout)["error"]["code"] == "exists"
