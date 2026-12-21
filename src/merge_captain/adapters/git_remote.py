"""Plain Git remote: no proposal objects, so discovery relies on refs alone."""

from __future__ import annotations

from .base import HostChange


class GitRemoteAdapter:
    name = "git"

    def list_open_changes(self) -> list[HostChange]:
        return []
