"""Optional repository-host adapters.

The core (discovery, dependency analysis, planning, the engine adapter) never
imports a host. An adapter only *adds* records and evidence; with the plain
``git`` adapter everything still works from refs alone.
"""

from __future__ import annotations

from ..errors import CaptainError
from ..gitio import Git
from ..policy import Policy
from .base import HostAdapter, HostChange
from .git_remote import GitRemoteAdapter
from .github import GitHubAdapter

__all__ = ["HostAdapter", "HostChange", "GitRemoteAdapter", "GitHubAdapter", "build_adapter"]


def build_adapter(policy: Policy, git: Git, remote: str) -> HostAdapter:
    if policy.host_adapter == "git":
        return GitRemoteAdapter()
    if policy.host_adapter == "github":
        return GitHubAdapter.from_remote(policy.host_repository, git.remote_url(remote))
    raise CaptainError("policy_invalid", f"unknown host adapter {policy.host_adapter!r}")
