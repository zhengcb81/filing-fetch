"""Public capability values for one scheduled filing refresh."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path


class OwnerUnavailable(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReadingResumeRefused(OwnerUnavailable):
    """The read owner could not prove an existing run and did not dispatch."""


@dataclass(frozen=True)
class IdentityDeployment:
    root: Path
    workspace: Path
    python: str


@dataclass(frozen=True)
class Deployment:
    universe_origin: str | None = None
    pinned_rosters: Path | None = None
    identity: IdentityDeployment | None = None
    tick_seconds: float = 1200
    metadata_pages: int = 64
    acquisitions: int = 32
    reading_documents: int = 24
    max_item_attempts: int = 3
    retry_cooldown_seconds: float = 900.0
    lookback_days: int = 30
    lookback_days_by_kind: dict[str, int] = field(default_factory=dict)
    overlap_days: int = 7
    discovery: dict = field(default_factory=lambda: {
        "max_bytes": 8 * 1024 * 1024, "timeout_seconds": 45, "max_cost_usd": "0.00",
        "max_requests": 6,
    })
    acquisition: dict = field(default_factory=lambda: {
        "max_bytes": 64 * 1024 * 1024, "timeout_seconds": 120, "max_cost_usd": "0.00",
    })
    reading: dict = field(default_factory=lambda: {"timeout_seconds": 120})

    def status_limits(self) -> dict:
        limits: dict[str, object] = {
            "tick_seconds": self.tick_seconds, "metadata_pages": self.metadata_pages,
            "acquisitions": self.acquisitions, "reading_documents": self.reading_documents,
            "max_item_attempts": self.max_item_attempts,
            "retry_cooldown_seconds": self.retry_cooldown_seconds,
            "discovery": self.discovery, "acquisition": self.acquisition, "reading": self.reading,
        }
        if self.lookback_days_by_kind:
            limits["lookback_days_by_kind"] = dict(self.lookback_days_by_kind)
        return limits


def stable_key(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
    ).hexdigest()
