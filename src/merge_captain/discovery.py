"""Discover outstanding changes and normalize them into change records.

Sources: Git worktrees, local branches, remote-tracking branches, recorded
agent handoffs and (optionally) a host adapter's open proposals. Records are
deduplicated by ``(repository, target, exact source commit)``.

Discovery only describes. Finding a change, a green check or a mergeable diff
never grants permission to queue, validate or publish it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .adapters import HostChange
from .context import Context
from .gitio import clean_text, is_safe_name, is_sha
from .records import ChangeRecord, Evidence, change_id

MAX_LISTED_FILES = 200
_DEPENDS_RE = re.compile(r"^\s*depends-on\s*:\s*(\S.*?)\s*$", re.IGNORECASE | re.MULTILINE)
_REF_RE = re.compile(r"^[A-Za-z0-9_./#-]{1,200}$")


def parse_declared_dependencies(text: str) -> list[str]:
    """Extract ``Depends-On:`` references from untrusted proposal text.

    Only a strictly shaped token is accepted; the rest of the text is ignored.
    """

    found: list[str] = []
    for match in _DEPENDS_RE.finditer(text or ""):
        token = match.group(1).split()[0].strip(",;")
        if _REF_RE.match(token) and token not in found:
            found.append(token)
    return found


@dataclass
class _Draft:
    sha: str
    local_branches: set[str] = field(default_factory=set)
    remote_branches: set[str] = field(default_factory=set)
    worktree: str | None = None
    worktree_branch: str | None = None
    sources: set[str] = field(default_factory=set)
    host: HostChange | None = None
    stacked_on: str | None = None
    handoff: dict[str, Any] | None = None


@dataclass
class DiscoveryResult:
    records: list[ChangeRecord]
    skipped: dict[str, int]
    warnings: list[str]


def discover(ctx: Context, host_changes: list[HostChange] | None = None) -> DiscoveryResult:
    git, policy = ctx.git, ctx.policy
    target = ctx.target_branch
    target_sha = ctx.target_sha
    skipped = {
        "merged": 0,
        "filtered": 0,
        "unavailable": 0,
        "other_target": 0,
        "superseded": 0,
        "unsafe_name": 0,
        "over_limit": 0,
    }
    warnings: list[str] = []
    if target_sha is None:
        return DiscoveryResult([], skipped, ["target branch does not resolve; nothing discovered"])

    drafts: dict[str, _Draft] = {}

    def draft(sha: str) -> _Draft:
        return drafts.setdefault(sha, _Draft(sha=sha))

    def selected(branch: str) -> bool:
        if branch == target:
            return False
        if not is_safe_name(branch):
            # Never handed to Git or the engine as an argument.
            skipped["unsafe_name"] += 1
            return False
        if not policy.branch_selected(branch):
            skipped["filtered"] += 1
            return False
        return True

    # Worktrees are always mapped: the engine needs one clean live worktree per
    # branch to capture the exact commits, whichever source found the change.
    worktree_of: dict[str, str] = {}
    for worktree in git.worktrees():
        if worktree.missing:
            # A deleted worktree directory: the branch has no usable checkout.
            continue
        if worktree.branch and not worktree.bare:
            worktree_of[worktree.branch] = str(worktree.path)
            if "worktrees" in policy.sources and is_sha(worktree.head):
                if selected(worktree.branch):
                    entry = draft(worktree.head)
                    entry.local_branches.add(worktree.branch)
                    entry.sources.add("worktree")

    local = {
        name.removeprefix("refs/heads/"): sha for name, sha in git.refs("refs/heads/").items()
    }
    if "local-branches" in policy.sources:
        for branch, sha in local.items():
            if selected(branch):
                entry = draft(sha)
                entry.local_branches.add(branch)
                entry.sources.add("local-branch")

    remote_prefix = f"refs/remotes/{ctx.remote}/"
    remote_tips = {
        name.removeprefix(remote_prefix): sha for name, sha in git.refs(remote_prefix).items()
    }
    if "remote-branches" in policy.sources:
        for branch, sha in remote_tips.items():
            if branch == "HEAD" or not selected(branch):
                continue
            if branch in local and local[branch] != sha:
                # One record per branch name: the local branch is what the
                # engine would capture. Its relation to the remote copy is
                # reported on that record instead of as a second change.
                continue
            entry = draft(sha)
            entry.remote_branches.add(branch)
            entry.sources.add("remote-branch")

    if "handoffs" in policy.sources:
        for event in ctx.ledger.by_type("handoff"):
            data = event["data"]
            sha = str(data.get("sha") or "")
            if data.get("target") != target or not is_sha(sha):
                continue
            if git.resolve(sha) is None:
                skipped["unavailable"] += 1
                continue
            branch = str(data.get("branch") or "")
            if branch in local and local[branch] != sha:
                # The branch has moved on: this handoff described an earlier
                # commit, which is not a change of its own any more.
                skipped["superseded"] += 1
                continue
            entry = draft(sha)
            entry.handoff = {**data, "handoff_id": event["id"], "ts": event["ts"]}
            entry.sources.add("handoff")
            if branch and local.get(branch) == sha:
                entry.local_branches.add(branch)

    branch_heads = dict(local)
    for change in host_changes or []:
        if change.base_ref != target:
            # A proposal against another candidate's branch is a stacked
            # proposal for this pool; anything else belongs to another pool.
            if change.base_ref not in branch_heads and not any(
                change.base_ref in item.remote_branches for item in drafts.values()
            ):
                skipped["other_target"] += 1
                continue
        if git.resolve(change.head_sha) is None:
            skipped["unavailable"] += 1
            warnings.append(
                f"proposal #{change.number} head {change.head_sha[:12]} is not fetched locally"
            )
            continue
        if not change.from_fork and not is_safe_name(change.head_ref):
            skipped["unsafe_name"] += 1
            continue
        local_tip = None if change.from_fork else local.get(change.head_ref)
        # A proposal whose local branch has moved describes the local change;
        # its reviews and checks stay tied to the commit they were made for.
        entry = draft(local_tip or change.head_sha)
        entry.host = change
        entry.sources.add("host")
        if change.base_ref != target:
            entry.stacked_on = change.base_ref
        if local_tip:
            entry.local_branches.add(change.head_ref)
        elif not change.from_fork:
            entry.remote_branches.add(change.head_ref)

    submissions = ctx.ledger.submissions()
    records: list[ChangeRecord] = []
    for sha in sorted(drafts, key=lambda item: (git.commit_time(item), item)):
        entry = drafts[sha]
        identifier = change_id(ctx.repository_id, target, sha)
        merged = git.is_ancestor(sha, target_sha)
        tracked = entry.handoff is not None or entry.host is not None or identifier in submissions
        if merged and not tracked:
            # A plain branch already contained in the target needs no report.
            skipped["merged"] += 1
            continue
        records.append(_record(ctx, entry, identifier, merged, worktree_of, remote_tips))
    # Oldest work first, then by name, so the proposed order is reproducible.
    records.sort(key=lambda record: (git.commit_time(record.sha), record.branch))

    limit = policy.max_candidates
    if len(records) > limit:
        # Never a silent cap: the overflow is counted and reported.
        skipped["over_limit"] = len(records) - limit
        warnings.append(
            f"{len(records) - limit} candidate(s) beyond limits.max_candidates={limit} "
            "were not assessed; narrow discovery.include or raise the limit"
        )
        records = records[:limit]
    return DiscoveryResult(records, skipped, warnings)


def _record(
    ctx: Context,
    entry: _Draft,
    identifier: str,
    merged: bool,
    worktree_of: dict[str, str],
    remote_tips: dict[str, str],
) -> ChangeRecord:
    git, policy = ctx.git, ctx.policy
    target_sha = str(ctx.target_sha)
    sha = entry.sha

    with_worktree = sorted(b for b in entry.local_branches if b in worktree_of)
    local_only = sorted(entry.local_branches - set(with_worktree))
    remote_only = sorted(entry.remote_branches - entry.local_branches)
    if with_worktree:
        branch, kind = with_worktree[0], "worktree"
    elif local_only:
        branch, kind = local_only[0], "local"
    elif remote_only:
        branch, kind = remote_only[0], "remote"
    else:
        branch, kind = (entry.host.head_ref if entry.host else sha[:12]), "detached"
    worktree = worktree_of.get(branch) if kind == "worktree" else None
    clean: bool | None = None
    if worktree is not None:
        clean = git.is_clean(Path(worktree))
    aliases = sorted((entry.local_branches | entry.remote_branches) - {branch})
    sync: str | None = None
    remote_tip = remote_tips.get(branch) if kind in ("worktree", "local") else None
    if remote_tip:
        if remote_tip == sha:
            sync = "in_sync"
        elif git.is_ancestor(remote_tip, sha):
            sync = "ahead"
        elif git.is_ancestor(sha, remote_tip):
            sync = "behind"
        else:
            sync = "diverged"

    base = git.merge_base(sha, target_sha)
    files: list[str] = []
    added = deleted = 0
    if base and not merged:
        files = git.changed_files(base, sha)
        added, deleted = git.diff_stat(base, sha)

    record = ChangeRecord(
        change_id=identifier,
        repository={"id": ctx.repository_id, "remote": ctx.remote},
        target={"branch": ctx.target_branch, "sha": target_sha},
        source={
            "branch": branch,
            "sha": sha,
            "kind": kind,
            "worktree": worktree,
            "clean": clean,
            "aliases": aliases,
            "remote_sync": sync,
        },
        base_sha=base,
        changed_files=files[:MAX_LISTED_FILES],
        changed_files_total=len(files),
        stats={"files": len(files), "insertions": added, "deletions": deleted},
        components=policy.components_for(files),
        discovered_via=sorted(entry.sources),
        all_files=files,
        merged=merged,
        stacked_on=entry.stacked_on,
    )

    declared: list[str] = []
    if base and not merged:
        declared += git.trailers(base, sha, policy.dependency_trailer)
    title = ""
    if entry.handoff:
        handoff = entry.handoff
        title = clean_text(str(handoff.get("task") or ""), 160)
        record.origin = {
            "agent": clean_text(str(handoff.get("agent") or ""), 80),
            "task": title,
            "handoff_id": handoff.get("handoff_id"),
        }
        declared += [str(item) for item in handoff.get("depends_on") or []]
        for claim in handoff.get("tests") or []:
            record.evidence.append(
                Evidence(
                    kind="validation",
                    source="handoff",
                    trust="claimed",
                    verdict=str(claim.get("verdict") or "pass"),
                    sha=sha,
                    current=True,
                    by=record.origin["agent"],
                    detail=clean_text(str(claim.get("command") or ""), 160),
                )
            )
    if entry.host:
        host = entry.host
        title = title or host.title
        record.external = {
            "host": "github" if policy.host_adapter == "github" else policy.host_adapter,
            "number": host.number,
            "url": host.url,
            "title": host.title,
            "author": host.author,
            "base_ref": host.base_ref,
            "draft": host.draft,
            "from_fork": host.from_fork,
        }
        declared += parse_declared_dependencies(host.body)
        if entry.stacked_on:
            declared.append(entry.stacked_on)
        for review in host.reviews:
            verdict = {"APPROVED": "pass", "CHANGES_REQUESTED": "concerns"}.get(
                str(review.get("state")), "pending"
            )
            record.evidence.append(
                Evidence(
                    kind="review",
                    source="host",
                    trust="verified",
                    verdict=verdict,
                    sha=str(review.get("sha") or ""),
                    current=review.get("sha") == sha,
                    by=str(review.get("by") or ""),
                )
            )
        for check in host.checks:
            if check.get("status") != "completed":
                verdict = "pending"
            elif check.get("conclusion") in {"success", "neutral", "skipped"}:
                verdict = "pass"
            else:
                verdict = "fail"
            record.evidence.append(
                Evidence(
                    kind="validation",
                    source="host",
                    trust="verified",
                    verdict=verdict,
                    sha=str(check.get("sha") or ""),
                    current=check.get("sha") == sha,
                    detail=str(check.get("name") or ""),
                )
            )
    record.title = title or git.subject(sha)
    seen: list[str] = []
    for item in declared:
        token = item.strip()
        if _REF_RE.match(token) and token not in seen:
            seen.append(token)
    record.declared_dependencies = seen
    return record
