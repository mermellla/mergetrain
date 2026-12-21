from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from captain_harness import Sandbox

# The scenarios drive real Git hooks, POSIX signals and file:// remotes.
collect_ignore_glob = ["test_captain_*.py"] if os.name != "posix" else []


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host Git configuration and CI markers out of every scenario."""

    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\n\tname = Captain Test\n\temail = captain@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n"
        "[protocol \"file\"]\n\tallow = always\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Tests run in CI containers; state durability is asserted explicitly.
    monkeypatch.setenv("MERGE_CAPTAIN_STATE", "durable")


@pytest.fixture
def sandbox(tmp_path: Path) -> Callable[..., Sandbox]:
    counter = {"n": 0}

    def make(**kwargs: Any) -> Sandbox:
        counter["n"] += 1
        kwargs.setdefault("name", f"project{counter['n']}")
        return Sandbox(tmp_path / f"sandbox{counter['n']}", **kwargs)

    return make
