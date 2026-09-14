"""Bundled agent-skill discovery, printing, installation, and removal.

The skill ships as package data and is installed as a plain ``SKILL.md`` inside a
per-agent skills directory.  No code is executed and nothing is written outside
the resolved skills root.
"""

import os
import tempfile
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from eds_calendar_sync import __version__

SKILL_NAME = "eds-calendar-sync"
_ENV_SKILLS_DIR = "EDS_CALENDAR_SYNC_SKILLS_DIR"


def default_skills_root() -> Path:
    """The tool-agnostic default skills root (~/.agents/skills)."""
    return Path.home() / ".agents/skills"


@dataclass
class SkillInfo:
    name: str
    version: str
    description: str


class SkillError(Exception):
    """A skills operation failed for a user-correctable reason."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _skill_content() -> str:
    """Read the bundled SKILL.md from package data."""
    return (
        resources.files("eds_calendar_sync")
        .joinpath("skill_data", SKILL_NAME, "SKILL.md")
        .read_text(encoding="utf-8")
    )


def _frontmatter(content: str) -> dict[str, str]:
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    data: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            key, _, value = line.partition(":")
            data[key.strip()] = value.strip().strip('"')
    return data


def list_skills() -> list[SkillInfo]:
    """Return the bundled skills (currently one)."""
    meta = _frontmatter(_skill_content())
    return [
        SkillInfo(
            name=meta.get("name", SKILL_NAME),
            version=__version__,
            description=meta.get("description", ""),
        )
    ]


def skill_content(name: str = SKILL_NAME) -> str:
    """Return the raw SKILL.md for ``name``."""
    if name != SKILL_NAME:
        raise SkillError("unknown_skill", f"no bundled skill named {name!r}")
    return _skill_content()


def skills_root(directory: Path | None = None) -> Path:
    """Resolve the skills root: --dir > EDS_CALENDAR_SYNC_SKILLS_DIR > ~/.agents/skills."""
    if directory is not None:
        return Path(directory).expanduser()
    env = os.environ.get(_ENV_SKILLS_DIR)
    if env:
        return Path(env).expanduser()
    return default_skills_root()


def _dest(root: Path, name: str) -> Path:
    if name != SKILL_NAME:
        raise SkillError("unknown_skill", f"no bundled skill named {name!r}")
    return root / name / "SKILL.md"


def install(
    name: str = SKILL_NAME,
    *,
    directory: Path | None = None,
    force: bool = False,
) -> tuple[Path, bool]:
    """Install the skill; return (path, written).

    Idempotent: an identical existing file is left untouched.  A differing file
    requires ``force``.  Raises SkillError on refusal or OSError on write failure.
    """
    root = skills_root(directory)
    dest = _dest(root, name)
    content = skill_content(name)

    if dest.exists():
        if dest.read_text(encoding="utf-8") == content:
            return dest, False
        if not force:
            raise SkillError(
                "exists",
                f"{dest} already exists with different content; pass --force to overwrite",
            )

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=dest.name + ".", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    return dest, True


def uninstall(
    name: str = SKILL_NAME,
    *,
    directory: Path | None = None,
    force: bool = False,
) -> tuple[Path, bool]:
    """Remove an installed skill; return (path, removed).

    A file that differs from the bundled content is treated as user-edited and
    requires ``force``.  The containing directory is removed only if it becomes
    empty.
    """
    root = skills_root(directory)
    dest = _dest(root, name)
    if not dest.exists():
        return dest, False
    if not force and dest.read_text(encoding="utf-8") != skill_content(name):
        raise SkillError(
            "modified",
            f"{dest} differs from the bundled skill (local edits?); pass --force to remove",
        )
    dest.unlink()
    try:
        dest.parent.rmdir()
    except OSError:
        pass  # Not empty (other files present) — leave the directory.
    return dest, True
