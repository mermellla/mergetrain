"""Dependency analysis between discovered changes.

Two kinds of edge are kept strictly apart:

* **confirmed**: Git ancestry (a branch built on another), an explicit
  ``Depends-On`` declaration, or a proposal stacked on another's branch. These
  decide order and admission.
* **suspected**: overlapping files, migrations, lockfiles, shared configuration
  or API contracts touched by both. These inform risk and review; they never
  prove a dependency, and their absence never proves independence.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations

from .context import Context
from .policy import any_match
from .records import ChangeRecord, Dependency


@dataclass
class DependencyReport:
    cycles: list[list[str]]
    waves: dict[str, int | None]
    order: list[str]


def _resolve_reference(
    token: str, records: list[ChangeRecord], owner: ChangeRecord
) -> ChangeRecord | None:
    token_l = token.lstrip("#")
    for record in records:
        if record is owner:
            continue
        names = {record.branch, *record.source.get("aliases", [])}
        number = (record.external or {}).get("number")
        if (
            token == record.change_id
            or token in names
            or (token_l.isdigit() and number == int(token_l))
            or (len(token) >= 7 and record.sha.startswith(token.lower()))
        ):
            return record
    return None


def analyze(ctx: Context, records: list[ChangeRecord]) -> DependencyReport:
    git, policy = ctx.git, ctx.policy
    target_sha = str(ctx.target_sha)
    live = [record for record in records if not record.merged]
    by_id = {record.change_id: record for record in records}

    # -- confirmed: ancestry (stacked branches) -------------------------------
    unique: dict[str, set[str]] = {
        record.change_id: set(git.commits_between(target_sha, record.sha)) for record in live
    }
    for record in live:
        ancestors = [
            other
            for other in live
            if other is not record and other.sha in unique[record.change_id]
        ]
        # Keep direct prerequisites only, so each one is represented once.
        direct = [
            a
            for a in ancestors
            if not any(b is not a and a.sha in unique[b.change_id] for b in ancestors)
        ]
        for other in direct:
            record.dependencies.append(
                Dependency(
                    on=other.change_id,
                    on_branch=other.branch,
                    kind="ancestry",
                    confidence="confirmed",
                    reason=f"{record.branch} is built on {other.branch}",
                )
            )

    # -- confirmed: explicit declarations --------------------------------------
    for record in live:
        for token in record.declared_dependencies:
            declared = _resolve_reference(token, records, record)
            kind = "stacked-proposal" if token == record.stacked_on else "explicit"
            if declared is not None:
                if any(dep.on == declared.change_id for dep in record.confirmed_dependencies()):
                    continue
                record.dependencies.append(
                    Dependency(
                        on=declared.change_id,
                        on_branch=declared.branch,
                        kind=kind,
                        confidence="confirmed",
                        reason=f"declared dependency on {token}",
                        satisfied=declared.merged,
                    )
                )
                continue
            # Not a live candidate: satisfied if it names something on the target.
            sha = git.resolve(f"refs/heads/{token}") or git.resolve(
                f"refs/remotes/{ctx.remote}/{token}"
            )
            if sha is None and len(token) >= 7 and all(c in "0123456789abcdef" for c in token):
                sha = git.resolve(token)
            satisfied = sha is not None and git.is_ancestor(sha, target_sha)
            record.dependencies.append(
                Dependency(
                    on=token,
                    kind=kind,
                    confidence="confirmed",
                    reason=(
                        f"declared dependency on {token} (already on the target)"
                        if satisfied
                        else f"declared dependency on {token} cannot be resolved"
                    ),
                    resolved=satisfied,
                    satisfied=satisfied,
                )
            )

    # -- suspected: shared surfaces ---------------------------------------------
    confirmed_pairs = {
        frozenset((record.change_id, dep.on))
        for record in live
        for dep in record.confirmed_dependencies()
    }
    categories = {
        name: patterns for name, patterns in policy.suspect_paths.items() if patterns
    }
    touched = {
        record.change_id: {
            name
            for name, patterns in categories.items()
            if any(any_match(path, patterns) for path in record.all_files)
        }
        for record in live
    }
    for left, right in combinations(live, 2):
        if frozenset((left.change_id, right.change_id)) in confirmed_pairs:
            continue
        if left.sha in unique[right.change_id] or right.sha in unique[left.change_id]:
            # Already related through the stack; shared files are expected.
            continue
        common = unique[left.change_id] & unique[right.change_id]
        for other in live:
            # Siblings built on a common prerequisite share its commits by
            # design; that prerequisite is a change of its own and lands first.
            if other.sha in common:
                common = common - unique[other.change_id]
        if common:
            # Neither is built on the other's tip, yet they carry the same
            # unlanded commits (a branch built on an earlier state of another).
            # Landing either one would land part of the other's work.
            left.diverged_with.append(right.branch)
            right.diverged_with.append(left.branch)
            continue
        notes: list[str] = []
        shared = sorted(set(left.all_files) & set(right.all_files))
        if shared:
            preview = ", ".join(shared[:3]) + (" …" if len(shared) > 3 else "")
            notes.append(f"{len(shared)} shared file(s): {preview}")
        for name in sorted(touched[left.change_id] & touched[right.change_id]):
            notes.append(f"both touch {name.replace('_', ' ')}")
        if not notes:
            continue
        kind = "overlapping-files" if shared else "shared-surface"
        for record, other in ((left, right), (right, left)):
            record.dependencies.append(
                Dependency(
                    on=other.change_id,
                    on_branch=other.branch,
                    kind=kind,
                    confidence="suspected",
                    reason="; ".join(notes),
                )
            )
    for record in live:
        for note in record.annotations:
            if note.get("kind") != "suspect-dependency":
                continue
            flagged = _resolve_reference(str(note.get("on") or ""), records, record)
            if flagged is not None:
                record.dependencies.append(
                    Dependency(
                        on=flagged.change_id,
                        on_branch=flagged.branch,
                        kind="agent-suspected",
                        confidence="suspected",
                        reason=str(note.get("reason") or "flagged by an agent"),
                    )
                )

    # -- graph: cycles, waves and a deterministic order -------------------------
    edges: dict[str, set[str]] = {record.change_id: set() for record in live}
    for record in live:
        for dep in record.confirmed_dependencies():
            prerequisite = by_id.get(dep.on)
            if dep.resolved and prerequisite is not None and not prerequisite.merged:
                edges[record.change_id].add(prerequisite.change_id)

    cycles = _cycles(edges)
    in_cycle = {node for cycle in cycles for node in cycle}
    waves: dict[str, int | None] = {}

    def wave(node: str, trail: tuple[str, ...] = ()) -> int | None:
        if node in in_cycle:
            return None
        if node in waves:
            return waves[node]
        depth = 0
        for prerequisite in edges[node]:
            below = wave(prerequisite, (*trail, node))
            if below is None:
                waves[node] = None
                return None
            depth = max(depth, below + 1)
        waves[node] = depth
        return depth

    for node in edges:
        waves[node] = wave(node)

    position = {record.change_id: index for index, record in enumerate(live)}
    order = sorted(
        (node for node in edges if waves[node] is not None),
        key=lambda node: (waves[node], position[node]),
    )
    return DependencyReport(cycles=cycles, waves=waves, order=order)


def _cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected components with more than one node, or a self-loop."""

    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    result: list[list[str]] = []
    counter = 0

    def visit(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for target in edges.get(node, ()):
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in edges.get(node, ()):
                result.append(sorted(component))

    for node in sorted(edges):
        if node not in index:
            visit(node)
    return sorted(result)
