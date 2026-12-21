"""One error type with a stable code, mirroring the engine's failure envelope."""

from __future__ import annotations

from typing import Any


class CaptainError(Exception):
    """An expected, reportable failure.

    ``code`` is the stable value consumers branch on. ``needs_human`` marks a
    stop that no agent may resolve by judgment alone.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        needs_human: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.needs_human = needs_human
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "needs_human": self.needs_human,
        }
        if self.details:
            payload["details"] = self.details
        return payload
