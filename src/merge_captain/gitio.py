"""Narrow, read-mostly Git access.

Every call passes an argument vector (never a shell string) and treats output
as data. Ref names and file paths come from repositories that may hold
untrusted content, so nothing here interpolates them into a command line.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import CaptainError

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_sha(value: str) -> bool:
    return bool(_SHA_RE.match(value))


# Remote and branch names reach Git as positional arguments. A name that could
# be read as an option (leading "-") or that carries whitespace is refused.
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/@+-]*$")


def is_safe_name(value: str) -> bool:
    return bool(_SAFE_NAME_RE.match(value)) and ".." not in value and len(value) <= 250


def clean_text(value: str, limit: int = 200) -> str:
    """Bound and strip control characters from untrusted display text."""

    text = _CONTROL_RE.sub(" ", value).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str
    branch: str | None  # short branch name; None when detached
    bare: bool = False
    missing: bool = False  # the directory is gone (a prunable worktree)


class Git:
    def __init__(self, repo: Path, *, timeout: float = 120.0) -> None:
        self.repo = Path(repo)
        self.timeout = timeout

    def run(
        self,
        *args: str,
        check: bool = True,
        cwd: Path | None = None,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        where = cwd or self.repo
        if not Path(where).is_dir():
            raise CaptainError("path_missing", f"directory does not exist: {where}")
        env = dict(os.environ)
        # Never block on a credential or editor prompt in an agent session.
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        env["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            completed = subprocess.run(
                ["git", *args],
                cwd=str(where),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                input=stdin,
                timeout=self.timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            raise CaptainError("git_unavailable", "git is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise CaptainError(
                "git_timeout", f"git {args[0]} exceeded {self.timeout:.0f}s", retryable=True
            ) from exc
        if check and completed.returncode != 0:
            raise CaptainError(
                "git_error",
                f"git {args[0]} failed: {clean_text(completed.stderr, 400)}",
            )
        return completed

    def out(self, *args: str, cwd: Path | None = None) -> str:
        return self.run(*args, cwd=cwd).stdout.strip()

    # -- repository identity -------------------------------------------------

    def toplevel(self) -> Path:
        return Path(self.out("rev-parse", "--show-toplevel")).resolve()

    def common_dir(self) -> Path:
        raw = Path(self.out("rev-parse", "--git-common-dir"))
        return (raw if raw.is_absolute() else self.repo / raw).resolve()

    def control_checkout(self) -> Path:
        """The main worktree: where the engine keeps shared state and config."""

        for worktree in self.worktrees():
            if not worktree.bare and not worktree.missing:
                return worktree.path
        return self.toplevel()

    def remote_url(self, remote: str) -> str | None:
        completed = self.run("remote", "get-url", remote, check=False)
        return completed.stdout.strip() or None if completed.returncode == 0 else None

    def push_url(self, remote: str) -> str | None:
        completed = self.run("remote", "get-url", "--push", remote, check=False)
        return completed.stdout.strip() or None if completed.returncode == 0 else None

    # -- object and ref queries ----------------------------------------------

    def resolve(self, ref: str) -> str | None:
        completed = self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        sha = completed.stdout.strip()
        return sha if completed.returncode == 0 and is_sha(sha) else None

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return (
            self.run("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode
            == 0
        )

    def merge_base(self, left: str, right: str) -> str | None:
        completed = self.run("merge-base", left, right, check=False)
        sha = completed.stdout.strip()
        return sha if completed.returncode == 0 and is_sha(sha) else None

    def commits_between(self, base: str, tip: str, *, limit: int = 2000) -> list[str]:
        """Commits reachable from ``tip`` but not ``base``, newest first."""

        out = self.out("rev-list", f"--max-count={limit}", tip, "--not", base)
        return [line for line in out.splitlines() if line]

    def changed_files(self, base: str, tip: str) -> list[str]:
        out = self.run("diff", "--name-only", "-z", "--no-renames", base, tip).stdout
        return sorted(path for path in out.split("\0") if path)

    def diff_stat(self, base: str, tip: str) -> tuple[int, int]:
        added = deleted = 0
        for line in self.out("diff", "--numstat", "--no-renames", base, tip).splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        return added, deleted

    def refs(self, prefix: str) -> dict[str, str]:
        """Map full ref name to commit SHA under ``prefix``."""

        out = self.out("for-each-ref", "--format=%(objectname)%00%(refname)", prefix)
        result: dict[str, str] = {}
        for line in out.splitlines():
            sha, _, name = line.partition("\0")
            if is_sha(sha) and name:
                result[name] = sha
        return result

    def worktrees(self) -> list[Worktree]:
        out = self.run("worktree", "list", "--porcelain", "-z").stdout
        result: list[Worktree] = []
        for block in out.split("\0\0"):
            fields = [item for item in block.split("\0") if item]
            if not fields:
                continue
            path: Path | None = None
            head = ""
            branch: str | None = None
            bare = False
            for item in fields:
                key, _, value = item.partition(" ")
                if key == "worktree":
                    path = Path(value)
                elif key == "HEAD":
                    head = value
                elif key == "branch":
                    branch = value.removeprefix("refs/heads/")
                elif key == "bare":
                    bare = True
            if path is not None:
                result.append(
                    Worktree(
                        path=path,
                        head=head,
                        branch=branch,
                        bare=bare,
                        missing=not bare and not path.is_dir(),
                    )
                )
        return result

    def is_clean(self, worktree: Path) -> bool:
        if not worktree.is_dir():
            return False
        completed = self.run(
            "status", "--porcelain", "--untracked-files=normal", cwd=worktree, check=False
        )
        return completed.returncode == 0 and not completed.stdout.strip()

    def show_file(self, ref: str, path: str) -> bytes | None:
        """Bytes of ``path`` at ``ref``; None when it does not exist there."""

        try:
            completed = subprocess.run(
                ["git", "cat-file", "blob", f"{ref}:{path}"],
                cwd=str(self.repo),
                capture_output=True,
                timeout=self.timeout,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise CaptainError("git_error", f"cannot read {path} at {ref}") from exc
        return completed.stdout if completed.returncode == 0 else None

    def trailers(self, base: str, tip: str, key: str) -> list[str]:
        """Values of one commit trailer across ``base..tip`` (oldest first)."""

        out = self.out(
            "log",
            "--reverse",
            f"--format=%(trailers:key={key},valueonly,separator=%x1f)%x1e",
            tip,
            "--not",
            base,
        )
        values: list[str] = []
        for record in out.split("\x1e"):
            for value in record.split("\x1f"):
                value = value.strip()
                if value:
                    values.append(clean_text(value, 200))
        return values

    def subject(self, sha: str) -> str:
        return clean_text(self.out("log", "-1", "--format=%s", sha), 160)

    def commit_time(self, sha: str) -> int:
        out = self.out("log", "-1", "--format=%ct", sha)
        return int(out) if out.isdigit() else 0

    def tree_of(self, ref: str) -> str | None:
        completed = self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}", check=False)
        sha = completed.stdout.strip()
        return sha if completed.returncode == 0 and is_sha(sha) else None

    def foreign_commits(self, tip: str, base: str, members: list[str]) -> list[str]:
        """Non-merge commits in ``base..tip`` that belong to none of ``members``."""

        out = self.out("rev-list", "--no-merges", "--max-count=500", tip, "--not", base, *members)
        return [line for line in out.splitlines() if line]

    # -- patch equivalence (squash-merge detection) ---------------------------

    def cherry_equivalent(self, upstream: str, head: str) -> list[str]:
        """Commits of ``head`` whose patch already exists on ``upstream``."""

        completed = self.run("cherry", upstream, head, check=False)
        if completed.returncode != 0:
            return []
        return [line[2:].strip() for line in completed.stdout.splitlines() if line.startswith("- ")]

    def cumulative_patch_id(self, base: str, tip: str) -> str | None:
        diff = self.run("diff", "--no-ext-diff", "--no-color", base, tip).stdout
        if not diff.strip():
            return None
        out = self.run("patch-id", "--stable", stdin=diff).stdout.split()
        return out[0] if out else None

    def first_parent_patch_ids(self, base: str, tip: str, *, limit: int = 200) -> dict[str, str]:
        """Map stable patch-id to commit for first-parent commits in ``base..tip``."""

        log = self.run(
            "log",
            "--first-parent",
            "-m",
            "-p",
            "--no-ext-diff",
            "--no-color",
            f"--max-count={limit}",
            tip,
            "--not",
            base,
        ).stdout
        if not log.strip():
            return {}
        out = self.run("patch-id", "--stable", stdin=log).stdout
        result: dict[str, str] = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2:
                result[parts[0]] = parts[1]
        return result


_SCP_RE = re.compile(r"^(?:[^@/:]+@)?([^@/:]+):(.*)$")


def _strip_git_suffix(path: str) -> str:
    return path.strip("/").removesuffix(".git")


def normalize_remote_url(url: str, base: Path | None = None) -> str:
    """Credential-free, comparable form of a Git remote URL.

    ``https://user:token@Host/Owner/Repo.git`` and ``git@host:owner/repo``
    normalize to ``host/owner/repo``; a non-default port is kept, because a
    different port is a different destination. Filesystem remotes resolve
    against ``base`` (the repository), never the process working directory.
    The result identifies a repository; it is not a fetchable URL.
    """

    text = url.strip()
    if "://" in text:
        scheme, _, rest = text.partition("://")
        if scheme == "file":
            return "file:/" + _strip_git_suffix(rest)
        authority, _, path = rest.partition("/")
        # Only the authority can hold credentials; an "@" in the path is data.
        host = authority.rsplit("@", 1)[-1].lower()
        return f"{host}/{_strip_git_suffix(path)}"
    scp = _SCP_RE.match(text)
    # A one-letter "host" followed by a slash is a Windows drive, not scp form.
    if scp and not (len(scp.group(1)) == 1 and scp.group(2)[:1] in ("/", "\\")):
        return f"{scp.group(1).lower()}/{_strip_git_suffix(scp.group(2))}"
    local = Path(text)
    if not local.is_absolute():
        local = (base or Path.cwd()) / local
    return "file:/" + _strip_git_suffix(str(local.resolve()))


def stable_hash(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()
