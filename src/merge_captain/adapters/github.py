"""GitHub adapter over the authenticated ``gh`` CLI (REST only, read-only).

It uses credentials the operator already has; Merge Captain stores none. The
transport is injectable so tests run against a simulated host API.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from typing import Any

from ..errors import CaptainError
from ..gitio import clean_text, is_sha, normalize_remote_url
from .base import HostChange

Transport = Callable[[str], Any]
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_PAGES = 5


def _gh_transport(path: str) -> Any:
    try:
        completed = subprocess.run(
            ["gh", "api", "-X", "GET", path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise CaptainError(
            "host_unavailable", "the GitHub adapter needs the `gh` CLI", retryable=False
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise CaptainError("host_unavailable", "gh api timed out", retryable=True) from exc
    if completed.returncode != 0:
        raise CaptainError(
            "host_unavailable",
            f"gh api {path} failed: {clean_text(completed.stderr, 300)}",
            retryable=True,
        )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise CaptainError("host_unavailable", "gh api returned unreadable JSON") from exc


class GitHubAdapter:
    name = "github"

    def __init__(self, repository: str, transport: Transport | None = None) -> None:
        if not _REPO_RE.match(repository):
            raise CaptainError(
                "policy_invalid", f"host.repository must be OWNER/NAME, got {repository!r}"
            )
        self.repository = repository
        self.transport = transport or _gh_transport

    @classmethod
    def from_remote(cls, repository: str | None, remote_url: str | None) -> GitHubAdapter:
        if repository:
            return cls(repository)
        if remote_url:
            normalized = normalize_remote_url(remote_url)
            host, _, path = normalized.partition("/")
            if host == "github.com" and _REPO_RE.match(path):
                return cls(path)
        raise CaptainError(
            "policy_invalid",
            "the github adapter needs host.repository (OWNER/NAME) for a non-github.com remote",
            needs_human=True,
        )

    def list_open_changes(self) -> list[HostChange]:
        changes: list[HostChange] = []
        for page in range(1, _MAX_PAGES + 1):
            pulls = self.transport(
                f"repos/{self.repository}/pulls?state=open&per_page=100&page={page}"
            )
            if not isinstance(pulls, list) or not pulls:
                break
            for pull in pulls:
                change = self._change(pull)
                if change is not None:
                    changes.append(change)
            if len(pulls) < 100:
                break
        for change in changes:
            change.reviews = self._reviews(change)
            change.checks = self._checks(change)
        return changes

    def _change(self, pull: Any) -> HostChange | None:
        if not isinstance(pull, dict):
            return None
        head = pull.get("head") or {}
        base = pull.get("base") or {}
        sha = str(head.get("sha") or "")
        number = pull.get("number")
        if not is_sha(sha) or not isinstance(number, int):
            return None
        head_repo = (head.get("repo") or {}).get("full_name")
        base_repo = (base.get("repo") or {}).get("full_name") or self.repository
        return HostChange(
            number=number,
            title=clean_text(str(pull.get("title") or ""), 160),
            head_ref=str(head.get("ref") or ""),
            head_sha=sha,
            base_ref=str(base.get("ref") or ""),
            url=clean_text(str(pull.get("html_url") or ""), 300),
            author=clean_text(str((pull.get("user") or {}).get("login") or ""), 80),
            body=str(pull.get("body") or "")[:20000],
            draft=bool(pull.get("draft")),
            from_fork=bool(head_repo) and str(head_repo).lower() != str(base_repo).lower(),
        )

    def _reviews(self, change: HostChange) -> list[dict[str, Any]]:
        raw = self.transport(
            f"repos/{self.repository}/pulls/{change.number}/reviews?per_page=100"
        )
        latest: dict[str, dict[str, Any]] = {}
        for review in raw if isinstance(raw, list) else []:
            if not isinstance(review, dict):
                continue
            state = str(review.get("state") or "").upper()
            if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                continue
            reviewer = clean_text(str((review.get("user") or {}).get("login") or ""), 80)
            latest[reviewer] = {
                "by": reviewer,
                "state": state,
                # A review counts only for the commit it was written against.
                "sha": str(review.get("commit_id") or ""),
            }
        return list(latest.values())

    def _checks(self, change: HostChange) -> list[dict[str, Any]]:
        # Queried by exact commit, never by branch name, so a result for an
        # earlier head can not be mistaken for the current one.
        raw = self.transport(
            f"repos/{self.repository}/commits/{change.head_sha}/check-runs?per_page=100"
        )
        runs = raw.get("check_runs") if isinstance(raw, dict) else None
        checks: list[dict[str, Any]] = []
        for run in runs if isinstance(runs, list) else []:
            if not isinstance(run, dict) or run.get("head_sha") != change.head_sha:
                continue
            checks.append(
                {
                    "name": clean_text(str(run.get("name") or ""), 120),
                    "status": str(run.get("status") or ""),
                    "conclusion": str(run.get("conclusion") or ""),
                    "sha": change.head_sha,
                }
            )
        return checks
