"""RQ-compatible Webhook descriptor."""

from __future__ import annotations

from typing import Any


class Webhook:
    """Drop-in for ``rq.Webhook`` / ``rq.webhook.Webhook`` (added in RQ 2.10).

    Note: Accepted on ``Queue.enqueue*`` so RQ 2.10+/3.x code runs without
    leaking ``webhooks`` into task kwargs. Webhooks are not dispatched by the
    compat layer (use sqlery's native webhook support if needed).
    """

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: int | float | None = None,
        **_ignored: Any,
    ):
        self.url = url
        self.headers = dict(headers) if headers else {}
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"Webhook(url={self.url!r})"

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Webhook):
            return NotImplemented
        return self.url == other.url and self.headers == other.headers


__all__ = ["Webhook"]
