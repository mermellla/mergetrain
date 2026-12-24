"""Append-only evidence ledger kept inside the Git common directory.

The ledger holds what Git and the engine do not: handoffs, recorded approvals,
annotations and submission receipts. It lives under ``<git-common-dir>/
merge-captain/`` so every linked worktree shares it, it is never tracked, and a
candidate branch cannot ship a replacement.

It is evidence and workflow state, **not** an authorization boundary: anyone
who can write the repository directory can write it. Credentials and remote
branch protection enforce who may publish.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from .errors import CaptainError

STATE_DIRNAME = "merge-captain"
LEDGER_NAME = "ledger.jsonl"
DURABLE_MARKER = "durable.json"

EVENT_TYPES = frozenset(
    {
        "handoff",
        "approval",
        "revocation",
        "annotation",
        "submission_intent",
        "submission_receipt",
        "submission_cancelled",
        "publication_observed",
        "publication_handoff",
    }
)
APPROVAL_SCOPES = ("queue", "validate", "publish", "release", "policy-change")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _well_formed(event: Any) -> bool:
    return (
        isinstance(event, dict)
        and isinstance(event.get("id"), str)
        and isinstance(event.get("ts"), str)
        and isinstance(event.get("data"), dict)
        and event.get("type") in EVENT_TYPES
    )


class Ledger:
    def __init__(self, common_dir: Path) -> None:
        self.state_dir = common_dir / STATE_DIRNAME
        self.path = self.state_dir / LEDGER_NAME
        self.skipped_lines = 0

    def exists(self) -> bool:
        return self.path.is_file()

    def append(self, event_type: str, data: dict[str, Any], *, actor: str = "") -> dict[str, Any]:
        if event_type not in EVENT_TYPES:
            raise CaptainError("ledger_error", f"unknown ledger event type {event_type!r}")
        event = {
            "schema_version": SCHEMA_VERSION,
            "id": uuid.uuid4().hex,
            "ts": utc_now(),
            "type": event_type,
            "actor": actor,
            "data": data,
        }
        self._write_line(event)
        return event

    def import_event(self, event: dict[str, Any]) -> bool:
        """Append an exported event unless its id is already present."""

        if not _well_formed(event):
            return False
        if any(existing["id"] == event["id"] for existing in self.events()):
            return False
        self._write_line(event)
        return True

    def _write_line(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            # One O_APPEND write per event keeps concurrent writers from
            # interleaving; fsync makes the receipt durable before we report it.
            descriptor = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                # A crash can leave a torn final line with no newline. Terminate
                # it first, or this event would be glued to it and lost.
                size = os.lseek(descriptor, 0, os.SEEK_END)
                if size:
                    os.lseek(descriptor, size - 1, os.SEEK_SET)
                    if os.read(descriptor, 1) != b"\n":
                        line = "\n" + line
                os.write(descriptor, line.encode("utf-8"))
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as exc:
            raise CaptainError("ledger_error", f"cannot write the ledger: {exc}") from exc

    def events(self) -> Iterator[dict[str, Any]]:
        self.skipped_lines = 0
        if not self.path.is_file():
            return
        with self.path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    # A torn final line after a crash is skipped, never guessed.
                    self.skipped_lines += 1
                    continue
                if _well_formed(event):
                    yield event
                else:
                    self.skipped_lines += 1

    def by_type(self, event_type: str) -> list[dict[str, Any]]:
        return [event for event in self.events() if event["type"] == event_type]

    # -- approvals ------------------------------------------------------------

    def approvals_for(self, change: str) -> list[dict[str, Any]]:
        """Approvals for one change that were not revoked later."""

        active: dict[str, dict[str, Any]] = {}
        for event in self.events():
            data = event["data"]
            if data.get("change_id") != change:
                continue
            if event["type"] == "approval":
                active[str(data.get("scope"))] = event
            elif event["type"] == "revocation":
                scope = data.get("scope")
                if scope:
                    active.pop(str(scope), None)
                else:
                    active.clear()
        return list(active.values())

    # -- submissions ----------------------------------------------------------

    def submissions(self) -> dict[str, dict[str, Any]]:
        """Latest submission state per change: intent, receipt or cancelled."""

        state: dict[str, dict[str, Any]] = {}
        for event in self.events():
            kind = event["type"]
            if not kind.startswith("submission_"):
                continue
            change = str(event["data"].get("change_id"))
            entry = state.setdefault(change, {"change_id": change})
            entry.update(event["data"])
            entry["state"] = kind.removeprefix("submission_")
            entry["ts"] = event["ts"]
        return state

    # -- durability marker ------------------------------------------------------

    def durable_marker(self) -> dict[str, Any] | None:
        path = self.state_dir / DURABLE_MARKER
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def mark_durable(self, by: str, note: str) -> dict[str, Any]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        marker = {"by": by, "note": note, "ts": utc_now(), "path": str(self.state_dir)}
        (self.state_dir / DURABLE_MARKER).write_text(
            json.dumps(marker, indent=2) + "\n", encoding="utf-8"
        )
        return marker
