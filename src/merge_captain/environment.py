"""Durable versus ephemeral execution environments.

The engine's queue is a local SQLite file. It survives only as long as the
checkout does, so Merge Captain never assumes persistence it cannot see:

* ``durable``           a person recorded that this checkout persists;
* ``presumed-durable``  no sign of a disposable environment (a workstation);
* ``ephemeral``         a known disposable-environment marker is present.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .ledger import Ledger

# Well-known markers of disposable execution environments.
_EPHEMERAL_ENV = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "CODESPACES",
    "GITPOD_WORKSPACE_ID",
    "CLAUDE_CODE_REMOTE",
    "KUBERNETES_SERVICE_HOST",
)
OVERRIDE_ENV = "MERGE_CAPTAIN_STATE"


def detect(ledger: Ledger) -> dict[str, Any]:
    signals = [name for name in _EPHEMERAL_ENV if os.environ.get(name)]
    if Path("/.dockerenv").exists():
        signals.append("/.dockerenv")
    override = os.environ.get(OVERRIDE_ENV, "").strip().lower()
    marker = ledger.durable_marker()
    # A marker copied into another checkout does not prove that checkout persists.
    marker_valid = bool(marker) and marker.get("path") == str(ledger.state_dir)  # type: ignore[union-attr]

    if override == "ephemeral":
        durability, basis = "ephemeral", f"{OVERRIDE_ENV}=ephemeral"
    elif marker_valid:
        durability, basis = "durable", f"marked durable by {marker.get('by') or 'operator'}"  # type: ignore[union-attr]
    elif override == "durable":
        durability, basis = "durable", f"{OVERRIDE_ENV}=durable"
    elif signals:
        durability, basis = "ephemeral", "disposable-environment marker(s) present"
    else:
        durability, basis = "presumed-durable", "no disposable-environment marker found"
    return {
        "durability": durability,
        "basis": basis,
        "signals": signals,
        "state_dir": str(ledger.state_dir),
        "note": (
            "Queue state in this checkout is not expected to outlive the session. "
            "Git refs and the remote remain the source of truth; use `export` to carry "
            "handoffs and approvals forward."
            if durability == "ephemeral"
            else ""
        ),
    }
