"""Install the portable skill where Claude Code and Codex discover skills.

Both agents read the same ``SKILL.md`` format, so one source directory is
copied unchanged: ``.claude/skills/merge-captain`` for Claude Code and
``.agents/skills/merge-captain`` for Codex (project scope), or the same paths
under the home directory (user scope).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .errors import CaptainError

SKILL_NAME = "merge-captain"
_AGENT_DIRS = {"claude": ".claude", "codex": ".agents"}


def skill_source() -> Path:
    packaged = Path(__file__).resolve().parent / "_skill"
    if (packaged / "SKILL.md").is_file():
        return packaged
    checkout = Path(__file__).resolve().parents[2] / "skills" / SKILL_NAME
    if (checkout / "SKILL.md").is_file():
        return checkout
    raise CaptainError("skill_missing", "the packaged Merge Captain skill was not found")


def install(*, agent: str, scope: str, repo: Path, force: bool) -> dict[str, Any]:
    source = skill_source()
    base = Path.home() if scope == "user" else repo
    agents = list(_AGENT_DIRS) if agent == "both" else [agent]
    installed: list[str] = []
    skipped: list[str] = []
    for name in agents:
        destination = base / _AGENT_DIRS[name] / "skills" / SKILL_NAME
        if destination.exists():
            if not force:
                skipped.append(str(destination))
                continue
            shutil.rmtree(destination)
        shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__"))
        installed.append(str(destination))
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "skill_install",
        "result": "installed" if installed else "unchanged",
        "installed": installed,
        "skipped_existing": skipped,
        "invoke": {"claude": "/merge-captain plan", "codex": "$merge-captain plan"},
    }
