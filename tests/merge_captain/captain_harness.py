"""Disposable repositories and bare remotes for Merge Captain tests.

Every sandbox is a real Git repository with a real bare remote and a real
mergetrain queue; nothing is mocked below the host API. Nothing here touches a
live project.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from merge_captain import operations
from merge_captain.context import Context, build_context
from merge_captain.errors import CaptainError

SRC = Path(__file__).resolve().parents[2] / "src"
PYTHON = sys.executable.replace("\\", "/")

# The validation gate committed to every sandbox. Marker files in the tree
# decide the outcome, so a test states its intent by what a branch adds.
CHECK_PY = '''\
import os
import sys

names = set(os.listdir("."))
if "INFRA" in names:
    print("fetch failed: ECONNRESET while contacting the package registry")
    sys.exit(1)
if "BROKEN" in names:
    print("FAILED tests/test_app.py::test_feature - AssertionError")
    sys.exit(1)
if {"pair-a.flag", "pair-b.flag"} <= names:
    print("FAILED tests/test_pair.py::test_together - the two features collide")
    sys.exit(1)
print("ok")
'''


def run(args: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True)
    if check and completed.returncode != 0:
        raise AssertionError(
            f"{' '.join(args)} failed ({completed.returncode}):\n"
            f"{completed.stdout}\n{completed.stderr}"
        )
    return completed


class Sandbox:
    def __init__(
        self,
        root: Path,
        *,
        target: str = "develop",
        policy: dict[str, Any] | None = None,
        processing: str = "batch",
        gates: list[dict[str, Any]] | None = None,
        name: str = "project",
    ) -> None:
        self.root = root
        self.target = target
        self.remote = root / f"{name}.git"
        self.ctl = root / name
        self.worktrees = root / f"{name}-wt"
        self.processing = processing
        self.gates = gates or [{"name": "tests", "run": f'"{PYTHON}" -B check.py'}]
        root.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q", "--bare", "-b", target, str(self.remote)], root)
        run(["git", "init", "-q", "-b", target, str(self.ctl)], root)
        self.git("remote", "add", "origin", self.remote.as_uri())
        self.write("check.py", CHECK_PY)
        self.write("app.txt", "line one\nline two\nline three\n")
        self.write(".gitignore", ".mergetrain/\n")
        self.write(".mergetrain.yaml", yaml.safe_dump(self.engine_config(), sort_keys=False))
        self.set_policy(policy, land=False)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("push", "-q", "-u", "origin", target)

    # -- configuration --------------------------------------------------------

    def engine_config(self) -> dict[str, Any]:
        return {
            "version": 2,
            "project": {"name": "sandbox"},
            "state": {
                "db": ".mergetrain/queue.sqlite",
                "logs": ".mergetrain/logs",
                "worktree_root": ".mergetrain/worktrees",
            },
            "git": {
                "remote": "origin",
                "integration_branch": self.target,
                "push_refs": [self.target],
            },
            "queue": {
                "lock_ttl_minutes": 30,
                "daemon_interval_seconds": 1,
                "heartbeat_interval_seconds": 1,
                "command_timeout_seconds": 300,
                "processing": self.processing,
            },
            "gates": self.gates,
            "deploy": {"verify": []},
        }

    def default_policy(self) -> dict[str, Any]:
        return {
            "version": 1,
            "target": {"branch": self.target, "remote": "origin"},
            "discovery": {"exclude": [self.target, "main"]},
            "protected_paths": [".mergetrain.yaml", ".merge-captain.yaml", "check.py"],
            "risk": {"rules": [{"name": "payments", "paths": ["payments/**"], "level": "high"}]},
            "admission": {"max_batch_size": 8},
            "publish": {"unattended": True},
            "classification": {"infrastructure_patterns": ["ECONNRESET"]},
        }

    def set_policy(self, policy: dict[str, Any] | None = None, *, land: bool = True) -> None:
        merged = self.default_policy()
        for key, value in (policy or {}).items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        self.write(".merge-captain.yaml", yaml.safe_dump(merged, sort_keys=False))
        if land:
            self.land_control("update policy")

    def land_control(self, message: str) -> str:
        """Commit control-checkout edits and push them straight to the target.

        This stands in for a reviewed configuration change landing normally.
        """

        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        self.git("push", "-q", "origin", self.target)
        return self.git("rev-parse", "HEAD")

    # -- git helpers ----------------------------------------------------------

    def git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        return run(["git", *args], cwd or self.ctl, check=check).stdout.strip()

    def write(self, relative: str, content: str, *, cwd: Path | None = None) -> None:
        path = (cwd or self.ctl) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def wt(self, branch: str) -> Path:
        return self.worktrees / branch.replace("/", "-")

    def branch(
        self,
        name: str,
        files: dict[str, str] | None = None,
        *,
        base: str | None = None,
        message: str | None = None,
        worktree: bool = True,
    ) -> str:
        """Create a task branch (in its own worktree) with one commit."""

        start = base or f"origin/{self.target}"
        if worktree:
            self.git("worktree", "add", "-q", "-b", name, str(self.wt(name)), start)
            return self.commit(name, files or {f"{name.replace('/', '-')}.txt": name}, message)
        self.git("branch", name, start)
        return self.git("rev-parse", name)

    def commit(self, name: str, files: dict[str, str], message: str | None = None) -> str:
        cwd = self.wt(name)
        for relative, content in files.items():
            self.write(relative, content, cwd=cwd)
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-q", "-m", message or f"work on {name}", cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def push_directly(self, files: dict[str, str], message: str = "landed elsewhere") -> str:
        """Move the remote target without the queue (another landing)."""

        clone = self.root / f"other-{len(list(self.root.iterdir()))}"
        run(["git", "clone", "-q", "-b", self.target, self.remote.as_uri(), str(clone)], self.root)
        for relative, content in files.items():
            self.write(relative, content, cwd=clone)
        self.git("add", "-A", cwd=clone)
        self.git("commit", "-q", "-m", message, cwd=clone)
        self.git("push", "-q", "origin", self.target, cwd=clone)
        return self.git("rev-parse", "HEAD", cwd=clone)

    def external_publish(self, *branches: str, squash: bool = False) -> str:
        """Merge branches into the remote target as another publisher would.

        This stands in for a merge broker or a host merge button: it works from
        its own clone and never touches the mergetrain queue.
        """

        for name in branches:
            self.git("push", "-q", "origin", name)
        clone = self.root / f"publisher-{len(list(self.root.iterdir()))}"
        run(["git", "clone", "-q", "-b", self.target, self.remote.as_uri(), str(clone)], self.root)
        for name in branches:
            if squash:
                self.git("merge", "-q", "--squash", f"origin/{name}", cwd=clone)
                self.git("commit", "-q", "-m", f"{name} (squashed)", cwd=clone)
            else:
                self.git("merge", "-q", "--no-ff", "-m", f"Merge {name}", f"origin/{name}", cwd=clone)
        self.git("push", "-q", "origin", self.target, cwd=clone)
        return self.git("rev-parse", "HEAD", cwd=clone)

    def remote_tip(self) -> str:
        return run(["git", "rev-parse", f"refs/heads/{self.target}"], self.remote).stdout.strip()

    def remote_contains(self, sha: str) -> bool:
        return (
            run(
                ["git", "merge-base", "--is-ancestor", sha, f"refs/heads/{self.target}"],
                self.remote,
                check=False,
            ).returncode
            == 0
        )

    def remote_count(self, *args: str) -> int:
        out = run(
            ["git", "rev-list", "--count", *args, f"refs/heads/{self.target}"], self.remote
        ).stdout
        return int(out.strip())

    def install_remote_hook(self, name: str, body: str) -> Path:
        hook = self.remote / "hooks" / name
        hook.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        hook.chmod(0o755)
        return hook

    # -- engine and captain ---------------------------------------------------

    def engine_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def engine(self, *args: str, check: bool = False) -> dict[str, Any]:
        """Run mergetrain as an operator would, returning its JSON."""

        completed = subprocess.run(
            [sys.executable, "-m", "mergetrain", "--repo", str(self.ctl), *args],
            cwd=str(self.ctl),
            capture_output=True,
            text=True,
            env=self.engine_env(),
        )
        if check and completed.returncode != 0:
            raise AssertionError(completed.stdout + completed.stderr)
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError:
            return {"exit_code": completed.returncode, "text": completed.stdout + completed.stderr}

    def engine_jobs(self) -> list[dict[str, Any]]:
        status = self.engine("status", "--json", "--limit", "200")
        jobs = {job["id"]: job for job in status["recent_jobs"] + status["attention_jobs"]}
        return [jobs[key] for key in sorted(jobs)]

    def ctx(self) -> Context:
        return build_context(self.ctl)

    def plan(self) -> dict[str, Any]:
        return operations.plan(self.ctx())

    def change(self, plan: dict[str, Any], branch: str) -> dict[str, Any]:
        for change in plan["changes"]:
            if change["source"]["branch"] == branch or branch in change["source"]["aliases"]:
                return change
        raise AssertionError(f"{branch} is not in the plan: {decisions(plan)}")

    def queue(self, *branches: str, all_admissible: bool = False, **kwargs: Any) -> dict[str, Any]:
        return operations.queue(
            self.ctx(), selectors=list(branches), all_admissible=all_admissible, **kwargs
        )

    def approve(self, scope: str, *branches: str, by: str = "operator") -> dict[str, Any]:
        return operations.approve(self.ctx(), scope=scope, selectors=list(branches), by=by)

    def validate(self) -> dict[str, Any]:
        return operations.validate(self.ctx())

    def execute(self, **kwargs: Any) -> dict[str, Any]:
        return operations.execute(self.ctx(), **kwargs)

    def publish(self, *branches: str) -> dict[str, Any]:
        """Approve, queue and publish unattended: the fully authorized path."""

        self.approve("publish", *branches)
        queued = self.queue(*branches)
        assert not queued["refused"], queued["refused"]
        return self.execute(unattended=True)

    def confirm_deploy(
        self, answer: str = "y", command: tuple[str, ...] = ("mergetrain", "deploy")
    ) -> tuple[int, str]:
        """Answer the engine's own deploy prompt as a person at a terminal."""

        import pty
        import select
        import time

        master, slave = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, "-m", command[0], *command[1:], "--repo", str(self.ctl)],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=str(self.ctl),
            env=self.engine_env(),
            start_new_session=True,
        )
        os.close(slave)
        output = b""
        answered = False
        deadline = time.time() + 120
        while time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
                if not answered and b"[y/N]" in output:
                    os.write(master, answer.encode() + b"\n")
                    answered = True
            elif process.poll() is not None:
                break
        code = process.wait(timeout=30)
        os.close(master)
        return code, output.decode(errors="replace")

    def cli(self, *args: str) -> tuple[int, dict[str, Any]]:
        completed = subprocess.run(
            [sys.executable, "-m", "merge_captain", *args, "--repo", str(self.ctl), "--json"],
            cwd=str(self.ctl),
            capture_output=True,
            text=True,
            env=self.engine_env(),
        )
        return completed.returncode, json.loads(completed.stdout)


def decisions(plan: dict[str, Any]) -> dict[str, str]:
    return {change["source"]["branch"]: change["admission"]["decision"] for change in plan["changes"]}


def reason_codes(change: dict[str, Any]) -> list[str]:
    return [reason["code"] for reason in change["admission"]["reasons"]]


def error_code(callable_: Any, *args: Any, **kwargs: Any) -> str:
    try:
        callable_(*args, **kwargs)
    except CaptainError as exc:
        return exc.code
    raise AssertionError("expected a CaptainError")
