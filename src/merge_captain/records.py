"""The normalized, host-independent change record.

One record describes one exact proposal: a source commit for a target branch
of a repository. Identity is ``(repository, target, source commit)``; a new
commit on the same branch is a *different* change with no inherited approval.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from . import SCHEMA_VERSION
from .gitio import stable_hash

# Admission decisions, from "nothing to do" to "a person must act".
ADMIT = "admit"
HOLD = "hold"
BLOCKED = "blocked"
QUEUED = "queued"
MERGED = "merged"
# Validated here and handed to an external publisher (publish.mode: handoff).
HANDED_OFF = "handed_off"


def change_id(repository_id: str, target: str, source_sha: str) -> str:
    return "chg_" + stable_hash(repository_id, target, source_sha)[:20]


@dataclass
class Reason:
    code: str
    detail: str
    severity: str = "hold"  # blocked | hold | info
    needs_human: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Dependency:
    on: str  # change id when resolved, otherwise the declared reference
    kind: str  # ancestry | explicit | stacked-pr | overlap | migrations | ...
    confidence: str  # confirmed | suspected
    reason: str
    on_branch: str | None = None
    resolved: bool = True
    satisfied: bool = False  # the prerequisite is already on the target

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Evidence:
    kind: str  # review | validation
    source: str  # host | handoff | annotation | engine
    trust: str  # verified | claimed
    verdict: str  # pass | fail | concerns | pending
    sha: str  # the exact commit the evidence is about
    current: bool  # True only when ``sha`` is this record's source commit
    by: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChangeRecord:
    change_id: str
    repository: dict[str, Any]
    target: dict[str, Any]  # branch, sha
    source: dict[str, Any]  # branch, sha, kind, worktree, clean, aliases
    base_sha: str | None
    title: str = ""
    external: dict[str, Any] | None = None
    dependencies: list[Dependency] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    changed_files_total: int = 0
    stats: dict[str, int] = field(default_factory=dict)
    components: list[str] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    risk: dict[str, Any] = field(default_factory=lambda: {"level": "low", "reasons": []})
    approval: dict[str, Any] = field(default_factory=lambda: {"state": "none", "scopes": []})
    queue: dict[str, Any] = field(default_factory=lambda: {"state": "not_queued", "job_id": None})
    origin: dict[str, Any] = field(default_factory=dict)
    discovered_via: list[str] = field(default_factory=list)
    admission: dict[str, Any] = field(
        default_factory=lambda: {"decision": HOLD, "reasons": [], "wave": None}
    )
    # Working fields used while planning; not part of the serialized record.
    declared_dependencies: list[str] = field(default_factory=list)
    all_files: list[str] = field(default_factory=list)
    merged: bool = False
    merged_equivalent: str | None = None
    stacked_on: str | None = None
    diverged_with: list[str] = field(default_factory=list)
    handoff: dict[str, Any] | None = None
    annotations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def sha(self) -> str:
        return str(self.source["sha"])

    @property
    def branch(self) -> str:
        return str(self.source["branch"])

    @property
    def decision(self) -> str:
        return str(self.admission["decision"])

    def confirmed_dependencies(self) -> list[Dependency]:
        return [dep for dep in self.dependencies if dep.confidence == "confirmed"]

    def add_reason(
        self, code: str, detail: str, *, severity: str = "hold", needs_human: bool = False
    ) -> None:
        reasons: list[dict[str, Any]] = self.admission["reasons"]
        if not any(item["code"] == code and item["detail"] == detail for item in reasons):
            reasons.append(Reason(code, detail, severity, needs_human).to_dict())

    def reason_codes(self) -> list[str]:
        return [str(item["code"]) for item in self.admission["reasons"]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "change_id": self.change_id,
            "title": self.title,
            "repository": self.repository,
            "target": self.target,
            "source": self.source,
            "base_sha": self.base_sha,
            "external": self.external,
            "dependencies": [dep.to_dict() for dep in self.dependencies],
            "changed_files": self.changed_files,
            "changed_files_total": self.changed_files_total,
            "stats": self.stats,
            "components": self.components,
            "evidence": [item.to_dict() for item in self.evidence],
            "risk": self.risk,
            "approval": self.approval,
            "queue": self.queue,
            "origin": self.origin,
            "discovered_via": self.discovered_via,
            "admission": self.admission,
            "handoff": self.handoff,
        }
