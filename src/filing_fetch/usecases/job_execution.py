"""Execute the acquired job against its declared state and effect ports."""

from __future__ import annotations

import logging
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.jobs.ff_job_contracts import (
    FILING_SPEND_CONTRACT,
    FFJobError,
    build_cost_view,
    build_result_view,
    companion_may_acquire,
    cost_for_pending,
    declared_free_source,
    error_view_from_exception,
    filing_may_contact_provider,
    job_spend_intent,
)
from filing_fetch.jobs.ff_operation_usage import original_operation_usage
from filing_fetch.domain.settings import FFSettings
from .job_state import (
    JobDiagnostics, JobExecutor, JobState, NO_PROVIDER, RunCoordinates,
    commit_transition, empty_spend_evidence, record_event, timestamp_after,
)

_LOGGER = logging.getLogger("filing_fetch.usecases.job_execution")


def run_job(
    store: JobState,
    owner_job_id: str,
    *,
    coordinates: RunCoordinates,
    engine: JobExecutor,
    diagnostics: JobDiagnostics,
    timeout_seconds: float,
    settings: FFSettings | None = None,
) -> tuple[dict, bool]:
    """Execute one queued job. Returns (record, executed).

    ``executed=False`` means the call was an idempotent no-op: the job was
    already terminal and the durable record is returned untouched. The lock
    is held for the whole engine call so concurrent runs serialize.
    """
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    lock = store.acquire_lock(
        owner_job_id, timeout_seconds=effective_settings.job_run_lock_timeout_seconds
    )
    try:
        record = store.load(owner_job_id)
        if record is None:
            raise FFJobError(f"unknown owner_job_id: {owner_job_id}", code="request_error")
        status = record.get("status")
        if status in {"succeeded", "failed", "cancelled"}:
            return record, False
        if status == "running":
            raise FFJobError(
                f"job {owner_job_id} is already running in another process",
                code="request_error",
            )
        if status == "unknown":
            raise FFJobError(
                "job state is unknown; reconcile is the only allowed action",
                code="request_error",
            )
        record["attempts"] = record.get("attempts", 0) + 1
        record.pop("failure_detail", None)
        record.pop("statement_feedback", None)
        record["diagnostic_execution"] = {
            "surface": "ff-job", "code_version": coordinates.code_version, "input_ref": record.get("request_hash"),
        }
        record["feedback_identity"] = {
            "run_id": coordinates.run_id or owner_job_id,
            "attempt_id": coordinates.attempt_id or str(record["attempts"]),
        }
        record["feedback_delivery_tracked"] = True
        record["status"] = "running"
        record["status_known"] = True
        record["started_at"] = record.get("started_at") or timestamp_after()
        record["run_deadline_at"] = timestamp_after(timeout_seconds)
        record["owner_pid"] = coordinates.owner_pid
        record["heartbeat_at"] = timestamp_after()
        record["provider_phase_reached"] = False
        spend_intent = job_spend_intent(record["kind"], record["request"])
        record["cost"], record["cost_state"] = cost_for_pending(spend_intent, "running")
        record["spend_evidence"] = empty_spend_evidence()
        record_event(record, "run_started", {
            "pid": record["owner_pid"],
            "timeout_seconds": timeout_seconds,
        })
        record = commit_transition(store, diagnostics, record, {"event": "run_started", "pid": record["owner_pid"]})
        diagnostics.publish(record, started=True)
        landed = _execute(store, record, engine=engine, diagnostics=diagnostics, timeout_seconds=timeout_seconds)
        diagnostics.publish(landed, started=False)
        return landed, True
    finally:
        lock.release()


def _execute(
    store: JobState,
    record: dict,
    *,
    engine: JobExecutor,
    diagnostics: JobDiagnostics,
    timeout_seconds: float,
) -> dict:
    owner_job_id = record["owner_job_id"]
    stats: dict[str, int] = {"calls": 0, "downloads": 0}
    kind = record["kind"]
    try:
        envelope, stats = engine.execute(kind, record["request"], timeout_seconds=timeout_seconds, stats=stats)
    except FilingFetchError as exc:
        record["failure_detail"], _ = diagnostics.failure(exc, reason=exc.code)
        return _land_terminal(
            store, diagnostics, record, stats=stats, observation=_observation_of(exc),
            error=error_view_from_exception(exc, owner_job_id),
        )
    except Exception as exc:  # noqa: BLE001 - an honest terminal failure envelope
        _LOGGER.debug("job execution fatal error for %s: %s", owner_job_id, type(exc).__name__, exc_info=True)
        record["failure_detail"], message = diagnostics.failure(exc, reason="fatal")
        failure = {
            "code": "fatal",
            "message": message,
            "owner": "filing-fetch",
            "retryable": False,
            "next_actions": ["reconcile"],
            "correlation_id": owner_job_id,
        }
        return _land_terminal(store, diagnostics, record, stats=stats, observation=None, error=failure)
    if kind == "statements.acquire":
        snapshot = diagnostics.statement_detail(envelope)
        if snapshot is not None:
            record["statement_feedback"] = snapshot
    observation = _envelope_observation(kind, record["request"], envelope)
    result = None
    error = None
    try:
        result = build_result_view(kind, envelope, stats)
    except FFJobError as exc:
        # The owner has already answered. A bad public result must still
        # terminate the original attempt with its observed usage and fee.
        record["failure_detail"], _ = diagnostics.failure(exc, reason=exc.code)
        error = error_view_from_exception(exc, owner_job_id)
    if error is None and kind == "transcript.acquire" and envelope.get("status") not in {"reused", "downloaded"}:
        error = error_view_from_exception(
            FilingFetchError(
                str(envelope.get("reason") or "transcript_unavailable"),
                code="not_found" if envelope.get("status") == "not_found" else "upstream_error",
            ),
            owner_job_id,
        )
        error["retryable"] = envelope.get("retryable") is True
    return _land_terminal(
        store, diagnostics, record, stats=stats,
        observation=observation,
        error=error, result=result, envelope=envelope,
    )


def _envelope_observation(
    kind: str, request: dict[str, Any], envelope: dict[str, Any],
) -> dict[str, Any] | None:
    """Use producer usage for each stage that can spend."""
    if kind == "transcript.acquire":
        if envelope.get("status") in ("reused", "unknown_publication", "ambiguous"):
            return NO_PROVIDER
        return {
            "provider_started": envelope.get("provider_started"),
            "usage_complete": envelope.get("provider_usage_complete"),
        }
    if kind == "statements.acquire":
        usage = envelope.get("usage")
        if not isinstance(usage, dict):
            return None
        requests = usage.get("http_requests")
        if type(requests) is not int:
            return None
        return {
            "provider_started": requests > 0,
            "usage_complete": True,
            "cost_usd": usage.get("cost_usd"),
        }

    filing = envelope.get("filing") or {}
    observation = original_operation_usage(
        envelope.get("acquisition_observation"), filing.get("acquisition_failure"),
    ) or filing.get("upstream_cause")
    if not filing_may_contact_provider(request):
        observation = NO_PROVIDER
    if not companion_may_acquire(request):
        return observation

    transcript = envelope.get("transcript") or {}
    if transcript.get("status") in {
        "not_requested", "not_applicable", "not_run", "period_unresolved",
        "reused", "unknown_publication", "contract_pending", "ambiguous",
    } or (transcript.get("provider_started") is False
          and transcript.get("provider_usage_complete") is True):
        return observation

    # The transcript result exposes usage but not a complete fee account.
    # A known filing cost cannot stand in for the combined job cost.
    started = ((observation or {}).get("provider_started") is True
               or transcript.get("provider_started") is True)
    return {"provider_started": True if started else None, "usage_complete": False}


def _observation_of(exc: FilingFetchError) -> dict[str, Any] | None:
    original = original_operation_usage(exc.acquisition_observation, exc.acquisition_failure)
    if original is not None:
        return original
    cause = exc.upstream_cause or {}
    if cause.get("operation", exc.stage) in {"identify", "query", "local_prepare", "resolve"}:
        return NO_PROVIDER
    return exc.upstream_cause


def _land_terminal(
    store: JobState,
    diagnostics: JobDiagnostics,
    record: dict,
    *,
    stats: dict[str, int],
    observation: dict[str, Any] | None,
    error: dict[str, Any] | None,
    result: dict[str, Any] | None = None,
    envelope: dict[str, Any] | None = None,
) -> dict:
    """Write the engine outcome as one durable terminal transition.

    Success and business failure both count as a completed engine execution;
    an unexpected crash leaves execution_count untouched so the audit trail
    distinguishes "engine answered" from "run process died".
    """
    spend_intent = job_spend_intent(record["kind"], record["request"])
    downloads = stats.get("downloads", 0)
    observation = NO_PROVIDER if spend_intent == "reuse_only" else (observation or {})
    started = observation.get("provider_started")
    complete = observation.get("usage_complete")
    if started is False and downloads > 0:
        started = None
        complete = False
    receipt_complete = type(started) is bool and complete is True
    phase_reached = True if started is True or downloads > 0 else (
        False if receipt_complete else None
    )
    evidence = {
        "phase_reached": phase_reached,
        "provider_started": started,
        "usage_complete": complete,
        "cost_usd": observation.get("cost_usd"),
        "download_events": downloads if receipt_complete or downloads > 0 else None,
    }
    if record["kind"] == "filing.acquire":
        evidence["contract"] = FILING_SPEND_CONTRACT
    cost, cost_state = build_cost_view(spend_intent, evidence)
    free_source = declared_free_source(record)
    unknown = (
        error is not None
        and spend_intent != "reuse_only"
        and not receipt_complete
        and not free_source
    )
    record["status"] = "unknown" if unknown else ("succeeded" if error is None else "failed")
    record["status_known"] = not unknown
    if error is not None and unknown:
        error = dict(error, retryable=False, next_actions=["reconcile"])
    record["spend_evidence"] = evidence
    record["provider_phase_reached"] = phase_reached is True
    record["cost"] = cost
    record["cost_state"] = cost_state
    record["error"] = error
    record["result"] = result
    record["execution_count"] = record.get("execution_count", 0) + 1
    record["heartbeat_at"] = timestamp_after()
    outcome = envelope.get("status") if isinstance(envelope, dict) else None
    event = {
        "status": record["status"],
        "engine_status": outcome,
        "calls": stats.get("calls", 0),
        "downloads": downloads,
    }
    record_event(record, "run_finished", event)
    record["owner_pid"] = None
    return commit_transition(store, diagnostics, record, {"event": "run_finished", **event})
