"""Classify integration failures into one fixed taxonomy.

The class says *what kind* of failure it is and *who* must act, so an agent
does not have to guess from log text. Classification reads the engine's
structured outcome first; log text is consulted only against patterns the
repository policy supplies, and is never echoed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .policy import Policy

CLASSES = (
    "textual_conflict",
    "semantic_interaction",
    "test_failure",
    "build_failure",
    "infrastructure",
    "flaky_test",
    "stale_commit",
    "missing_dependency",
    "policy_or_authorization",
    "unknown",
)

# engine outcome category -> (class, who acts)
_ENGINE = {
    "merge_conflict": ("textual_conflict", "owner"),
    "merge_blocked": ("textual_conflict", "owner"),
    "semantic_conflict": ("semantic_interaction", "owner"),
    "gate_failed": ("test_failure", "owner"),
    "command_timeout": ("infrastructure", "operator"),
    "push_failed": ("infrastructure", "operator"),
    "reconcile_conflict": ("infrastructure", "operator"),
    "runner_failed": ("infrastructure", "operator"),
    "push_rejected": ("policy_or_authorization", "operator"),
    "deploy_authorization_changed": ("policy_or_authorization", "operator"),
    "source_identity_mismatch": ("stale_commit", "owner"),
    "validated_reuse_mismatch": ("stale_commit", "operator"),
}

# Merge Captain admission reason -> (class, who acts)
_ADMISSION = {
    "missing_dependency": ("missing_dependency", "operator"),
    "circular_dependency": ("missing_dependency", "operator"),
    "prerequisite_failed": ("missing_dependency", "owner"),
    "prerequisite_not_ready": ("missing_dependency", "owner"),
    "prerequisite_pending": ("missing_dependency", "operator"),
    "stale_queue_entry": ("stale_commit", "operator"),
    "rebase_required": ("stale_commit", "owner"),
    "protected_path_change": ("policy_or_authorization", "operator"),
    "approval_required": ("policy_or_authorization", "operator"),
    "approval_stale": ("policy_or_authorization", "operator"),
    "external_fork": ("policy_or_authorization", "operator"),
    "freeze_active": ("policy_or_authorization", "operator"),
}

_ENGINE_ERRORS = {
    "remote_unreachable": "infrastructure",
    "queue_busy": "infrastructure",
    "lock_held": "infrastructure",
    "lost_lease": "infrastructure",
    "interrupted": "infrastructure",
    "ambiguous_push": "infrastructure",
    "reconcile_pending_deploy": "infrastructure",
    "push_rejected": "policy_or_authorization",
    "approval_destination_changed": "policy_or_authorization",
    "approval_execution_policy_changed": "policy_or_authorization",
    "deploy_plan_changed": "policy_or_authorization",
    "merge_blocked": "textual_conflict",
    "config_error": "policy_or_authorization",
}

# Engine attention reasons that describe the runner or the push, not the change.
_RUNNER_REASONS = {
    "stranded_claim": "the runner stopped mid-run; its claim must be reconciled",
    "pending_reconcile": "a push may have landed; remote truth must be reconciled",
    "reconcile_conflict": "reconcile could not settle a push that may have landed",
}
_TRANSPORT_RE = re.compile(
    r"command failed \(\d+\) in .*?: git (fetch|push|ls-remote|remote)\b", re.IGNORECASE
)
_GATE_RE = re.compile(r"gate\s+\d+/\d+:\s*(.+?)\s*$", re.IGNORECASE)
_LOG_TAIL_BYTES = 64 * 1024

_GUIDANCE = {
    "textual_conflict": "Rebase or merge the target into the owning branch, resolve, commit; "
    "the result is a new revision that needs its own review and approval.",
    "semantic_interaction": "Each change passes alone but the combination fails; the owners "
    "coordinate a fix on one branch, which becomes a new revision.",
    "test_failure": "Fix the owning branch and commit; never weaken the failing check.",
    "build_failure": "Fix the build on the owning branch and commit a new revision.",
    "infrastructure": "Not a code fault. Restore the environment, then follow "
    "`mergetrain status` next_action; an infrastructure retry spends no repair attempt.",
    "flaky_test": "Record the evidence and rerun once; do not disable the test to pass.",
    "stale_commit": "The commit under test is no longer the branch tip or base; requeue the "
    "current commit, which needs fresh approval where approval is required.",
    "missing_dependency": "Land or repair the prerequisite first; dependents stay out of the "
    "queue until then.",
    "policy_or_authorization": "A person with authority must decide; no agent may work "
    "around a policy, approval or branch-protection refusal.",
    "unknown": "Read `mergetrain inspect JOB --json` and decide with the operator.",
}


def classify_engine_error(code: str | None) -> str:
    return _ENGINE_ERRORS.get(str(code), "unknown")


def classify_admission(codes: list[str]) -> dict[str, Any] | None:
    for code in codes:
        if code in _ADMISSION:
            name, actor = _ADMISSION[code]
            return {
                "class": name,
                "actor": actor,
                "confidence": "high",
                "basis": f"admission reason {code}",
                "guidance": _GUIDANCE[name],
            }
    return None


def _failed_gates(events: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for event in events:
        if event.get("phase") != "gating" or event.get("state") not in ("failure", "failed"):
            continue
        match = _GATE_RE.search(str(event.get("message") or ""))
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def _log_matches(log_path: str, root: Path, patterns: tuple[str, ...]) -> str | None:
    """First policy pattern found in the log tail; the text itself stays private."""

    if not log_path or not patterns:
        return None
    path = Path(log_path)
    try:
        resolved = path.resolve()
        if root.resolve() not in resolved.parents or not resolved.is_file():
            return None
        with resolved.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _LOG_TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for pattern in patterns:
        try:
            if re.search(pattern, tail, re.IGNORECASE | re.MULTILINE):
                return pattern
        except re.error:
            continue
    return None


def classify_job(
    detail: dict[str, Any], policy: Policy, root: Path, *, reason_code: str | None = None
) -> dict[str, Any]:
    """Classify one engine job from its ``inspect`` payload.

    ``reason_code`` is the engine's own attention reason from ``status``.
    """

    job = detail.get("job") or {}
    outcome = detail.get("outcome") or {}
    category = str(outcome.get("failure_category") or outcome.get("category") or "")
    name, actor = _ENGINE.get(category, ("unknown", "operator"))
    confidence = "high" if category in _ENGINE else "low"
    basis = f"engine outcome {category or 'none'}"
    gates = _failed_gates(detail.get("events") or [])
    message = str(outcome.get("message") or "")

    if reason_code in _RUNNER_REASONS:
        name, actor, confidence = "infrastructure", "operator", "high"
        basis = _RUNNER_REASONS[reason_code]
    elif category == "gate_failed" and not gates and _TRANSPORT_RE.search(message):
        # The engine files a failed Git transport command under gate_failed;
        # no gate ran, so this is the remote or the network, not the change.
        name, actor, confidence = "infrastructure", "operator", "high"
        basis = "a Git remote command failed before any gate ran"
    elif category in ("gate_failed", "command_timeout"):
        matched = _log_matches(str(job.get("log_path") or ""), root, policy.infrastructure_patterns)
        if matched:
            name, actor, confidence = "infrastructure", "operator", "medium"
            basis = f"gate log matches classification.infrastructure_patterns ({matched!r})"
        elif category == "command_timeout":
            confidence = "low"
            basis = "a command timed out; this may be infrastructure or a hang in the change"
        elif gates and all(gate in policy.build_gates for gate in gates):
            name = "build_failure"
            basis = "failed gate(s) listed in classification.build_gates: " + ", ".join(gates)
        elif gates:
            basis = "failed gate(s): " + ", ".join(gates)

    return {
        "class": name,
        "actor": actor,
        "confidence": confidence,
        "basis": basis,
        "engine_category": category or None,
        "failed_gates": gates,
        "conflict_with_jobs": [
            int(item) for item in str(job.get("conflict_with") or "").split(",") if item.isdigit()
        ],
        "log_path": job.get("log_path") or None,
        "retry_command": detail.get("retry_command"),
        "guidance": _GUIDANCE[name],
        # A repaired branch is a new commit: prior review and approval do not carry.
        "repair_requires_new_approval": name != "infrastructure",
    }
