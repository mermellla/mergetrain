"""Repository policy: ``.merge-captain.yaml``.

The policy is the only place project-specific admission, risk and publication
rules live. It is read from the control checkout and is *trusted* only when
its bytes equal the version committed on the target branch, so neither a
candidate branch nor an edit in the working tree can relax it unreviewed.
"""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .errors import CaptainError
from .gitio import Git

POLICY_FILE = ".merge-captain.yaml"
POLICY_VERSION = 1
RISK_LEVELS = ("low", "medium", "high", "critical")
DISCOVERY_SOURCES = ("worktrees", "local-branches", "remote-branches", "handoffs", "host")
HOST_ADAPTERS = ("git", "github")

DEFAULT_SUSPECT_PATHS: dict[str, tuple[str, ...]] = {
    "migrations": ("**/migrations/**", "**/migrate/**", "**/*.sql"),
    "lockfiles": (
        "**/package-lock.json",
        "**/pnpm-lock.yaml",
        "**/yarn.lock",
        "**/uv.lock",
        "**/poetry.lock",
        "**/Cargo.lock",
        "**/go.sum",
        "**/Gemfile.lock",
    ),
    "shared_config": (),
    "api_contracts": ("**/openapi*.y*ml", "**/openapi*.json", "**/*.proto", "**/schema.graphql"),
}


def risk_rank(level: str) -> int:
    return RISK_LEVELS.index(level)


def max_risk(*levels: str) -> str:
    return max(levels, key=risk_rank)


@functools.lru_cache(maxsize=2048)
def _compile(pattern: str) -> re.Pattern[str]:
    """Translate a path pattern into a regular expression.

    ``**`` spans any number of directories, including none; ``*`` and ``?``
    stay inside one path segment. A leading ``./`` or ``/`` is ignored, a
    trailing ``/`` means "everything below", and a pattern with no slash
    matches that name at any depth (as ``.gitignore`` does).
    """

    text = pattern.strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if text.endswith("/"):
        text += "**"
    if "/" not in text:
        text = "**/" + text
    parts: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif text.startswith("**", index):
            parts.append(".*")
            index += 2
        elif text[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif text[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(text[index]))
            index += 1
    return re.compile("".join(parts) + r"\Z")


def path_matches(path: str, pattern: str) -> bool:
    """Whether a repository-relative path matches a policy path pattern."""

    return bool(_compile(pattern).match(PurePosixPath(path).as_posix()))


def any_match(path: str, patterns: tuple[str, ...]) -> bool:
    return any(path_matches(path, pattern) for pattern in patterns)


@dataclass(frozen=True)
class RiskRule:
    name: str
    paths: tuple[str, ...]
    level: str


@dataclass(frozen=True)
class Policy:
    """Validated policy with safe defaults for every optional setting."""

    exists: bool = False
    path: Path | None = None
    raw_bytes: bytes = b""
    repository_id: str | None = None
    target_branch: str | None = None  # None: follow the engine's integration branch
    target_remote: str | None = None
    engine_config: str | None = None
    sources: tuple[str, ...] = DISCOVERY_SOURCES
    include: tuple[str, ...] = ("*",)
    exclude: tuple[str, ...] = ()
    host_adapter: str = "git"
    host_repository: str | None = None
    components: dict[str, tuple[str, ...]] = field(default_factory=dict)
    dependency_trailer: str = "Depends-On"
    suspect_paths: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_SUSPECT_PATHS)
    )
    on_suspected: str = "warn"  # warn | serialize
    risk_default: str = "low"
    risk_rules: tuple[RiskRule, ...] = ()
    large_change_files: int = 40
    large_change_level: str = "medium"
    protected_paths: tuple[str, ...] = (
        ".mergetrain.yaml",
        ".merge-captain.yaml",
        ".github/workflows/**",
    )
    on_protected_change: str = "block"  # block | require-approval
    max_batch_size: int = 8
    require_approval: tuple[str, ...] = ("high", "critical")
    require_review: tuple[str, ...] = ()
    freeze_active: bool = False
    freeze_reason: str = ""
    publish_unattended: bool = False
    # "engine": mergetrain publishes. "handoff": an external publisher does,
    # and Merge Captain stops at a validated, ordered manifest.
    publish_mode: str = "engine"
    publisher: str = "external publisher"
    require_durable_state: bool = True
    require_admission: bool = True
    release_source: str | None = None
    release_target: str | None = None
    engine_timeout_seconds: int = 7200
    max_candidates: int = 200
    retry_attempts: int = 2
    validation_env_denylist: tuple[str, ...] = ()
    infrastructure_patterns: tuple[str, ...] = ()
    build_gates: tuple[str, ...] = ()

    def components_for(self, files: list[str]) -> list[str]:
        return sorted(
            name
            for name, patterns in self.components.items()
            if any(any_match(path, patterns) for path in files)
        )

    def protected_hits(self, files: list[str]) -> list[str]:
        patterns = self.protected_paths
        if self.engine_config:
            patterns = (*patterns, self.engine_config)
        return sorted(path for path in files if any_match(path, patterns))

    def branch_selected(self, branch: str) -> bool:
        if any(fnmatch.fnmatchcase(branch, pattern) for pattern in self.exclude):
            return False
        return any(fnmatch.fnmatchcase(branch, pattern) for pattern in self.include)


_TOP_KEYS = {
    "version",
    "repository",
    "target",
    "engine",
    "discovery",
    "host",
    "components",
    "dependencies",
    "risk",
    "protected_paths",
    "admission",
    "publish",
    "release",
    "limits",
    "security",
    "classification",
}


def _fail(message: str) -> CaptainError:
    return CaptainError("policy_invalid", f"{POLICY_FILE}: {message}", needs_human=True)


def _mapping(value: Any, name: str, allowed: set[str]) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _fail(f"`{name}` must be a mapping")
    unknown = sorted(set(map(str, value)) - allowed)
    if unknown:
        # Unknown settings are never silently treated as authorization.
        raise _fail(f"unknown key(s) under `{name}`: {', '.join(unknown)}")
    return value


def _strings(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise _fail(f"`{name}` must be a list of non-empty strings")
    return tuple(value)


def _string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _fail(f"`{name}` must be a non-empty string")
    return value.strip()


def _boolean(value: Any, name: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise _fail(f"`{name}` must be true or false")
    return value


def _integer(value: Any, name: str, default: int, *, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise _fail(f"`{name}` must be an integer between {minimum} and {maximum}")
    return value


def _choice(value: Any, name: str, default: str, choices: tuple[str, ...]) -> str:
    if value is None:
        return default
    if value not in choices:
        raise _fail(f"`{name}` must be one of: {', '.join(choices)}")
    return str(value)


def _levels(value: Any, name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    levels = _strings(value, name)
    for level in levels:
        if level not in RISK_LEVELS:
            raise _fail(f"`{name}` holds unknown risk level {level!r}")
    return levels


def parse_policy(raw: bytes, *, path: Path | None = None) -> Policy:
    try:
        data = yaml.safe_load(raw.decode("utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise _fail(f"not valid YAML: {exc}") from exc
    top = _mapping(data, "top level", _TOP_KEYS)
    if top.get("version") != POLICY_VERSION:
        raise _fail(f"`version` must be {POLICY_VERSION}")

    repository = _mapping(top.get("repository"), "repository", {"id"})
    target = _mapping(top.get("target"), "target", {"branch", "remote"})
    engine = _mapping(top.get("engine"), "engine", {"config"})
    discovery = _mapping(top.get("discovery"), "discovery", {"sources", "include", "exclude"})
    host = _mapping(top.get("host"), "host", {"adapter", "repository"})
    dependencies = _mapping(
        top.get("dependencies"), "dependencies", {"explicit_trailer", "suspect", "on_suspected"}
    )
    risk = _mapping(top.get("risk"), "risk", {"default", "rules", "large_change"})
    admission = _mapping(
        top.get("admission"),
        "admission",
        {
            "max_batch_size",
            "require_approval",
            "require_review",
            "on_protected_path_change",
            "freeze",
        },
    )
    publish = _mapping(
        top.get("publish"),
        "publish",
        {"unattended", "require_durable_state", "require_admission", "mode", "publisher"},
    )
    publish_mode = _choice(publish.get("mode"), "publish.mode", "engine", ("engine", "handoff"))
    if publish_mode == "handoff" and publish.get("unattended") is True:
        # Contradictory settings are refused, never resolved by picking one.
        raise _fail("`publish.unattended` cannot be true when `publish.mode` is handoff")
    release = _mapping(top.get("release"), "release", {"source", "target"})
    limits = _mapping(
        top.get("limits"), "limits", {"engine_timeout_seconds", "max_candidates", "retry_attempts"}
    )
    security = _mapping(top.get("security"), "security", {"validation_env_denylist"})
    classification = _mapping(
        top.get("classification"), "classification", {"infrastructure_patterns", "build_gates"}
    )

    sources = _strings(discovery.get("sources"), "discovery.sources") or DISCOVERY_SOURCES
    for source in sources:
        if source not in DISCOVERY_SOURCES:
            raise _fail(f"unknown discovery source {source!r}")

    components_raw = top.get("components") or {}
    if not isinstance(components_raw, dict):
        raise _fail("`components` must map a name to path patterns")
    components = {
        str(name): _strings(patterns, f"components.{name}")
        for name, patterns in components_raw.items()
    }

    suspect = dict(DEFAULT_SUSPECT_PATHS)
    suspect_raw = _mapping(dependencies.get("suspect"), "dependencies.suspect", set(suspect))
    for name, patterns in suspect_raw.items():
        suspect[name] = _strings(patterns, f"dependencies.suspect.{name}")

    rules: list[RiskRule] = []
    rules_raw = risk.get("rules") or []
    if not isinstance(rules_raw, list):
        raise _fail("`risk.rules` must be a list")
    for index, item in enumerate(rules_raw):
        rule = _mapping(item, f"risk.rules[{index}]", {"name", "paths", "level"})
        level = _choice(rule.get("level"), f"risk.rules[{index}].level", "", RISK_LEVELS)
        paths = _strings(rule.get("paths"), f"risk.rules[{index}].paths")
        if not level or not paths:
            raise _fail(f"`risk.rules[{index}]` needs `paths` and `level`")
        rules.append(RiskRule(str(rule.get("name") or f"rule-{index + 1}"), paths, level))
    large = _mapping(risk.get("large_change"), "risk.large_change", {"files", "level"})
    freeze = _mapping(admission.get("freeze"), "admission.freeze", {"active", "reason"})

    protected = top.get("protected_paths")
    defaults = Policy()
    return Policy(
        exists=True,
        path=path,
        raw_bytes=raw,
        repository_id=_string(repository.get("id"), "repository.id"),
        target_branch=_string(target.get("branch"), "target.branch"),
        target_remote=_string(target.get("remote"), "target.remote"),
        engine_config=_string(engine.get("config"), "engine.config"),
        sources=sources,
        include=_strings(discovery.get("include"), "discovery.include") or ("*",),
        exclude=_strings(discovery.get("exclude"), "discovery.exclude"),
        host_adapter=_choice(host.get("adapter"), "host.adapter", "git", HOST_ADAPTERS),
        host_repository=_string(host.get("repository"), "host.repository"),
        components=components,
        dependency_trailer=_string(
            dependencies.get("explicit_trailer"), "dependencies.explicit_trailer"
        )
        or "Depends-On",
        suspect_paths=suspect,
        on_suspected=_choice(
            dependencies.get("on_suspected"),
            "dependencies.on_suspected",
            "warn",
            ("warn", "serialize"),
        ),
        risk_default=_choice(risk.get("default"), "risk.default", "low", RISK_LEVELS),
        risk_rules=tuple(rules),
        large_change_files=_integer(
            large.get("files"), "risk.large_change.files", 40, minimum=1, maximum=100000
        ),
        large_change_level=_choice(
            large.get("level"), "risk.large_change.level", "medium", RISK_LEVELS
        ),
        protected_paths=(
            defaults.protected_paths
            if protected is None
            else _strings(protected, "protected_paths")
        ),
        on_protected_change=_choice(
            admission.get("on_protected_path_change"),
            "admission.on_protected_path_change",
            "block",
            ("block", "require-approval"),
        ),
        max_batch_size=_integer(
            admission.get("max_batch_size"), "admission.max_batch_size", 8, minimum=1, maximum=100
        ),
        require_approval=_levels(
            admission.get("require_approval"), "admission.require_approval", ("high", "critical")
        ),
        require_review=_levels(admission.get("require_review"), "admission.require_review", ()),
        freeze_active=_boolean(freeze.get("active"), "admission.freeze.active", False),
        freeze_reason=str(freeze.get("reason") or ""),
        publish_unattended=_boolean(publish.get("unattended"), "publish.unattended", False),
        publish_mode=publish_mode,
        publisher=_string(publish.get("publisher"), "publish.publisher") or "external publisher",
        require_durable_state=_boolean(
            publish.get("require_durable_state"), "publish.require_durable_state", True
        ),
        require_admission=_boolean(
            publish.get("require_admission"), "publish.require_admission", True
        ),
        release_source=_string(release.get("source"), "release.source"),
        release_target=_string(release.get("target"), "release.target"),
        engine_timeout_seconds=_integer(
            limits.get("engine_timeout_seconds"),
            "limits.engine_timeout_seconds",
            7200,
            minimum=10,
            maximum=86400,
        ),
        max_candidates=_integer(
            limits.get("max_candidates"), "limits.max_candidates", 200, minimum=1, maximum=2000
        ),
        retry_attempts=_integer(
            limits.get("retry_attempts"), "limits.retry_attempts", 2, minimum=0, maximum=5
        ),
        validation_env_denylist=_strings(
            security.get("validation_env_denylist"), "security.validation_env_denylist"
        ),
        infrastructure_patterns=_strings(
            classification.get("infrastructure_patterns"),
            "classification.infrastructure_patterns",
        ),
        build_gates=_strings(classification.get("build_gates"), "classification.build_gates"),
    )


def load_policy(control: Path) -> Policy:
    """Read the working-tree policy of the control checkout (defaults if absent)."""

    path = control / POLICY_FILE
    if not path.is_file():
        return Policy(exists=False, path=path)
    return parse_policy(path.read_bytes(), path=path)


@dataclass(frozen=True)
class PolicyTrust:
    """Whether the working-tree policy equals what the target branch committed."""

    trusted: bool
    policy_hash: str
    reference: str | None
    problems: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "trusted": self.trusted,
            "hash": self.policy_hash,
            "reference": self.reference,
            "problems": list(self.problems),
        }


def evaluate_trust(
    git: Git,
    control: Path,
    policy: Policy,
    *,
    target_ref: str | None,
    engine_config_path: str,
) -> PolicyTrust:
    """Compare policy and engine config with the committed target version.

    The hash covers both files, so an approval bound to it is invalidated by a
    change to the admission policy *or* to the engine's gates and destination.
    """

    problems: list[str] = []
    digest = hashlib.sha256()
    files = [(POLICY_FILE, policy.exists), (engine_config_path, True)]
    for relative, expected in files:
        working = control / relative
        current = working.read_bytes() if working.is_file() else None
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(current or b"").digest())
        if current is None:
            if expected or relative == POLICY_FILE:
                problems.append(f"{relative} is missing from the control checkout")
            continue
        if target_ref is None:
            problems.append(f"cannot verify {relative}: the target ref is not resolvable")
            continue
        committed = git.show_file(target_ref, relative)
        if committed is None:
            problems.append(f"{relative} is not committed on {target_ref}")
        elif committed.replace(b"\r\n", b"\n") != current.replace(b"\r\n", b"\n"):
            problems.append(
                f"{relative} in the control checkout differs from the version on {target_ref}"
            )
    return PolicyTrust(
        trusted=not problems,
        policy_hash=digest.hexdigest(),
        reference=target_ref,
        problems=tuple(problems),
    )
