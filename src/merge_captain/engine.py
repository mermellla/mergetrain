"""The mergetrain adapter: the only module that knows the engine's CLI.

Merge Captain composes with mergetrain through its versioned machine contract
(``--json`` output carrying ``contract_version``) instead of importing engine
internals. That keeps the fork's upstream merges free of conflicts and lets the
engine's own leases, approvals and recovery stay the single source of truth.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import CaptainError

# Contract versions this adapter was written against. An unknown version is an
# upgrade to review: reads continue with a warning, mutations fail closed.
SUPPORTED_CONTRACTS = frozenset({5})
MINIMUM_ENGINE = (3, 8, 0)


@dataclass(frozen=True)
class EngineResult:
    payload: dict[str, Any]
    exit_code: int

    @property
    def ok(self) -> bool:
        return bool(self.payload.get("ok")) and "error" not in self.payload

    @property
    def error_code(self) -> str | None:
        error = self.payload.get("error")
        return str(error.get("code")) if isinstance(error, dict) else None

    @property
    def error(self) -> dict[str, Any]:
        error = self.payload.get("error")
        return error if isinstance(error, dict) else {}


def _engine_pythonpath() -> str | None:
    """Directory that makes the same ``mergetrain`` importable in the child."""

    spec = importlib.util.find_spec("mergetrain")
    if spec is None or not spec.origin:
        return None
    return str(Path(spec.origin).resolve().parents[1])


class Engine:
    def __init__(
        self,
        repo: Path,
        *,
        config: str | None = None,
        timeout: int = 7200,
        env_denylist: tuple[str, ...] = (),
        command: list[str] | None = None,
        retries: int = 2,
    ) -> None:
        self.repo = Path(repo)
        self.config = config
        self.timeout = timeout
        self.retries = retries
        self.env_denylist = env_denylist
        self.command = command or [sys.executable, "-m", "mergetrain"]
        self._contract: int | None = None
        self.calls: list[list[str]] = []  # audit trail of engine invocations

    # -- transport ------------------------------------------------------------

    def _env(self, *, scrub: bool) -> dict[str, str]:
        env = dict(os.environ)
        if scrub:
            for name in list(env):
                if any(fnmatch.fnmatchcase(name, pattern) for pattern in self.env_denylist):
                    del env[name]
        root = _engine_pythonpath()
        if root:
            existing = env.get("PYTHONPATH")
            env["PYTHONPATH"] = root if not existing else root + os.pathsep + existing
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        return env

    def _argv(self, args: list[str]) -> list[str]:
        argv = [*self.command, "--repo", str(self.repo)]
        if self.config:
            argv += ["--config", self.config]
        return [*argv, *args]

    def _spawn(
        self, args: list[str], *, scrub: bool = False, timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        try:
            return subprocess.run(
                self._argv(args),
                cwd=str(self.repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=timeout or self.timeout,
                env=self._env(scrub=scrub),
            )
        except subprocess.TimeoutExpired as exc:
            raise CaptainError(
                "engine_timeout",
                f"mergetrain {args[0]} exceeded {timeout or self.timeout}s; "
                "read `mergetrain status --json` before any further action",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise CaptainError("engine_unavailable", f"cannot start mergetrain: {exc}") from exc

    def call(
        self,
        args: list[str],
        *,
        mutating: bool,
        scrub: bool = False,
        timeout: int | None = None,
    ) -> EngineResult:
        """Run one ``--json`` engine command and return its parsed envelope."""

        if mutating:
            self.require_supported_contract()
        attempt = 0
        while True:
            completed = self._spawn(args, scrub=scrub, timeout=timeout)
            try:
                payload = json.loads(completed.stdout)
            except json.JSONDecodeError as exc:
                raise CaptainError(
                    "engine_output_unreadable",
                    f"mergetrain {args[0]} did not return JSON (exit {completed.returncode}): "
                    f"{completed.stderr.strip()[:300]}",
                ) from exc
            if not isinstance(payload, dict):
                raise CaptainError("engine_output_unreadable", "mergetrain returned a non-object")
            error = payload.get("error")
            busy = isinstance(error, dict) and error.get("code") == "queue_busy"
            # Only reads are repeated, a bounded number of times. A state change
            # that hit contention is reported, because it may already have applied.
            if mutating or not busy or attempt >= self.retries:
                break
            attempt += 1
            time.sleep(min(0.5 * 2**attempt, 5.0))
        version = payload.get("contract_version")
        if isinstance(version, int) and self._contract is None:
            self._contract = version
        return EngineResult(payload=payload, exit_code=completed.returncode)

    # -- contract -------------------------------------------------------------

    def contract_version(self) -> int | None:
        if self._contract is None:
            self.call(["status", "--json", "--limit", "1"], mutating=False, timeout=120)
        return self._contract

    def contract_supported(self) -> bool:
        return self.contract_version() in SUPPORTED_CONTRACTS

    def require_supported_contract(self) -> None:
        version = self.contract_version()
        if version not in SUPPORTED_CONTRACTS:
            raise CaptainError(
                "engine_contract_unsupported",
                f"mergetrain reports machine contract {version}; this Merge Captain supports "
                f"{sorted(SUPPORTED_CONTRACTS)}. Review the engine migration notes and "
                "UPSTREAM.md before any state-changing command.",
                needs_human=True,
            )

    def version(self) -> str:
        completed = self._spawn(["--version"], timeout=60)
        return completed.stdout.strip().split()[-1] if completed.stdout.strip() else "unknown"

    # -- reads ----------------------------------------------------------------

    def status(self, *, limit: int = 200) -> dict[str, Any]:
        return self.call(
            ["status", "--json", "--limit", str(limit)], mutating=False, timeout=120
        ).payload

    def diagnose(self) -> dict[str, Any]:
        return self.call(["status", "--diagnose", "--json"], mutating=False, timeout=120).payload

    def inspect(self, job_id: int) -> dict[str, Any]:
        return self.call(["inspect", str(job_id), "--json"], mutating=False, timeout=120).payload

    # -- mutations (each one a separately authorized Merge Captain mode) -------

    def enqueue(
        self,
        *,
        task: str,
        branch: str,
        auto: bool = False,
        note: str | None = None,
        worktree: Path | None = None,
    ) -> EngineResult:
        # "--name=value" keeps a value that starts with "-" (a commit subject
        # such as "--auto") from being read as an option.
        args = ["enqueue", f"--task={task}", f"--branch={branch}", "--json"]
        if worktree is not None:
            args.append(f"--worktree={worktree}")
        if note:
            args.append(f"--note={note}")
        if auto:
            args.append("--auto")
        return self.call(args, mutating=True, timeout=300)

    def cancel(self, job_id: int, *, note: str) -> EngineResult:
        return self.call(
            ["cancel", f"--job={job_id}", f"--note={note}", "--json"], mutating=True, timeout=300
        )

    def validate(self) -> EngineResult:
        return self.call(["validate", "--json"], mutating=True, scrub=True)

    def deploy_preview(self) -> EngineResult:
        """``deploy --json`` never pushes: it returns the exact plan to confirm."""

        return self.call(["deploy", "--json"], mutating=True, scrub=True)

    def deploy_interactive(self) -> int:
        """Hand the terminal to the engine's own confirmation prompt."""

        self.require_supported_contract()
        self.calls.append(["deploy"])
        # Deploy re-runs the gates on candidate code, so the same variables
        # are hidden here as during validation.
        return subprocess.run(
            self._argv(["deploy"]), cwd=str(self.repo), env=self._env(scrub=True)
        ).returncode

    def daemon_once(self) -> tuple[int, str]:
        """Process pre-approved auto jobs once. The engine owns the push."""

        self.require_supported_contract()
        completed = self._spawn(["daemon", "--once"], scrub=True)
        text = (completed.stdout + completed.stderr).strip()
        return completed.returncode, text[-2000:]


def parse_version(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in text.split(".")[:3]:
        leading = re.match(r"\d+", piece)
        parts.append(int(leading.group()) if leading else 0)
    return tuple(parts)
