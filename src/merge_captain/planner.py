"""Dry-run planning: assess every discovered change and decide admission.

A plan is a description. It changes nothing in Git, the engine queue or the
ledger, and it grants no authority: ``admit`` means "nothing deterministic
stands in the way", not "approved".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import SCHEMA_VERSION, deps, risk
from .adapters import HostChange, build_adapter
from .context import Context
from .discovery import discover
from .errors import CaptainError
from .gitio import clean_text, is_sha, stable_hash
from .ledger import utc_now
from .records import ADMIT, BLOCKED, HANDED_OFF, HOLD, MERGED, QUEUED, ChangeRecord, Evidence

ACTIVE_ENGINE_STATES = ("waiting", "running", "ready", "attention")


@dataclass
class Plan:
    ctx: Context
    records: list[ChangeRecord]
    report: deps.DependencyReport
    proposed_batch: list[str]
    deferred: list[dict[str, str]]
    engine_jobs: dict[int, dict[str, Any]]
    skipped: dict[str, int]
    warnings: list[str] = field(default_factory=list)
    plan_id: str = ""
    generated_at: str = ""

    def by_id(self) -> dict[str, ChangeRecord]:
        return {record.change_id: record for record in self.records}

    def find(self, token: str) -> ChangeRecord | None:
        """Resolve a change by id, branch, alias, proposal number or SHA prefix.

        A selector that fits more than one change is an error, never a guess.
        """

        number = token.lstrip("#")
        exact = [r for r in self.records if token in (r.change_id, r.branch)]
        matches = exact or [
            record
            for record in self.records
            if token in record.source.get("aliases", [])
            or (number.isdigit() and (record.external or {}).get("number") == int(number))
            or (len(token) >= 7 and record.sha.startswith(token.lower()))
        ]
        if len(matches) > 1:
            raise CaptainError(
                "ambiguous_change",
                f"{token!r} matches {len(matches)} changes; use a change id: "
                + ", ".join(record.change_id for record in matches),
            )
        return matches[0] if matches else None

    def counts(self) -> dict[str, int]:
        result = dict.fromkeys((ADMIT, HOLD, BLOCKED, QUEUED, HANDED_OFF, MERGED), 0)
        for record in self.records:
            result[record.decision] += 1
        return result

    def to_dict(self) -> dict[str, Any]:
        ctx = self.ctx
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": "plan",
            "plan_id": self.plan_id,
            "generated_at": self.generated_at,
            "pool": ctx.pool,
            "repository": {"id": ctx.repository_id, "root": str(ctx.repo), "remote": ctx.remote},
            "target": {"branch": ctx.target_branch, "ref": ctx.target_ref, "sha": ctx.target_sha},
            "policy": {
                "exists": ctx.policy.exists,
                **ctx.trust.to_dict(),
                "freeze": {
                    "active": ctx.policy.freeze_active,
                    "reason": ctx.policy.freeze_reason,
                },
                "max_batch_size": ctx.policy.max_batch_size,
                "publish_mode": ctx.policy.publish_mode,
            },
            "engine": ctx.engine_info,
            "environment": ctx.environment,
            "summary": {
                **self.counts(),
                "discovered": len(self.records),
                "proposed_batch": len(self.proposed_batch),
                "skipped": self.skipped,
            },
            "order": self.report.order,
            "proposed_batch": self.proposed_batch,
            "deferred": self.deferred,
            "dependency_cycles": self.report.cycles,
            "changes": [record.to_dict() for record in self.records],
            "warnings": self.warnings,
            "authorization": {
                "granted": [],
                "note": (
                    "A plan authorizes nothing. Queueing, validating, publishing and "
                    "releasing each need their own explicit instruction."
                ),
            },
        }


def _host_changes(ctx: Context, warnings: list[str]) -> list[HostChange]:
    if "host" not in ctx.policy.sources or ctx.policy.host_adapter == "git":
        return []
    try:
        return build_adapter(ctx.policy, ctx.git, ctx.remote).list_open_changes()
    except CaptainError as exc:
        if exc.code != "host_unavailable":
            raise
        # A host outage must not hide what Git alone can show.
        warnings.append(f"host adapter unavailable, planning from Git refs only: {exc.message}")
        return []


def _engine_jobs(ctx: Context, warnings: list[str]) -> dict[int, dict[str, Any]]:
    """Every active engine job with its pinned commit.

    All of them, not only those on discovered branches: a job nobody assessed
    is exactly what the queue audit has to see.
    """

    if ctx.engine_info.get("health") != "healthy":
        return {}
    status = ctx.engine.status(limit=200)
    compact: dict[int, dict[str, Any]] = {}
    for key in ("recent_jobs", "attention_jobs"):
        for job in status.get(key) or []:
            if isinstance(job, dict) and isinstance(job.get("id"), int):
                compact[job["id"]] = job
    jobs: dict[int, dict[str, Any]] = {}
    for job_id, job in sorted(compact.items()):
        if job.get("state") not in ACTIVE_ENGINE_STATES:
            continue
        detail = ctx.engine.inspect(job_id)
        full = detail.get("job") or {}
        outcome = detail.get("outcome") or {}
        jobs[job_id] = {
            "job_id": job_id,
            "branch": job.get("branch"),
            "state": job.get("state"),
            "status": full.get("status"),
            "head_sha": full.get("head_sha"),
            "auto_deploy": bool(full.get("auto_deploy")),
            "train_id": full.get("train_id") or None,
            "validation_base_sha": full.get("validation_base_sha") or None,
            "combined_sha": full.get("deploy_sha") or full.get("validation_sha") or None,
            "validated_at": full.get("validated_at") or None,
            "reason_code": job.get("reason_code"),
            "outcome_category": outcome.get("category"),
            "retry_command": detail.get("retry_command"),
        }
    if (status.get("counts") or {}).get("attention"):
        warnings.append(
            f"mergetrain reports {status['counts']['attention']} job(s) needing attention"
        )
    return jobs


def _apply_ledger(ctx: Context, records: list[ChangeRecord]) -> None:
    """Attach annotations and approval state recorded for each exact change."""

    by_id = {record.change_id: record for record in records}
    held: dict[str, dict[str, Any] | None] = {}
    approvals_by_branch: dict[str, list[dict[str, Any]]] = {}
    for event in ctx.ledger.events():
        data = event["data"]
        if event["type"] == "annotation":
            record = by_id.get(str(data.get("change_id")))
            if record is None:
                continue
            kind = data.get("kind")
            note = {**data, "by": clean_text(str(data.get("by") or event.get("actor") or ""), 80)}
            if kind == "hold":
                held[record.change_id] = dict(note)
            elif kind == "release-hold":
                held[record.change_id] = None
            elif kind == "review":
                record.evidence.append(
                    Evidence(
                        kind="review",
                        source="annotation",
                        trust="claimed",
                        verdict=str(data.get("verdict") or "pending"),
                        sha=record.sha,
                        current=True,
                        by=note["by"],
                        detail=clean_text(str(data.get("note") or ""), 200),
                    )
                )
            else:
                record.annotations.append(note)
        elif event["type"] == "approval" and data.get("target") == ctx.target_branch:
            approvals_by_branch.setdefault(str(data.get("branch")), []).append(event)
    for change, hold in held.items():
        if hold is not None:
            by_id[change].annotations.append(hold)

    for record in records:
        valid: list[str] = []
        stale: list[dict[str, str]] = []
        for event in ctx.ledger.approvals_for(record.change_id):
            data = event["data"]
            scope = str(data.get("scope"))
            if data.get("policy_hash") != ctx.trust.policy_hash:
                stale.append({"scope": scope, "why": "verification policy changed"})
            elif data.get("destination") != ctx.destination:
                stale.append({"scope": scope, "why": "publication destination changed"})
            elif data.get("source_sha") != record.sha:
                stale.append({"scope": scope, "why": "source commit changed"})
            else:
                valid.append(scope)
        if not valid:
            for event in approvals_by_branch.get(record.branch, []):
                data = event["data"]
                if data.get("change_id") != record.change_id:
                    stale.append(
                        {
                            "scope": str(data.get("scope")),
                            "why": "approval was for an earlier commit "
                            f"{str(data.get('source_sha'))[:12]} of this branch",
                        }
                    )
        state = "approved" if valid else ("stale" if stale else "none")
        record.approval = {"state": state, "scopes": sorted(set(valid)), "stale": stale}


def handoff_stale_reason(ctx: Context, data: dict[str, Any]) -> str | None:
    """Why a hand-off no longer describes what would be published, if it does not."""

    if data.get("policy_hash") != ctx.trust.policy_hash:
        return "the verification policy changed since validation"
    if data.get("destination") != ctx.destination:
        return "the publication destination changed since validation"
    validated = str(data.get("target_sha") or "")
    if not ctx.target_sha or validated == ctx.target_sha:
        return None
    if not is_sha(validated) or ctx.git.resolve(validated) is None:
        return "the validated base commit is no longer available"
    members = [
        str(member.get("source_sha"))
        for member in data.get("members") or []
        if is_sha(str(member.get("source_sha"))) and ctx.git.resolve(str(member["source_sha"]))
    ]
    # Train members landing in turn is the expected progress of a hand-off.
    # Anything else on the target means the tested combination is not what
    # would land any more.
    foreign = ctx.git.foreign_commits(ctx.target_sha, validated, members)
    if foreign:
        return (
            f"{len(foreign)} other commit(s) landed on {ctx.target_branch} since validation"
        )
    return None


def _apply_handoffs(ctx: Context, records: list[ChangeRecord]) -> None:
    """Attach each change's latest hand-off, with whether it still holds."""

    by_id = {record.change_id: record for record in records}
    latest: dict[str, dict[str, Any]] = {}
    for event in ctx.ledger.by_type("publication_handoff"):
        data = event["data"]
        if data.get("target") != ctx.target_branch:
            continue
        for member in data.get("members") or []:
            if member.get("change_id") in by_id:
                latest[str(member["change_id"])] = {**data, "handoff_id": event["id"]}
    reasons: dict[str, str | None] = {}
    for change, data in latest.items():
        identifier = str(data["handoff_id"])
        if identifier not in reasons:
            reasons[identifier] = handoff_stale_reason(ctx, data)
        by_id[change].handoff = {
            "handoff_id": identifier,
            "publisher": data.get("publisher"),
            "validated_target_sha": data.get("target_sha"),
            "combined_sha": data.get("combined_sha"),
            "combined_tree": data.get("combined_tree"),
            "stale": reasons[identifier],
        }


def _equivalence(ctx: Context, records: list[ChangeRecord]) -> None:
    """Detect work the target already contains under different commits."""

    git = ctx.git
    target_sha = str(ctx.target_sha)
    cache: dict[str, dict[str, str]] = {}
    for record in records:
        base = record.base_sha
        if record.merged or not base or base == target_sha or not record.all_files:
            continue
        if base not in cache:
            cache[base] = git.first_parent_patch_ids(base, target_sha)
        patch = git.cumulative_patch_id(base, record.sha)
        if patch and patch in cache[base]:
            record.merged_equivalent = cache[base][patch]
            continue
        duplicates = git.cherry_equivalent(target_sha, record.sha)
        if duplicates:
            record.add_reason(
                "rebase_required",
                f"{len(duplicates)} commit(s) are already on {ctx.target_branch} under other "
                "IDs (a squash-merged prerequisite?); rebase so they are represented once",
            )


def _review_satisfied(record: ChangeRecord) -> bool:
    author = str(record.origin.get("agent") or (record.external or {}).get("author") or "")
    return any(
        item.kind == "review"
        and item.current
        and item.verdict == "pass"
        and item.by
        and item.by != author
        for item in record.evidence
    )


def _decide(
    ctx: Context,
    record: ChangeRecord,
    by_id: dict[str, ChangeRecord],
    report: deps.DependencyReport,
    jobs_by_sha: dict[str, dict[str, Any]],
    jobs_by_branch: dict[str, dict[str, Any]],
) -> None:
    policy = ctx.policy
    add = record.add_reason
    record.admission["wave"] = report.waves.get(record.change_id)

    if record.merged or record.merged_equivalent:
        detail = (
            f"an equivalent patch is already on {ctx.target_branch} "
            f"({str(record.merged_equivalent)[:12]}, squash merge)"
            if record.merged_equivalent
            else f"source commit is already contained in {ctx.target_branch}"
        )
        add("already_merged", detail, severity="info")
        record.queue = {"state": "merged", "job_id": None}
        record.admission["decision"] = MERGED
        return

    job = jobs_by_sha.get(record.sha)
    stale_job = None if job else jobs_by_branch.get(record.branch)
    if stale_job is not None:
        add(
            "stale_queue_entry",
            f"mergetrain job {stale_job['job_id']} holds {str(stale_job['head_sha'])[:12]} for "
            f"this branch, which now points at {record.sha[:12]}; cancel or retry that job "
            "before queueing the new commit",
            needs_human=True,
        )

    if record.base_sha is None:
        add(
            "unrelated_history",
            f"shares no history with {ctx.target_branch}, so what it changes cannot be assessed",
            severity="blocked",
            needs_human=True,
        )
    sync = record.source.get("remote_sync")
    if sync in ("behind", "diverged"):
        add(
            "local_branch_out_of_date",
            f"the local branch is {sync} relative to {ctx.remote}/{record.branch}; "
            "bring them together so one commit is assessed",
        )
    for other_branch in record.diverged_with:
        add(
            "diverged_stack",
            f"shares unlanded commits with {other_branch} without being built on its "
            "current tip; rebase onto it (or land the shared commits first) so each "
            "commit is represented once",
        )
    if policy.freeze_active:
        add(
            "freeze_active",
            f"merge freeze: {policy.freeze_reason or 'no reason given'}",
            needs_human=True,
        )
    if any(record.change_id in cycle for cycle in report.cycles):
        add(
            "circular_dependency",
            "part of a dependency cycle; no order can satisfy it",
            severity="blocked",
            needs_human=True,
        )
    for dep in record.confirmed_dependencies():
        if not dep.resolved:
            add(
                "missing_dependency",
                dep.reason,
                severity="blocked",
                needs_human=True,
            )

    protected = record.risk.get("protected_paths") or []
    if protected:
        approved = "policy-change" in record.approval["scopes"]
        if policy.on_protected_change == "block" or not approved:
            add(
                "protected_path_change",
                "modifies verification or policy path(s): " + ", ".join(protected[:5]),
                severity="blocked" if policy.on_protected_change == "block" else "hold",
                needs_human=True,
            )
    external = record.external or {}
    if external.get("from_fork"):
        add(
            "external_fork",
            "proposed from a fork; untrusted code is not admitted automatically",
            severity="blocked",
            needs_human=True,
        )
    if external.get("draft"):
        add("draft", "the proposal is still a draft")

    kind = record.source["kind"]
    if kind in ("remote", "detached"):
        add(
            "no_local_worktree",
            f"mergetrain needs a clean local worktree for {record.branch}; create one with "
            f"`git worktree add <path> {record.branch}` (or rerun queue with --materialize)",
        )
    elif kind == "local":
        add(
            "no_local_worktree",
            f"branch {record.branch} is not checked out in any worktree; "
            f"`git worktree add <path> {record.branch}` (or rerun queue with --materialize)",
        )
    elif record.source.get("clean") is False:
        add("worktree_dirty", "the worktree has uncommitted changes; commit a clean HEAD first")

    ordered = ctx.processing == "ordered"
    chain: list[str] = []
    for dep in record.confirmed_dependencies():
        other = by_id.get(dep.on) if dep.resolved else None
        if other is None or dep.satisfied or other.decision == MERGED:
            continue
        other_job = jobs_by_sha.get(other.sha)
        if other_job and other_job.get("state") == "attention":
            add(
                "prerequisite_failed",
                f"prerequisite {other.branch} failed in the queue (job {other_job['job_id']}); "
                "this change waits until it is repaired and lands",
            )
        elif other.decision in (HOLD, BLOCKED):
            add("prerequisite_not_ready", f"prerequisite {other.branch} is not admissible yet")
        elif ordered:
            # Ordered processing never lets a later submission pass an earlier
            # unresolved one, so a chain may be queued in dependency order.
            chain.append(other.change_id)
        else:
            add(
                "prerequisite_pending",
                f"prerequisite {other.branch} must land first; batch failure isolation "
                "cannot separate a stacked change from its prerequisite",
            )
    record.admission["requires_queued"] = chain

    level = str(record.risk["level"])
    if level in policy.require_approval and "queue" not in record.approval["scopes"]:
        if record.approval["state"] == "stale":
            why = "; ".join(item["why"] for item in record.approval["stale"][:2])
            add("approval_stale", f"earlier approval no longer applies ({why})", needs_human=True)
        else:
            add(
                "approval_required",
                f"{level}-risk change needs a recorded queue approval",
                needs_human=True,
            )
    current_reviews = [e for e in record.evidence if e.kind == "review" and e.current]
    if any(e.verdict in ("concerns", "fail") for e in current_reviews):
        add("changes_requested", "a current review raised concerns", needs_human=True)
    elif level in policy.require_review and not _review_satisfied(record):
        add(
            "review_required",
            f"{level}-risk change needs an independent passing review of {record.sha[:12]}",
        )
    if any(
        e.kind == "validation" and e.trust == "verified" and e.current and e.verdict == "fail"
        for e in record.evidence
    ):
        add("checks_failing", "a host check failed for this exact commit")
    for note in record.annotations:
        if note.get("kind") == "hold":
            add("held", f"held by {note.get('by') or 'an agent'}: {note.get('reason') or ''}")

    handoff = record.handoff
    if handoff and handoff["stale"]:
        add(
            "handoff_stale",
            f"an earlier hand-off no longer holds ({handoff['stale']}); validate again",
            severity="info",
        )
    elif handoff:
        add(
            "handed_off",
            f"validated and handed to the {handoff['publisher']}; nothing more to do here "
            "unless the hand-off goes stale",
            severity="info",
        )

    reasons = record.admission["reasons"]
    if any(item["severity"] == "blocked" for item in reasons):
        underlying = BLOCKED
    elif any(item["severity"] == "hold" for item in reasons):
        underlying = HOLD
    else:
        underlying = ADMIT
    record.admission["underlying"] = underlying
    if job is not None:
        record.queue = {
            "state": job["state"],
            "job_id": job["job_id"],
            "status": job["status"],
            "auto_deploy": job["auto_deploy"],
            "train_id": job["train_id"],
            "outcome_category": job["outcome_category"],
            "retry_command": job["retry_command"],
        }
        record.admission["decision"] = QUEUED
    elif handoff and not handoff["stale"] and underlying == ADMIT:
        record.queue = {"state": "handed_off", "job_id": None}
        record.admission["decision"] = HANDED_OFF
    else:
        record.admission["decision"] = underlying


def build_plan(ctx: Context) -> Plan:
    warnings = list(ctx.warnings)
    if not ctx.policy.exists:
        warnings.append("no .merge-captain.yaml: using built-in defaults; inspection only")
    elif not ctx.trust.trusted:
        warnings.append("policy is not trusted: " + "; ".join(ctx.trust.problems))
    if ctx.environment["durability"] == "ephemeral":
        warnings.append(ctx.environment["note"])

    discovery = discover(ctx, _host_changes(ctx, warnings))
    records = discovery.records
    warnings += discovery.warnings
    if ctx.ledger.skipped_lines:
        warnings.append(f"{ctx.ledger.skipped_lines} unreadable ledger line(s) were ignored")

    _apply_ledger(ctx, records)
    _apply_handoffs(ctx, records)
    _equivalence(ctx, records)
    for record in records:
        if record.merged_equivalent:
            record.merged = True
    report = deps.analyze(ctx, records)
    for record in records:
        risk.assess(record, ctx.policy)

    jobs = _engine_jobs(ctx, warnings)
    jobs_by_sha: dict[str, dict[str, Any]] = {}
    for job in jobs.values():
        if job.get("head_sha"):
            jobs_by_sha.setdefault(str(job["head_sha"]), job)
    # A job filed under any of a record's names, but pinned to another commit.
    jobs_by_branch: dict[str, dict[str, Any]] = {}
    for record in records:
        names = {record.branch, *record.source.get("aliases", [])}
        for job in jobs.values():
            if job.get("branch") in names and job.get("head_sha") != record.sha:
                jobs_by_branch.setdefault(record.branch, job)

    by_id = {record.change_id: record for record in records}
    decided: set[str] = set()
    for change in report.order:
        _decide(ctx, by_id[change], by_id, report, jobs_by_sha, jobs_by_branch)
        decided.add(change)
    for record in records:
        if record.change_id not in decided:
            _decide(ctx, record, by_id, report, jobs_by_sha, jobs_by_branch)

    batch: list[str] = []
    deferred: list[dict[str, str]] = []
    chosen: set[str] = set()
    limit = ctx.policy.max_batch_size
    for change in report.order:
        record = by_id[change]
        if record.decision != ADMIT:
            continue
        missing = [
            other
            for other in record.admission.get("requires_queued", [])
            if other not in chosen and by_id[other].decision != QUEUED
        ]
        if missing:
            deferred.append({"change_id": change, "reason": "its prerequisite is not in the batch"})
            continue
        if len(batch) >= limit:
            deferred.append(
                {"change_id": change, "reason": f"admission.max_batch_size={limit} reached"}
            )
            continue
        if ctx.policy.on_suspected == "serialize":
            clash = next(
                (
                    dep.on
                    for dep in record.dependencies
                    if dep.confidence == "suspected" and dep.on in chosen
                ),
                None,
            )
            if clash:
                deferred.append(
                    {
                        "change_id": change,
                        "reason": f"suspected interaction with {by_id[clash].branch}; "
                        "serialized into a later batch",
                    }
                )
                continue
        batch.append(change)
        chosen.add(change)

    plan = Plan(
        ctx=ctx,
        records=records,
        report=report,
        proposed_batch=batch,
        deferred=deferred,
        engine_jobs=jobs,
        skipped=discovery.skipped,
        warnings=warnings,
        generated_at=utc_now(),
    )
    plan.plan_id = "plan_" + stable_hash(
        str(ctx.target_sha),
        ctx.trust.policy_hash,
        *sorted(f"{record.change_id}:{record.decision}" for record in records),
    )[:16]
    return plan


def audit_trains(plan: Plan) -> list[dict[str, Any]]:
    """Check queued work against the plan before validation or publication.

    The engine validates the combined tree; this catches what the engine cannot
    know: a queued job nobody assessed, one that policy blocks, or a stacked
    change whose prerequisite is not landing with it.
    """

    findings: list[dict[str, Any]] = []
    by_sha = {record.sha: record for record in plan.records}
    by_id = plan.by_id()
    seen: set[str] = set()
    for job in plan.engine_jobs.values():
        if job["state"] not in ("waiting", "ready", "running"):
            continue
        head = str(job.get("head_sha"))
        if head in seen:
            findings.append(
                {
                    "code": "duplicate_queue_member",
                    "job_id": job["job_id"],
                    "branch": job["branch"],
                    "detail": f"commit {head[:12]} is queued more than once",
                }
            )
            continue
        seen.add(head)
        record = by_sha.get(head)
        if record is None:
            findings.append(
                {
                    "code": "unassessed_queue_member",
                    "job_id": job["job_id"],
                    "branch": job["branch"],
                    "detail": "queued commit does not match any assessed change "
                    "(the branch moved, or it is outside discovery.include)",
                }
            )
            continue
        if record.admission.get("underlying") in (HOLD, BLOCKED):
            codes = [
                item["code"]
                for item in record.admission["reasons"]
                if item["severity"] in ("hold", "blocked")
                # Worktree state is the engine's check at enqueue; prerequisites
                # are judged by the dependency check below.
                and item["code"] not in ("no_local_worktree", "worktree_dirty")
                and not item["code"].startswith("prerequisite_")
            ]
            if codes:
                findings.append(
                    {
                        "code": "unadmitted_queue_member",
                        "job_id": job["job_id"],
                        "branch": job["branch"],
                        "change_id": record.change_id,
                        "detail": "queued change does not pass admission: " + ", ".join(codes),
                    }
                )
        for dep in record.confirmed_dependencies():
            other = by_id.get(dep.on) if dep.resolved else None
            if other is None or dep.satisfied or other.decision == MERGED:
                continue
            same_train = (
                job.get("train_id")
                and other.queue.get("train_id") == job.get("train_id")
                and other.queue.get("state") == "ready"
            )
            ordered_ok = plan.ctx.processing == "ordered" and other.decision == QUEUED
            if not same_train and not ordered_ok:
                findings.append(
                    {
                        "code": "dependent_without_prerequisite",
                        "job_id": job["job_id"],
                        "branch": job["branch"],
                        "change_id": record.change_id,
                        "detail": f"contains the commits of unlanded prerequisite {other.branch}, "
                        "which is not part of the same validated train",
                    }
                )
    return findings


def validation_notes(plan: Plan) -> list[dict[str, Any]]:
    """Non-blocking facts about validated work that a reader should not miss."""

    notes: list[dict[str, Any]] = []
    target_sha = plan.ctx.target_sha
    for job in plan.engine_jobs.values():
        base = job.get("validation_base_sha")
        if job["state"] == "ready" and base and target_sha and base != target_sha:
            notes.append(
                {
                    "code": "target_moved_since_validation",
                    "job_id": job["job_id"],
                    "branch": job["branch"],
                    "detail": f"validated on {str(base)[:12]}, but {plan.ctx.target_branch} is "
                    f"now {target_sha[:12]}; the earlier result is not evidence for the new "
                    "base. The engine reassembles and re-runs the gates before any push.",
                }
            )
    return notes


def handoff_overview(ctx: Context) -> list[dict[str, Any]]:
    """Progress of each hand-off for this pool, read from the target itself."""

    git = ctx.git
    overview: list[dict[str, Any]] = []
    for event in ctx.ledger.by_type("publication_handoff"):
        data = event["data"]
        if data.get("target") != ctx.target_branch or not ctx.target_sha:
            continue
        members = [m for m in data.get("members") or [] if isinstance(m, dict)]
        landed = [
            m
            for m in members
            if is_sha(str(m.get("source_sha")))
            and git.resolve(str(m["source_sha"]))
            and git.is_ancestor(str(m["source_sha"]), ctx.target_sha)
        ]
        stale = handoff_stale_reason(ctx, data)
        # The tree is the one check that does not depend on how the publisher
        # shaped history: same content as validated, or not.
        tree_matches = git.tree_of(ctx.target_sha) == data.get("combined_tree")
        if tree_matches:
            state = "published_as_validated"
        elif len(landed) == len(members) and not stale:
            state = "published_differs_from_validated"
        elif stale:
            state = "stale"
        elif landed:
            state = "in_progress"
        else:
            state = "awaiting_publication"
        overview.append(
            {
                "handoff_id": event["id"],
                "at": event["ts"],
                "publisher": data.get("publisher"),
                "state": state,
                "members": len(members),
                "landed": len(landed),
                "stale_reason": stale,
                "validated_target_sha": data.get("target_sha"),
                "combined_tree": data.get("combined_tree"),
                "needs_human": state == "published_differs_from_validated",
            }
        )
    return overview[-10:]
