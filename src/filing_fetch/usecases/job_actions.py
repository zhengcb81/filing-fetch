"""Apply job actions without importing the production store or execution engine."""

from __future__ import annotations

from filing_fetch.jobs.ff_job_contracts import FFJobError, build_cost_view, job_spend_intent, retry_eligible, validate_action
import filing_fetch.jobs.ff_job_recovery as ff_job_recovery
from filing_fetch.domain.settings import FFSettings
from .job_state import (
    JobDiagnostics, JobState, NO_PROVIDER, commit_transition, empty_spend_evidence,
    record_action, record_event,
)


def act(
    store: JobState,
    owner_job_id: str,
    *,
    action: str,
    idempotency_key: str,
    sources: ff_job_recovery.RecoverySources,
    diagnostics: JobDiagnostics,
    expected_attempt: int | None = None,
    settings: FFSettings | None = None,
) -> tuple[dict, bool]:
    """Apply one declared action; returns (record, replayed).

    ``replayed=True`` means this (action, idempotency_key) receipt was already
    applied and the current durable state is returned without re-applying.
    """
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    validate_action(action)
    if action == "reconcile":
        return reconcile(store, owner_job_id, idempotency_key=idempotency_key,
                         sources=sources, diagnostics=diagnostics,
                         expected_attempt=expected_attempt, settings=effective_settings)
    if expected_attempt is not None:
        raise FFJobError("expected attempt only applies to reconcile", code="request_error")
    lock = store.acquire_lock(
        owner_job_id, timeout_seconds=effective_settings.job_action_lock_timeout_seconds
    )
    try:
        record = store.load(owner_job_id)
        if record is None:
            raise FFJobError(f"unknown owner_job_id: {owner_job_id}", code="request_error")
        for entry in record.get("actions", []):
            if entry.get("action") == action and entry.get("idempotency_key") == idempotency_key:
                return record, True
        if action == "cancel":
            return _act_cancel(store, diagnostics, record, idempotency_key), False
        return _act_retry(store, diagnostics, record, idempotency_key), False
    finally:
        lock.release()


def _act_cancel(store: JobState, diagnostics: JobDiagnostics, record: dict, idempotency_key: str) -> dict:
    status = record.get("status")
    if status == "unknown":
        raise FFJobError("unknown_requires_reconcile", code="request_error")
    if status != "queued":
        raise FFJobError(
            "cancel is only offered while queued; the engine is one bounded "
            "subprocess call with no interruption point",
            code="request_error",
        )
    record["status"] = "cancelled"
    record["status_known"] = True
    spend_intent = job_spend_intent(record["kind"], record["request"])
    evidence = {**NO_PROVIDER, "download_events": 0}
    cost, cost_state = build_cost_view(spend_intent, evidence)
    record["spend_evidence"] = evidence
    record["cost"] = cost
    record["cost_state"] = cost_state
    record_action(record, "cancel", idempotency_key)
    record_event(record, "cancelled", {"idempotency_key": idempotency_key})
    record["owner_pid"] = None
    return commit_transition(store, diagnostics, record, {"event": "cancelled"})


def _act_retry(store: JobState, diagnostics: JobDiagnostics, record: dict, idempotency_key: str) -> dict:
    status = record.get("status")
    if status == "unknown":
        raise FFJobError("unknown_requires_reconcile", code="request_error")
    if status not in {"failed", "cancelled"}:
        raise FFJobError("retry is only offered on failed or cancelled jobs", code="request_error")
    if not retry_eligible(record):
        raise FFJobError(
            "retry refused: recorded spend evidence does not prove a re-run "
            "is free of prior spend",
            code="request_error",
        )
    record["status"] = "queued"
    record["status_known"] = True
    record["error"] = None
    record["cost"] = None
    record["cost_state"] = "not_applicable"
    record["spend_evidence"] = empty_spend_evidence()
    record["provider_phase_reached"] = False
    record["owner_pid"] = None
    record["run_deadline_at"] = None
    record_action(record, "retry", idempotency_key)
    record_event(record, "retry_queued", {"idempotency_key": idempotency_key})
    return commit_transition(store, diagnostics, record, {"event": "retry_queued"})


def reconcile(
    store: JobState,
    owner_job_id: str,
    *,
    idempotency_key: str,
    sources: ff_job_recovery.RecoverySources,
    diagnostics: JobDiagnostics,
    expected_attempt: int | None = None,
    settings: FFSettings | None = None,
) -> tuple[dict, bool]:
    """Re-check the owner's actual state for an unknown job (never re-sends).

    The read-only reuse path of the same engine answers whether the filing /
    statements data now exists in the durable company-wiki catalog; the answer
    lands as succeeded/failed with the prior spend evidence carried forward.
    """
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    record, changed = store.load_checked(owner_job_id, fix=True)
    if changed:
        diagnostics.publish(record, started=False)
    if expected_attempt is not None and record.get("attempts") != expected_attempt:
        raise FFJobError("reconcile attempt changed", code="request_error")
    # The action receipt is checked BEFORE the status gate: a replayed
    # reconcile must return the landed state, not a refusal.
    for entry in record.get("actions", []):
        if entry.get("action") == "reconcile" and entry.get("idempotency_key") == idempotency_key:
            return record, True
    if record.get("status") != "unknown":
        raise FFJobError(
            "reconcile is only offered on jobs whose status is unknown",
            code="request_error",
        )
    lock = store.acquire_lock(
        owner_job_id, timeout_seconds=effective_settings.job_reconcile_lock_timeout_seconds
    )
    try:
        current = store.load(owner_job_id)
        if current is None:
            raise FFJobError(f"unknown owner_job_id: {owner_job_id}", code="request_error")
        if expected_attempt is not None and current.get("attempts") != expected_attempt:
            raise FFJobError("reconcile attempt changed", code="request_error")
        if current.get("status") != "unknown":
            # Another process reconciled first: replay idempotently.
            return current, True
        for entry in current.get("actions", []):
            if entry.get("action") == "reconcile" and entry.get("idempotency_key") == idempotency_key:
                return current, True
        status, error, result = ff_job_recovery.query_recovery(
            current["kind"], current["request"], owner_job_id=owner_job_id,
            sources=sources,
        )
        current["status"] = status
        current["status_known"] = True
        current["error"] = error
        current["result"] = result
        if result is not None:
            current["derived_by"] = "reconcile_read_only"
        # Cost stays with the lost run's evidence: a reconcile query is
        # read-only and cannot certify the interrupted run's spend.
        record_action(current, "reconcile", idempotency_key)
        record_event(current, "reconciled", {"landed_status": status})
        current["owner_pid"] = None
        return commit_transition(store, diagnostics, current, {"event": "reconciled", "landed_status": status}), False
    finally:
        lock.release()
