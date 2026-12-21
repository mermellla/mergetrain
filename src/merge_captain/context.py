"""Resolve one merge pool: a repository, its target branch and their policy."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import environment
from .engine import MINIMUM_ENGINE, SUPPORTED_CONTRACTS, Engine, parse_version
from .errors import CaptainError
from .gitio import Git, is_safe_name, normalize_remote_url, stable_hash
from .ledger import Ledger
from .policy import POLICY_FILE, Policy, PolicyTrust, evaluate_trust, load_policy

DEFAULT_ENGINE_CONFIG = ".mergetrain.yaml"


@dataclass
class Context:
    repo: Path
    git: Git
    policy: Policy
    trust: PolicyTrust
    engine: Engine
    ledger: Ledger
    engine_info: dict[str, Any]
    target_branch: str
    remote: str
    target_ref: str | None
    target_sha: str | None
    push_refs: list[str]
    repository_id: str
    destination: str
    processing: str
    environment: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    # None: the remote was read. Otherwise why the target may be stale.
    stale_target: str | None = None

    @property
    def pool(self) -> dict[str, str]:
        """Independent merge pool key: one queue per repository and target."""

        return {"repository": self.repository_id, "target": self.target_branch}

    def require_mutation_allowed(self, action: str) -> None:
        """Fail closed before any state change when policy or engine is unsure."""

        if not self.policy.exists:
            raise CaptainError(
                "policy_missing",
                f"`{action}` needs {POLICY_FILE} committed on {self.target_branch}; "
                "inspection modes work without it",
                needs_human=True,
            )
        if not self.trust.trusted:
            raise CaptainError(
                "policy_drift",
                f"`{action}` refused: verification policy is not the committed target "
                "version: " + "; ".join(self.trust.problems),
                needs_human=True,
                details={"problems": list(self.trust.problems)},
            )
        if self.engine_info.get("health") != "healthy":
            raise CaptainError(
                "engine_not_healthy",
                f"`{action}` refused: mergetrain health is "
                f"{self.engine_info.get('health')!r}; run `mergetrain status --diagnose`",
                needs_human=True,
            )
        if not self.engine_info.get("contract_supported"):
            self.engine.require_supported_contract()
        if self.target_sha is None:
            raise CaptainError(
                "target_unresolved",
                f"`{action}` refused: target branch {self.target_branch!r} does not resolve",
                needs_human=True,
            )
        if self.stale_target:
            # Assessing against an old target could re-queue landed work and
            # would check the policy against an outdated copy.
            raise CaptainError(
                "target_not_current",
                f"`{action}` refused: {self.stale_target}; the target must be read from "
                "the remote before any state change",
                retryable=True,
            )


def build_context(repo: Path, *, fetch: bool = True) -> Context:
    probe = Git(repo)
    if probe.run("rev-parse", "--git-dir", check=False).returncode != 0:
        raise CaptainError("not_a_repository", f"{repo} is not inside a Git repository")
    control = probe.control_checkout()
    git = Git(control)
    policy = load_policy(control)
    engine = Engine(
        control,
        config=policy.engine_config,
        timeout=policy.engine_timeout_seconds,
        env_denylist=policy.validation_env_denylist,
        retries=policy.retry_attempts,
    )
    ledger = Ledger(git.common_dir())
    warnings: list[str] = []

    diagnosis = engine.diagnose()
    config = (diagnosis.get("diagnostics") or {}).get("config") or {}
    engine_git = config.get("git") or {}
    version = engine.version()
    contract = diagnosis.get("contract_version")
    engine_info: dict[str, Any] = {
        "version": version,
        "contract_version": contract,
        "contract_supported": contract in SUPPORTED_CONTRACTS,
        "health": diagnosis.get("health"),
        "state": diagnosis.get("state"),
        "summary": diagnosis.get("summary"),
        "next_action": diagnosis.get("next_action"),
        "counts": diagnosis.get("counts"),
        "processing": (config.get("queue") or {}).get("processing") or "batch",
        "gates": [gate.get("name") for gate in config.get("gates") or []],
    }
    if not engine_info["contract_supported"]:
        warnings.append(
            f"mergetrain machine contract {contract} is not one this Merge Captain "
            "supports; state-changing modes are disabled"
        )
    if parse_version(version) < MINIMUM_ENGINE:
        warnings.append(f"mergetrain {version} is older than the tested minimum 3.8.0")
    if diagnosis.get("health") != "healthy":
        warnings.append(
            f"mergetrain health is {diagnosis.get('health')!r}: "
            f"{diagnosis.get('summary') or 'run `mergetrain status --diagnose`'}"
        )

    engine_branch = engine_git.get("integration_branch")
    engine_remote = engine_git.get("remote")
    target_branch = policy.target_branch or engine_branch
    remote = policy.target_remote or engine_remote or "origin"
    if not target_branch:
        raise CaptainError(
            "target_unresolved",
            "no target branch: initialize mergetrain (`mergetrain init --write`) or set "
            f"target.branch in {POLICY_FILE}",
            needs_human=True,
        )
    # The policy and the engine must name the same destination; a mismatch is a
    # destination change that no agent may resolve by picking one.
    if engine_branch and target_branch != engine_branch:
        raise CaptainError(
            "target_mismatch",
            f"{POLICY_FILE} targets {target_branch!r} but mergetrain integrates into "
            f"{engine_branch!r}",
            needs_human=True,
        )
    if engine_remote and remote != engine_remote:
        raise CaptainError(
            "target_mismatch",
            f"{POLICY_FILE} names remote {remote!r} but mergetrain pushes to {engine_remote!r}",
            needs_human=True,
        )
    # Both names come from working-tree files and reach Git as arguments.
    for label, value in (("remote", remote), ("target branch", target_branch)):
        if not is_safe_name(str(value)):
            raise CaptainError(
                "policy_invalid",
                f"{label} name {str(value)[:80]!r} is not a plain Git name",
                needs_human=True,
            )

    stale_target: str | None = "the remote was not fetched (--no-fetch)"
    if fetch:
        # The engine pushes without always moving the local tracking ref, so
        # the target is re-read from the remote before anything is assessed.
        fetched = git.run("fetch", "--prune", remote, check=False)
        stale_target = None if fetched.returncode == 0 else f"fetch from {remote} failed"
    if stale_target:
        warnings.append(f"{stale_target}; assessing against possibly stale local refs")

    target_ref: str | None = None
    for candidate in (f"refs/remotes/{remote}/{target_branch}", f"refs/heads/{target_branch}"):
        if git.resolve(candidate):
            target_ref = candidate
            break
    target_sha = git.resolve(target_ref) if target_ref else None
    if target_ref is None:
        warnings.append(f"target branch {target_branch!r} does not resolve locally")

    remote_url = git.remote_url(remote)
    push_url = git.push_url(remote) or remote_url
    repository_id = policy.repository_id or (
        normalize_remote_url(remote_url, control)
        if remote_url
        else "local:" + stable_hash(str(git.common_dir()))[:16]
    )
    push_refs = [str(ref) for ref in engine_git.get("push_refs") or [target_branch]]
    destination = stable_hash(
        normalize_remote_url(push_url, control) if push_url else "", *sorted(push_refs)
    )
    trust = evaluate_trust(
        git,
        control,
        policy,
        target_ref=target_ref,
        engine_config_path=policy.engine_config or DEFAULT_ENGINE_CONFIG,
    )
    return Context(
        repo=control,
        git=git,
        policy=policy,
        trust=trust,
        engine=engine,
        ledger=ledger,
        engine_info=engine_info,
        target_branch=target_branch,
        remote=remote,
        target_ref=target_ref,
        target_sha=target_sha,
        push_refs=push_refs,
        repository_id=repository_id,
        destination=destination,
        processing=str(engine_info["processing"]),
        environment=environment.detect(ledger),
        warnings=warnings,
        stale_target=stale_target,
    )
