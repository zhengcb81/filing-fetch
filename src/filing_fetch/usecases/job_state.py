"""Declared durable job state and observation operations."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol


class JobLock(Protocol):
    def release(self) -> None: ...


class JobState(Protocol):
    def acquire_lock(self, owner_job_id: str, timeout_seconds: float) -> JobLock: ...
    def load(self, owner_job_id: str) -> dict | None: ...
    def load_checked(self, owner_job_id: str, *, fix: bool) -> tuple[dict, bool]: ...
    def write_locked(self, record: dict) -> dict: ...


class JobDiagnostics(Protocol):
    def transition(self, record: dict, entry: dict) -> None: ...
    def publish(self, record: dict, *, started: bool) -> None: ...
    def failure(self, error: Exception, *, reason: str) -> tuple[dict, str]: ...
    def statement_detail(self, envelope: dict) -> dict | None: ...


class JobExecutor(Protocol):
    def execute(
        self, kind: str, request: dict[str, Any], *, timeout_seconds: float, stats: dict[str, int],
    ) -> tuple[dict[str, Any], dict[str, int]]: ...


@dataclass(frozen=True)
class RunCoordinates:
    owner_pid: int
    code_version: str
    run_id: str | None
    attempt_id: str | None


_MAX_ACTIONS = 50
_MAX_EVENTS = 50
NO_PROVIDER = {"provider_started": False, "usage_complete": True}


def timestamp_after(seconds: float = 0) -> str:
    return (
        datetime.now(UTC) + timedelta(seconds=seconds)
    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def empty_spend_evidence() -> dict[str, Any]:
    return {
        "phase_reached": None,
        "provider_started": None,
        "usage_complete": None,
        "cost_usd": None,
        "download_events": None,
    }


def record_event(record: dict, event: str, detail: dict[str, Any] | None = None) -> dict:
    entry: dict[str, Any] = {"at": timestamp_after(), "event": event}
    if detail:
        entry["detail"] = detail
    record["events"] = [*record.get("events", []), entry][-_MAX_EVENTS:]
    return record


def record_action(record: dict, action: str, idempotency_key: str) -> bool:
    """Append an action receipt. Returns False when this exact receipt was
    already recorded (caller then replays idempotently without re-applying)."""
    for entry in record.get("actions", []):
        if entry.get("action") == action and entry.get("idempotency_key") == idempotency_key:
            return False
    record["actions"] = [
        *record.get("actions", []),
        {"at": timestamp_after(), "action": action, "idempotency_key": idempotency_key},
    ][-_MAX_ACTIONS:]
    return True


def commit_transition(store: JobState, diagnostics: JobDiagnostics, record: dict, entry: dict) -> dict:
    """Persist the original transition before attempting to deliver diagnostics."""
    stored = store.write_locked(record)
    diagnostics.transition(stored, entry)
    return stored
