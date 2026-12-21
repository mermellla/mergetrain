"""Host adapter contract. Phase 1 adapters are read-only."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class HostChange:
    """One open change proposal as a host describes it.

    Every text field comes from people or agents outside the trust boundary and
    must be treated as data: nothing here is executed or used as authorization.
    """

    number: int
    title: str
    head_ref: str
    head_sha: str
    base_ref: str
    url: str = ""
    author: str = ""
    body: str = ""
    draft: bool = False
    from_fork: bool = False
    reviews: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)


class HostAdapter(Protocol):
    name: str

    def list_open_changes(self) -> list[HostChange]:
        """Open proposals with review and check evidence tied to exact head SHAs."""
        ...
