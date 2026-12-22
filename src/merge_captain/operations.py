"""The Merge Captain modes, mapped onto supported mergetrain interfaces.

Authority is split by mode, and each mode stops at its own boundary:

=========  ==============================  ===================================
mode       engine interface                may change
=========  ==============================  ===================================
plan       status, inspect                 nothing
status     status, inspect                 nothing
diagnose   status, inspect                 nothing
queue      enqueue (cancel own mismatch)   the local queue
validate   validate                        local queue state; never pushes
execute    deploy --json / daemon --once   the remote, only past the engine's
                                           own confirmation or bound approval
resume     status, inspect                 ledger receipts only
release    (Git reads only)                nothing
=========  ==============================  ===================================
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION, classify
from .context import Context
from .errors import CaptainError
from .gitio import Git, clean_text, is_safe_name, is_sha
from .ledger import APPROVAL_SCOPES, utc_now
from .planner import Plan, audit_trains, build_plan, handoff_overview, validation_notes
from .policy import RISK_LEVELS
from .records import ADMIT, HANDED_OFF, MERGED, QUEUED, ChangeRecord, change_id

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _summary(record: ChangeRecord) -> dict[str, Any]:
    return {
        "change_id": record.change_id,
        "branch": record.branch,
        "sha": record.sha,
        "title": record.title,
        "decision": record.decision,
        "risk": record.risk["level"],
        "job_id": record.queue.get("job_id"),
        "queue_state": record.queue.get("state"),
        "reasons": [
            {key: item[key] for key in ("code", "detail", "needs_human")}
            for item in record.admission["reasons"]
            if item["severity"] != "info"
        ],
    }


def _engine_view(ctx: Context) -> dict[str, Any]:
    status = ctx.engine.status(limit=50)
    return {
        "health": status.get("health"),
        "state": status.get("state"),
        "summary": status.get("summary"),
        "counts": status.get("counts"),
        "next_action": status.get("next_action"),
    }


def _refresh(ctx: Context) -> bool:
    """Re-read the remote target after the engine may have moved it."""

    fetched = ctx.git.run("fetch", "--prune", ctx.remote, check=False).returncode == 0
    if ctx.target_ref:
        ctx.target_sha = ctx.git.resolve(ctx.target_ref)
    return fetched


# -- inspection ---------------------------------------------------------------


def plan(ctx: Context) -> dict[str, Any]:
    return build_plan(ctx).to_dict()


def status(ctx: Context) -> dict[str, Any]:
    current = build_plan(ctx)
    pending = [
        entry for entry in ctx.ledger.submissions().values() if entry.get("state") == "intent"
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "status",
        "pool": ctx.pool,
        "target": {"branch": ctx.target_branch, "sha": ctx.target_sha},
        "policy": {"exists": ctx.policy.exists, **ctx.trust.to_dict()},
        "freeze": {"active": ctx.policy.freeze_active, "reason": ctx.policy.freeze_reason},
        "environment": ctx.environment,
        "engine": ctx.engine_info,
        "summary": current.counts(),
        "queued": [_summary(r) for r in current.records if r.decision == QUEUED],
        "admissible": [_summary(r) for r in current.records if r.decision == ADMIT],
        "handed_off": [_summary(r) for r in current.records if r.decision == HANDED_OFF],
        "handoffs": handoff_overview(ctx),
        "needs_attention": [
            _summary(r)
            for r in current.records
            if any(item["needs_human"] for item in r.admission["reasons"])
            or r.queue.get("state") == "attention"
        ],
        "queue_audit": audit_trains(current),
        "validation_notes": validation_notes(current),
        "unconfirmed_submissions": pending,
        "warnings": current.warnings,
    }


def diagnose(ctx: Context, job_id: int | None = None) -> dict[str, Any]:
    current = build_plan(ctx)
    by_job = {r.queue.get("job_id"): r for r in current.records if r.queue.get("job_id")}
    attention = {
        int(job["id"]): job
        for job in ctx.engine.status(limit=200).get("attention_jobs") or []
        if isinstance(job.get("id"), int)
    }
    job_ids = [job_id] if job_id is not None else sorted(attention)
    findings: list[dict[str, Any]] = []
    for item in job_ids:
        detail = ctx.engine.inspect(item)
        if not detail.get("ok", True) and "job" not in detail:
            findings.append(
                {"job_id": item, "class": "unknown", "basis": "the engine has no such job"}
            )
            continue
        job = detail.get("job") or {}
        record = by_job.get(item)
        findings.append(
            {
                "job_id": item,
                "branch": job.get("branch"),
                "sha": job.get("head_sha"),
                "change_id": record.change_id if record else None,
                "engine_status": job.get("status"),
                "engine_reason": (attention.get(item) or {}).get("reason_code"),
                **classify.classify_job(
                    detail,
                    ctx.policy,
                    ctx.repo,
                    reason_code=(attention.get(item) or {}).get("reason_code"),
                ),
            }
        )
    waiting: list[dict[str, Any]] = []
    for record in current.records:
        if record.decision in (QUEUED, MERGED, ADMIT):
            continue
        verdict = classify.classify_admission(record.reason_codes())
        if verdict:
            waiting.append({**_summary(record), **verdict})
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "diagnosis",
        "pool": ctx.pool,
        "failures": findings,
        "not_admitted": waiting,
        "queue_audit": audit_trains(current),
        "engine": _engine_view(ctx),
        "note": (
            "Diagnosis and next_action describe; they authorize no retry, recovery or "
            "publication. Repairs happen on the owning branch and produce a new revision."
        ),
    }


# -- queue ----------------------------------------------------------------------


def _materialize(ctx: Context, record: ChangeRecord) -> str | None:
    """Create the clean worktree the engine needs for a branch without one."""

    name = _SAFE_NAME.sub("-", record.branch).strip("-") or record.sha[:12]
    root = ctx.repo.parent / f"{ctx.repo.name}.captain-worktrees"
    path = root / name
    if path.exists():
        return None
    root.mkdir(parents=True, exist_ok=True)
    if record.source["kind"] == "local":
        args = ["worktree", "add", str(path), record.branch]
    elif ctx.git.resolve(f"refs/heads/{record.branch}") is None:
        args = [
            "worktree",
            "add",
            "-b",
            record.branch,
            str(path),
            f"refs/remotes/{ctx.remote}/{record.branch}",
        ]
    else:
        return None
    if ctx.git.run(*args, check=False).returncode != 0:
        return None
    if Git(path).resolve("HEAD") != record.sha:
        return None
    return str(path)


def queue(
    ctx: Context,
    *,
    selectors: list[str],
    all_admissible: bool,
    materialize: bool = False,
    revalidate: bool = False,
) -> dict[str, Any]:
    ctx.require_mutation_allowed("queue")
    if not selectors and not all_admissible:
        raise CaptainError(
            "selection_required",
            "name the changes to queue (--change ID, --branch NAME) or pass --all-admissible; "
            "Merge Captain never queues everything it discovered implicitly",
        )
    current = build_plan(ctx)
    refused: list[dict[str, Any]] = []

    def select(plan_: Plan) -> list[ChangeRecord]:
        if all_admissible and not selectors:
            return [plan_.by_id()[change] for change in plan_.proposed_batch]
        chosen: list[ChangeRecord] = []
        for token in selectors:
            record = plan_.find(token)
            if record is None:
                refused.append(
                    {"selector": token, "code": "unknown_change", "detail": "no such change"}
                )
            elif record not in chosen:
                chosen.append(record)
        return chosen

    chosen = select(current)
    if materialize:
        created = [
            path
            for record in chosen
            if record.reason_codes() == ["no_local_worktree"]
            and (path := _materialize(ctx, record))
        ]
        if created:
            refused.clear()
            current = build_plan(ctx)
            chosen = select(current)

    position = {change: index for index, change in enumerate(current.report.order)}
    chosen.sort(key=lambda record: position.get(record.change_id, len(position)))
    limit = ctx.policy.max_batch_size
    submitted: list[dict[str, Any]] = []
    already: list[dict[str, Any]] = []
    in_queue = {r.change_id for r in current.records if r.decision == QUEUED}

    for record in chosen:
        entry = _summary(record)
        if record.decision == QUEUED:
            already.append(entry)
            continue
        if record.decision == HANDED_OFF and not revalidate:
            refused.append(
                {
                    **entry,
                    "code": "already_handed_off",
                    "detail": "validated and handed off, and that hand-off still holds; "
                    "pass --revalidate to test it again anyway",
                }
            )
            continue
        if record.decision not in (ADMIT, HANDED_OFF):
            code = "already_merged" if record.decision == MERGED else "not_admissible"
            refused.append({**entry, "code": code})
            continue
        missing = [c for c in record.admission.get("requires_queued", []) if c not in in_queue]
        if missing:
            refused.append(
                {
                    **entry,
                    "code": "prerequisite_not_queued",
                    "detail": "queue its prerequisite(s) first: " + ", ".join(missing),
                }
            )
            continue
        if len(submitted) >= limit:
            # Logged, never silent: the remainder waits for the next batch.
            refused.append(
                {
                    **entry,
                    "code": "batch_limit",
                    "detail": f"admission.max_batch_size={limit} reached",
                }
            )
            continue
        # In hand-off mode the engine must never hold a publish approval.
        auto = (
            ctx.policy.publish_mode == "engine"
            and ctx.policy.publish_unattended
            and "publish" in record.approval["scopes"]
        )
        outcome = _enqueue(ctx, record, auto=auto)
        if outcome["ok"]:
            in_queue.add(record.change_id)
            (already if outcome.get("existing") else submitted).append({**entry, **outcome})
        else:
            refused.append({**entry, **outcome})

    for item in current.deferred if all_admissible else []:
        record = current.by_id()[item["change_id"]]
        refused.append({**_summary(record), "code": "deferred", "detail": item["reason"]})

    result = "queued" if submitted and not refused else "partial" if submitted else "nothing_queued"
    if not submitted and already and not refused:
        result = "already_queued"
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "queue",
        "result": result,
        "pool": ctx.pool,
        "submitted": submitted,
        "already_queued": already,
        "refused": refused,
        "engine": _engine_view(ctx),
        "next": {
            # The engine publishes a validated train only on confirmation, so
            # changes queued for unattended publication go straight to execute.
            "mode": (
                "execute --unattended"
                if submitted and all(item.get("auto") for item in submitted)
                else "validate"
            ),
            "authorization": "Queueing does not authorize validation or publication.",
        },
    }


def _enqueue(ctx: Context, record: ChangeRecord, *, auto: bool) -> dict[str, Any]:
    base = {
        "change_id": record.change_id,
        "branch": record.branch,
        "source_sha": record.sha,
        "target": ctx.target_branch,
    }
    # Write the intent before the engine call, so a lost reply is reconciled
    # against the engine later instead of being resubmitted blindly.
    ctx.ledger.append("submission_intent", {**base, "auto": auto})
    reply = ctx.engine.enqueue(
        task=record.title or record.branch,
        branch=record.branch,
        auto=auto,
        note=f"merge-captain {record.change_id}",
    )
    if not reply.ok:
        if reply.error_code == "duplicate_active_branch":
            existing = reply.payload.get("existing_job_id")
            if isinstance(existing, int):
                job = ctx.engine.inspect(existing).get("job") or {}
                if job.get("head_sha") == record.sha:
                    ctx.ledger.append("submission_receipt", {**base, "job_id": existing})
                    return {"ok": True, "existing": True, "job_id": existing}
            return {
                "ok": False,
                "code": "stale_queue_entry",
                "detail": f"the branch already has active job {existing} for another commit",
                "needs_human": True,
            }
        return {
            "ok": False,
            "code": f"engine_{reply.error_code}",
            "detail": clean_text(str(reply.error.get("message") or ""), 400),
            "retryable": bool(reply.error.get("retryable")),
            "class": classify.classify_engine_error(reply.error_code),
        }
    job = reply.payload.get("job") or {}
    job_id = job.get("id")
    if job.get("head_sha") != record.sha:
        # The branch moved between assessment and capture. The captured commit
        # was never assessed, so this submission is withdrawn immediately.
        withdrawn = isinstance(job_id, int) and ctx.engine.cancel(
            job_id, note="merge-captain: source moved after assessment"
        ).ok
        ctx.ledger.append("submission_cancelled", {**base, "job_id": job_id})
        detail = (
            f"branch moved to {str(job.get('head_sha'))[:12]} after it was assessed; "
            "plan again so the new commit is assessed and approved on its own"
        )
        if not withdrawn:
            detail += f". Job {job_id} could NOT be withdrawn: cancel it before validating"
        return {
            "ok": False,
            "code": "source_moved",
            "detail": detail,
            "job_withdrawn": bool(withdrawn),
            "needs_human": True,
        }
    ctx.ledger.append("submission_receipt", {**base, "job_id": job_id, "auto": auto})
    return {"ok": True, "job_id": job_id, "auto": auto}


# -- validate ---------------------------------------------------------------------


def _require_clean_audit(current: Plan, action: str) -> None:
    findings = audit_trains(current)
    if findings:
        raise CaptainError(
            "queue_audit_failed",
            f"`{action}` refused: {len(findings)} queued job(s) do not match an admitted "
            "change. Resolve each one (cancel it, or assess and approve it) first.",
            needs_human=True,
            details={"findings": findings},
        )


def _require_no_pending_recovery(ctx: Context, action: str) -> None:
    """Stop when the engine asks for recovery: that needs its own approval.

    The engine can reclaim a dead runner's lease by itself. Merge Captain is
    deliberately stricter and never starts new work over unreconciled state.
    """

    next_action = ctx.engine.status(limit=1).get("next_action") or {}
    if next_action.get("requires_approval") == "recovery":
        raise CaptainError(
            "recovery_required",
            f"`{action}` refused: mergetrain needs recovery first "
            f"({next_action.get('code')}). A person with recovery authority runs "
            f"`{next_action.get('command')}`.",
            needs_human=True,
            details={"next_action": next_action},
        )


def _attention_failures(ctx: Context, only: set[int] | None = None) -> list[dict[str, Any]]:
    """Classify every engine job that currently needs attention."""

    failures: list[dict[str, Any]] = []
    for job in ctx.engine.status(limit=200).get("attention_jobs") or []:
        job_id = job.get("id")
        if not isinstance(job_id, int) or (only is not None and job_id not in only):
            continue
        detail = ctx.engine.inspect(job_id)
        full = detail.get("job") or {}
        failures.append(
            {
                "job_id": job_id,
                "branch": full.get("branch") or job.get("branch"),
                "sha": full.get("head_sha"),
                "engine_reason": job.get("reason_code"),
                **classify.classify_job(
                    detail, ctx.policy, ctx.repo, reason_code=job.get("reason_code")
                ),
            }
        )
    return failures


def validate(ctx: Context) -> dict[str, Any]:
    ctx.require_mutation_allowed("validate")
    _require_no_pending_recovery(ctx, "validate")
    current = build_plan(ctx)
    if ctx.policy.require_admission:
        _require_clean_audit(current, "validate")
    reply = ctx.engine.validate()
    payload = reply.payload
    base: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "kind": "validation", "pool": ctx.pool}
    if not reply.ok:
        code = reply.error_code
        return {
            **base,
            "result": "not_run",
            "reason": {
                "code": f"engine_{code}",
                "detail": clean_text(str(reply.error.get("message") or ""), 400),
                "retryable": bool(reply.error.get("retryable")),
                "class": classify.classify_engine_error(code),
            },
            "ownership": "held_by_another_runner" if code == "lock_held" else None,
            "engine": _engine_view(ctx),
        }
    jobs = [job for job in payload.get("jobs") or [] if isinstance(job, dict)]
    validated = [job for job in jobs if job.get("status") == "validated"]
    after = build_plan(ctx)
    return {
        **base,
        "result": payload.get("result"),
        "counts": payload.get("counts"),
        "validated": [
            {
                "job_id": job.get("id"),
                "branch": job.get("branch"),
                "sha": job.get("head_sha"),
                # The exact combined commit the engine gated; what would land.
                "combined_sha": job.get("deploy_sha"),
            }
            for job in validated
        ],
        "failures": _attention_failures(
            ctx, {job["id"] for job in jobs if isinstance(job.get("id"), int)}
        ),
        "queue_audit": audit_trains(after),
        "engine": _engine_view(ctx),
        "pushed": False,
        "next": {
            "mode": "execute",
            "authorization": (
                "Validation does not authorize a hand-off to the publisher."
                if ctx.policy.publish_mode == "handoff"
                else "Validation does not authorize publication."
            ),
        },
    }


# -- execute ------------------------------------------------------------------------


def _observe_publication(ctx: Context, members: list[ChangeRecord]) -> list[dict[str, Any]]:
    if not _refresh(ctx):
        # Without reading the remote nothing can be claimed either way.
        raise CaptainError(
            "remote_unreachable",
            "the engine ran, but the remote could not be read to see what landed; "
            "run `merge-captain resume` once it is reachable",
            retryable=True,
        )
    landed: list[dict[str, Any]] = []
    for record in members:
        if ctx.target_sha and ctx.git.is_ancestor(record.sha, ctx.target_sha):
            ctx.ledger.append(
                "publication_observed",
                {
                    "change_id": record.change_id,
                    "branch": record.branch,
                    "source_sha": record.sha,
                    "target": ctx.target_branch,
                    "target_sha": ctx.target_sha,
                },
            )
            landed.append({"change_id": record.change_id, "branch": record.branch, "sha": record.sha})
    return landed


def _release_train(ctx: Context, job_ids: list[int], note: str) -> bool:
    """Free the engine queue of a validated train it will never publish."""

    # Cancelling one member of a validated train cancels the whole train.
    for job_id in job_ids:
        ctx.engine.cancel(job_id, note=note)
    active = {
        job.get("id")
        for key in ("recent_jobs", "attention_jobs")
        for job in ctx.engine.status(limit=200).get(key) or []
        if job.get("state") != "done"
    }
    return not active & set(job_ids)


def _hand_off(ctx: Context, current: Plan) -> dict[str, Any]:
    """Turn the validated train into an ordered manifest for another publisher.

    Nothing is pushed. The manifest is evidence of what was tested together; it
    approves nothing, and the publisher applies its own review and checks.
    """

    base: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "handoff",
        "pool": ctx.pool,
        "publisher": ctx.policy.publisher,
        "pushed": False,
    }
    queued = [r for r in current.records if r.decision == QUEUED]
    ready = sorted(
        (r for r in queued if r.queue.get("state") == "ready"),
        key=lambda record: int(record.queue["job_id"]),
    )
    if not ready:
        waiting = [r.branch for r in queued if r.queue.get("state") == "waiting"]
        return {
            **base,
            "result": "nothing_to_hand_off",
            "detail": (
                f"{len(waiting)} queued change(s) are not validated yet; run validate first"
                if waiting
                else "no validated train"
            ),
            "engine": _engine_view(ctx),
        }
    jobs = [current.engine_jobs[int(r.queue["job_id"])] for r in ready]
    job_ids = [int(job["job_id"]) for job in jobs]
    train_ids = {job.get("train_id") for job in jobs}
    in_train = [
        job
        for job in current.engine_jobs.values()
        if job["state"] == "ready" and job.get("train_id") in train_ids
    ]
    if len(train_ids) != 1 or len(in_train) != len(jobs):
        raise CaptainError(
            "queue_audit_failed",
            "the validated train holds jobs that do not match assessed changes; "
            "resolve them before handing anything off",
            needs_human=True,
        )
    validated_base = str(jobs[0].get("validation_base_sha") or "")
    combined = str(jobs[0].get("combined_sha") or "")
    tree = ctx.git.tree_of(combined) if combined else None
    if validated_base != ctx.target_sha or tree is None:
        # The engine would re-run the gates before its own push. Here there is
        # no such push, so a result for an older base is not handed on.
        released = _release_train(ctx, job_ids, "merge-captain: validation went stale")
        return {
            **base,
            "result": "validation_stale",
            "detail": f"{ctx.target_branch} moved from {validated_base[:12]} to "
            f"{str(ctx.target_sha)[:12]} after validation; queue and validate again",
            "queue_released": released,
            "changes": [_summary(r) for r in ready],
            "engine": _engine_view(ctx),
        }
    members = [
        {
            "order": index,
            "change_id": record.change_id,
            "branch": record.branch,
            "source_sha": record.sha,
            "title": record.title,
            "risk": record.risk["level"],
            "proposal": (record.external or {}).get("number"),
            "proposal_url": (record.external or {}).get("url"),
        }
        for index, record in enumerate(ready, start=1)
    ]
    data = {
        "target": ctx.target_branch,
        "target_sha": validated_base,
        "combined_sha": combined,
        "combined_tree": tree,
        "train_id": jobs[0].get("train_id"),
        "validated_at": jobs[0].get("validated_at"),
        "policy_hash": ctx.trust.policy_hash,
        "destination": ctx.destination,
        "publisher": ctx.policy.publisher,
        "gates": ctx.engine_info.get("gates"),
        "engine_version": ctx.engine_info.get("version"),
        "members": members,
    }
    # Recorded before the queue is released, so an interruption between the
    # two leaves evidence and a queue that `resume` and `status` can explain.
    event = ctx.ledger.append("publication_handoff", data)
    released = _release_train(ctx, job_ids, f"merge-captain: handed off ({event['id'][:12]})")
    return {
        **base,
        "result": "handed_off",
        "manifest": {
            "schema_version": SCHEMA_VERSION,
            "kind": "publication_handoff",
            "handoff_id": event["id"],
            "created_at": event["ts"],
            "pool": ctx.pool,
            **{key: value for key, value in data.items() if key != "target"},
            "target": {"branch": ctx.target_branch, "validated_sha": validated_base},
            "verify": (
                f"Publish the members in this order. Afterwards the tree of "
                f"{ctx.target_branch} should equal combined_tree; `merge-captain status` "
                "checks it."
            ),
            "authorization": (
                "Evidence of what was validated together. It approves nothing: the "
                f"{ctx.policy.publisher} applies its own review, approval and checks to "
                "each member."
            ),
        },
        "queue_released": released,
        "needs_human": not released,
        "engine": _engine_view(ctx),
    }


def execute(ctx: Context, *, unattended: bool = False, interactive: bool = False) -> dict[str, Any]:
    ctx.require_mutation_allowed("execute")
    policy = ctx.policy
    if policy.freeze_active:
        raise CaptainError(
            "freeze_active",
            f"publication is frozen: {policy.freeze_reason or 'no reason given'}",
            needs_human=True,
        )
    if policy.publish_mode == "handoff":
        if unattended or interactive:
            raise CaptainError(
                "publication_external",
                f"this repository publishes through its {policy.publisher}; Merge Captain "
                "hands off a validated train and never publishes here",
                needs_human=True,
            )
        _require_no_pending_recovery(ctx, "execute")
        handoff_plan = build_plan(ctx)
        if policy.require_admission:
            _require_clean_audit(handoff_plan, "execute")
        return _hand_off(ctx, handoff_plan)
    if policy.require_durable_state and ctx.environment["durability"] == "ephemeral":
        raise CaptainError(
            "ephemeral_state",
            "publication refused in an ephemeral environment: queue and recovery state "
            "would not outlive this session. Run from a durable control checkout, or set "
            "publish.require_durable_state: false in the reviewed policy.",
            needs_human=True,
            details=ctx.environment,
        )
    _require_no_pending_recovery(ctx, "execute")
    current = build_plan(ctx)
    if policy.require_admission:
        _require_clean_audit(current, "execute")
    members = [
        record
        for record in current.records
        if record.decision == QUEUED and record.queue.get("state") in ("waiting", "ready")
    ]
    base: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "kind": "execution", "pool": ctx.pool}
    if not members:
        return {**base, "result": "nothing_to_publish", "engine": _engine_view(ctx)}

    if unattended:
        if not policy.publish_unattended:
            raise CaptainError(
                "unattended_not_allowed",
                "publish.unattended is not enabled in the reviewed policy",
                needs_human=True,
            )
        validated = [record.branch for record in members if record.queue.get("state") == "ready"]
        if validated:
            raise CaptainError(
                "validated_train_needs_confirmation",
                f"{len(validated)} change(s) were already validated ({', '.join(validated[:5])}). "
                "The engine publishes a validated train only on a person's confirmation: run "
                "`merge-captain execute`, then `mergetrain deploy`. Unattended publication "
                "applies to queued work that has not been validated separately.",
                needs_human=True,
            )
        member_shas = {record.sha for record in members}
        strangers = [
            {"job_id": job["job_id"], "branch": job["branch"]}
            for job in current.engine_jobs.values()
            if job["auto_deploy"]
            and job["state"] in ("waiting", "ready", "running")
            and job.get("head_sha") not in member_shas
        ]
        if strangers:
            # The daemon would publish every pre-approved job, including ones
            # nobody assessed here. This holds whatever the admission setting.
            raise CaptainError(
                "unassessed_auto_job",
                f"{len(strangers)} job(s) queued for unattended publication do not match an "
                "assessed change; cancel them or assess them first",
                needs_human=True,
                details={"jobs": strangers},
            )
        lacking = [
            _summary(record)
            for record in members
            if not record.queue.get("auto_deploy") or "publish" not in record.approval["scopes"]
        ]
        if lacking:
            raise CaptainError(
                "publish_approval_missing",
                f"{len(lacking)} queued change(s) lack a current publish approval bound to "
                "their exact commit, destination and policy, or were not queued for "
                "unattended publication",
                needs_human=True,
                details={"changes": lacking},
            )
        exit_code, text = ctx.engine.daemon_once()
        landed = _observe_publication(ctx, members)
        result = (
            "published"
            if len(landed) == len(members)
            else "partial"
            if landed
            else "not_published"
        )
        engine = _engine_view(ctx)
        action = engine.get("next_action") or {}
        return {
            **base,
            "result": result,
            "mode": "unattended",
            # Observed on the remote itself, whatever the engine got to record.
            "published": landed,
            "target_sha": ctx.target_sha,
            "engine_exit_code": exit_code,
            "engine_output": clean_text(text, 600),
            "failures": _attention_failures(ctx),
            "recovery": (
                {
                    "command": action.get("command"),
                    "requires_approval": action.get("requires_approval"),
                    "note": "The engine's record is incomplete. Follow its next_action; "
                    "nothing will be published twice.",
                }
                if action.get("requires_approval") == "recovery"
                else None
            ),
            "engine": engine,
        }

    preview = ctx.engine.deploy_preview()
    if not preview.ok:
        code = preview.error_code
        return {
            **base,
            "result": "not_published",
            "reason": {
                "code": f"engine_{code}",
                "detail": clean_text(str(preview.error.get("message") or ""), 400),
                "retryable": bool(preview.error.get("retryable")),
                "class": classify.classify_engine_error(code),
            },
            "engine": _engine_view(ctx),
        }
    payload = preview.payload
    push_plan = payload.get("push_plan") or {}
    train = [
        {
            "job_id": job.get("id"),
            "task": job.get("task"),
            "branch": job.get("branch"),
            "sha": job.get("head_sha"),
        }
        for job in payload.get("jobs") or []
        if isinstance(job, dict)
    ]
    report: dict[str, Any] = {
        **base,
        "result": "awaiting_confirmation",
        "mode": "confirm",
        "train": train,
        "destination": {
            "remote": push_plan.get("remote"),
            "url": push_plan.get("url"),
            "refs": [ref.get("target") for ref in push_plan.get("refs") or []],
            "atomic": push_plan.get("atomic"),
        },
        "confirm": {
            "command": "mergetrain deploy",
            "who": "the person authorized to publish, in an interactive terminal "
            "(or through the mergetrain MCP deploy confirmation)",
            "note": "The engine re-checks the exact train, destination and gates before it "
            "pushes. Nothing has been pushed.",
        },
        # Identifiers are evidence for inspection; nobody copies them to approve.
        "evidence": {"deploy_plan_sha": payload.get("deploy_plan_sha")},
        "pushed": False,
        "engine": _engine_view(ctx),
    }
    if interactive:
        if not sys.stdin.isatty():
            raise CaptainError(
                "confirmation_unavailable",
                "--interactive needs a terminal so a person can confirm the engine's prompt",
                needs_human=True,
            )
        exit_code = ctx.engine.deploy_interactive()
        landed = _observe_publication(ctx, members)
        report.update(
            result="published" if landed else "not_published",
            published=landed,
            engine_exit_code=exit_code,
            pushed=bool(landed),
            engine=_engine_view(ctx),
        )
    return report


# -- resume ---------------------------------------------------------------------------


def resume(ctx: Context) -> dict[str, Any]:
    """Reconcile an interrupted session against Git and the engine.

    Truth comes from the remote target (what landed) and the engine queue (what
    is pending). Only ledger receipts are written; nothing is re-queued or
    pushed, so resuming can never merge anything twice.
    """

    current = build_plan(ctx)
    by_id = current.by_id()
    reconciled: list[dict[str, Any]] = []
    for entry in ctx.ledger.submissions().values():
        if ctx.stale_target:
            break  # nothing is concluded about a submission from stale refs
        if entry.get("state") != "intent" or entry.get("target") != ctx.target_branch:
            continue
        change = str(entry.get("change_id"))
        record = by_id.get(change)
        sha = str(entry.get("source_sha") or "")
        base = {k: entry.get(k) for k in ("change_id", "branch", "source_sha", "target")}
        if record is not None and record.decision == QUEUED:
            ctx.ledger.append("submission_receipt", {**base, "job_id": record.queue.get("job_id")})
            outcome = "in_queue"
        elif (
            is_sha(sha)
            and ctx.target_sha
            and ctx.git.resolve(sha)
            and ctx.git.is_ancestor(sha, ctx.target_sha)
        ):
            ctx.ledger.append("submission_cancelled", {**base, "job_id": None})
            outcome = "already_landed"
        else:
            ctx.ledger.append("submission_cancelled", {**base, "job_id": None})
            outcome = "not_in_queue"
        reconciled.append({**base, "outcome": outcome})

    engine = _engine_view(ctx)
    action = engine.get("next_action") or {}
    approval = action.get("requires_approval")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "resume",
        "pool": ctx.pool,
        "environment": ctx.environment,
        "target": {"branch": ctx.target_branch, "sha": ctx.target_sha},
        "reconciled_submissions": reconciled,
        "landed": [_summary(r) for r in current.records if r.decision == MERGED],
        "in_queue": [_summary(r) for r in current.records if r.decision == QUEUED],
        "handed_off": [_summary(r) for r in current.records if r.decision == HANDED_OFF],
        "handoffs": handoff_overview(ctx),
        "not_queued": [_summary(r) for r in current.records if r.decision == ADMIT],
        "queue_audit": audit_trains(current),
        "engine": engine,
        "next": {
            "engine_action": action.get("code"),
            "command": action.get("command"),
            "requires_approval": approval,
            "may_continue_without_new_authority": approval in (None, "none"),
            "note": "Follow the engine's next_action exactly; recovery, deployment and "
            "destructive cleanup each need their stated approval.",
        },
        "warnings": current.warnings,
    }


# -- release ---------------------------------------------------------------------------


def release(ctx: Context, *, source: str | None, target: str | None) -> dict[str, Any]:
    """Assess promoting one branch to another. Read-only: prepares a manifest."""

    git = ctx.git
    source = source or ctx.policy.release_source or ctx.target_branch
    target = target or ctx.policy.release_target
    if not target:
        raise CaptainError(
            "release_unconfigured",
            "name the production branch with --to or release.target in the policy",
        )
    for name in (source, target):
        if not is_safe_name(name):
            raise CaptainError("usage", f"{name[:80]!r} is not a plain branch name")

    def tip(branch: str) -> str | None:
        return git.resolve(f"refs/remotes/{ctx.remote}/{branch}") or git.resolve(
            f"refs/heads/{branch}"
        )

    source_sha, target_sha = tip(source), tip(target)
    if not source_sha or not target_sha:
        missing = source if not source_sha else target
        raise CaptainError("release_unresolved", f"branch {missing!r} does not resolve")
    ahead = git.commits_between(target_sha, source_sha)
    behind = git.commits_between(source_sha, target_sha)
    files = git.changed_files(target_sha, source_sha) if ahead else []
    protected = ctx.policy.protected_hits(files)
    audit_ref = f"refs/mergetrain/deploys/{source_sha}"
    listed = git.run("ls-remote", ctx.remote, audit_ref, check=False)
    audited = listed.returncode == 0 and source_sha in listed.stdout
    blockers: list[dict[str, str]] = []
    if not ahead:
        blockers.append({"code": "nothing_to_release", "detail": f"{source} adds nothing to {target}"})
    if behind:
        blockers.append(
            {
                "code": "target_has_unreleased_commits",
                "detail": f"{target} has {len(behind)} commit(s) that {source} lacks "
                "(a hotfix?); reconcile them into the source first",
            }
        )
    if ahead and not audited:
        blockers.append(
            {
                "code": "source_tip_not_engine_validated",
                "detail": f"{source} tip {source_sha[:12]} has no mergetrain deploy audit ref "
                "on the remote, so it is not a combined tree the engine validated",
            }
        )
    if ctx.policy.freeze_active:
        blockers.append({"code": "freeze_active", "detail": ctx.policy.freeze_reason})
    merges = git.out(
        "log", "--first-parent", "--format=%H%x00%s", "--max-count=200", source_sha, "--not",
        target_sha,
    )
    included = [
        {"sha": line.split("\0")[0], "subject": clean_text(line.split("\0")[-1], 160)}
        for line in merges.splitlines()
        if line
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "release_assessment",
        "repository": ctx.repository_id,
        "source": {"branch": source, "sha": source_sha},
        "target": {"branch": target, "sha": target_sha},
        "generated_at": utc_now(),
        "ahead": len(ahead),
        "behind": len(behind),
        "fast_forward": not behind,
        "source_tip_engine_validated": audited,
        "changed_files": len(files),
        "components": ctx.policy.components_for(files),
        "protected_paths_changed": protected,
        "included": included,
        "ready": not blockers,
        "blockers": blockers,
        "pushed": False,
        "next": {
            "authorization": "Release publication is a separate decision by a person with "
            "production authority. This assessment prepares it and changes nothing.",
        },
    }


# -- approvals, annotations, handoffs ----------------------------------------------------


def approve(
    ctx: Context, *, scope: str, selectors: list[str], by: str, note: str = ""
) -> dict[str, Any]:
    if scope not in APPROVAL_SCOPES:
        raise CaptainError("usage", f"scope must be one of: {', '.join(APPROVAL_SCOPES)}")
    if not by.strip():
        raise CaptainError("usage", "--by must name the person who gave the approval")
    ctx.require_mutation_allowed("approve")
    current = build_plan(ctx)
    recorded: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for token in selectors:
        record = current.find(token)
        if record is None:
            refused.append({"selector": token, "code": "unknown_change"})
            continue
        if record.decision == MERGED:
            refused.append({**_summary(record), "code": "already_merged"})
            continue
        ctx.ledger.append(
            "approval",
            {
                "change_id": record.change_id,
                "scope": scope,
                "branch": record.branch,
                "source_sha": record.sha,
                "target": ctx.target_branch,
                # An approval is for this exact commit, destination and policy.
                "policy_hash": ctx.trust.policy_hash,
                "destination": ctx.destination,
                "by": clean_text(by, 120),
                "note": clean_text(note, 400),
            },
            actor=clean_text(by, 120),
        )
        recorded.append(
            {"change_id": record.change_id, "branch": record.branch, "sha": record.sha, "scope": scope}
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "approval",
        "result": "recorded" if recorded and not refused else "partial" if recorded else "none",
        "recorded": recorded,
        "refused": refused,
        "bound_to": {"policy_hash": ctx.trust.policy_hash, "destination": ctx.destination},
        "note": "Recorded approvals are workflow evidence. The engine's own confirmation, "
        "credentials and branch protection remain the publication boundary.",
    }


def revoke(ctx: Context, *, selectors: list[str], scope: str | None, by: str) -> dict[str, Any]:
    current = build_plan(ctx)
    revoked: list[str] = []
    withdrawn: list[dict[str, Any]] = []
    for token in selectors:
        record = current.find(token)
        identifier = record.change_id if record else token
        ctx.ledger.append(
            "revocation", {"change_id": identifier, "scope": scope, "by": clean_text(by, 120)}
        )
        revoked.append(identifier)
        job_id = record.queue.get("job_id") if record else None
        if (
            record is not None
            and scope in (None, "publish")
            and record.queue.get("auto_deploy")
            and record.queue.get("state") in ("waiting", "ready")
            and isinstance(job_id, int)
        ):
            # The engine holds its own unattended approval for this job; a
            # revoked change must not stay armed for the next daemon run.
            cancelled = ctx.engine.cancel(job_id, note="merge-captain: publish approval revoked")
            withdrawn.append(
                {"change_id": identifier, "job_id": job_id, "cancelled": cancelled.ok}
            )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "revocation",
        "revoked": revoked,
        "withdrawn_jobs": withdrawn,
        "needs_human": any(not item["cancelled"] for item in withdrawn),
    }


def annotate(
    ctx: Context,
    *,
    selector: str,
    kind: str,
    by: str,
    verdict: str | None = None,
    level: str | None = None,
    on: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Record an agent's or reviewer's finding against one exact change.

    Annotations can add evidence, raise risk or hold a change. They can never
    lower risk, release a policy block or stand in for an approval.
    """

    current = build_plan(ctx)
    record = current.find(selector)
    if record is None:
        raise CaptainError("unknown_change", f"no change matches {selector!r}")
    data: dict[str, Any] = {
        "change_id": record.change_id,
        "source_sha": record.sha,
        "kind": kind,
        "by": clean_text(by, 120),
        "reason": clean_text(reason, 400),
    }
    if kind == "review":
        if verdict not in ("pass", "concerns", "fail"):
            raise CaptainError("usage", "--verdict must be pass, concerns or fail")
        data.update(verdict=verdict, note=clean_text(reason, 400))
    elif kind == "raise-risk":
        if level not in RISK_LEVELS[1:]:
            raise CaptainError("usage", "--level must be medium, high or critical")
        data["level"] = level
    elif kind == "suspect-dependency":
        other = current.find(on or "")
        if other is None:
            raise CaptainError("unknown_change", f"no change matches {on!r}")
        data["on"] = other.change_id
    elif kind not in ("hold", "release-hold"):
        raise CaptainError("usage", f"unknown annotation kind {kind!r}")
    event = ctx.ledger.append("annotation", data, actor=clean_text(by, 120))
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "annotation",
        "recorded": {"id": event["id"], **data},
    }


def handoff(
    ctx: Context,
    *,
    worktree: Path,
    task: str,
    agent: str,
    depends_on: list[str],
    tests: list[str],
    note: str = "",
) -> dict[str, Any]:
    """Record that a task agent finished a branch. It queues nothing."""

    git = Git(worktree)
    branch = git.out("rev-parse", "--abbrev-ref", "HEAD")
    sha = git.resolve("HEAD")
    if branch in ("HEAD", ctx.target_branch) or not sha:
        raise CaptainError(
            "handoff_invalid", "hand off from a task branch, not a detached HEAD or the target"
        )
    if not git.is_clean(git.toplevel()):
        raise CaptainError("handoff_invalid", "commit a clean HEAD before handing work off")
    claims: list[dict[str, str]] = []
    for item in tests:
        command, _, verdict = item.rpartition("=")
        if not command or verdict not in ("pass", "fail"):
            raise CaptainError("usage", "--tested takes COMMAND=pass or COMMAND=fail")
        claims.append({"command": clean_text(command, 160), "verdict": verdict})
    data: dict[str, Any] = {
        "change_id": change_id(ctx.repository_id, ctx.target_branch, sha),
        "branch": branch,
        "sha": sha,
        "target": ctx.target_branch,
        "task": clean_text(task, 160),
        "agent": clean_text(agent, 80),
        "depends_on": [clean_text(item, 200) for item in depends_on],
        # What the task agent says it ran: a claim, not verified evidence.
        "tests": claims,
        "note": clean_text(note, 400),
    }
    event = ctx.ledger.append("handoff", data, actor=str(data["agent"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "handoff",
        "recorded": {"id": event["id"], **data},
        "note": "A handoff records finished work. It does not queue, validate or publish.",
    }


# -- portable state -----------------------------------------------------------------------


def export_state(ctx: Context, out: Path) -> dict[str, Any]:
    events = list(ctx.ledger.events())
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "kind": "merge-captain-export",
        "exported_at": utc_now(),
        "pool": ctx.pool,
        "events": events,
        "note": "Handoffs, approvals, annotations and receipts. The mergetrain queue "
        "database is not included: after import, `resume` rebuilds state from Git.",
    }
    out.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "export",
        "path": str(out),
        "events": len(events),
    }


def import_state(ctx: Context, source: Path) -> dict[str, Any]:
    try:
        bundle = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CaptainError("import_invalid", f"cannot read {source}: {exc}") from exc
    if not isinstance(bundle, dict) or bundle.get("kind") != "merge-captain-export":
        raise CaptainError("import_invalid", "not a Merge Captain export")
    if bundle.get("pool") != ctx.pool:
        raise CaptainError(
            "import_invalid",
            "the export belongs to another repository or target branch",
            needs_human=True,
        )
    added = sum(
        1 for event in bundle.get("events") or [] if isinstance(event, dict) and ctx.ledger.import_event(event)
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "import",
        "imported": added,
        "note": "Imported approvals still bind to their exact commit, destination and "
        "policy; any that no longer match show as stale. Run `resume` next.",
    }


def mark_durable(ctx: Context, *, by: str, note: str) -> dict[str, Any]:
    if not by.strip():
        raise CaptainError("usage", "--by must name the person establishing persistence")
    marker = ctx.ledger.mark_durable(clean_text(by, 120), clean_text(note, 400))
    return {"schema_version": SCHEMA_VERSION, "kind": "durable_marker", "marker": marker}
