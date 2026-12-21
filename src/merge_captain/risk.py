"""Deterministic risk classification from repository policy.

An agent may *raise* a level through an annotation; nothing an agent says can
lower what the policy computed.
"""

from __future__ import annotations

from .policy import Policy, any_match, max_risk
from .records import ChangeRecord


def assess(record: ChangeRecord, policy: Policy) -> None:
    files = record.all_files
    level = policy.risk_default
    reasons: list[str] = []

    for rule in policy.risk_rules:
        hits = [path for path in files if any_match(path, rule.paths)]
        if hits:
            level = max_risk(level, rule.level)
            reasons.append(f"rule {rule.name!r} ({rule.level}): {len(hits)} file(s)")

    protected = policy.protected_hits(files)
    if protected:
        level = "critical"
        reasons.append("changes protected verification or policy path(s): " + ", ".join(protected[:5]))

    if len(files) >= policy.large_change_files:
        level = max_risk(level, policy.large_change_level)
        reasons.append(f"large change: {len(files)} files")

    for name in ("migrations", "lockfiles"):
        patterns = policy.suspect_paths.get(name, ())
        if patterns and any(any_match(path, patterns) for path in files):
            level = max_risk(level, "medium")
            reasons.append(f"touches {name}")

    if (record.external or {}).get("from_fork"):
        level = max_risk(level, "high")
        reasons.append("proposed from a fork")

    for note in record.annotations:
        if note.get("kind") == "raise-risk":
            raised = str(note.get("level") or "")
            if raised in ("medium", "high", "critical"):
                before = level
                level = max_risk(level, raised)
                if level != before:
                    reasons.append(f"raised to {raised} by {note.get('by') or 'an agent'}")

    record.risk = {"level": level, "reasons": reasons, "protected_paths": protected}
