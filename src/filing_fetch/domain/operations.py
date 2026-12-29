"""Pure CWP operation/result interpretation (ensure/resolve/close-gap payloads).

Domain layer: zero I/O. The CWP producer owns storage, provenance and the
original bytes; this module only validates and interprets the published
operation payloads (status/outcome/download_events consistency, the FF-1
candidate detail contract, gap plans and local-preparation diagnostics) and
builds the pathless handles.
"""

from __future__ import annotations

import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_provider_cause import (
    diagnose_acquisition_failure,
    validated_acquisition_failure,
    validated_acquisition_observation,
    source_condition,
)
from filing_fetch.transport.ff_source_failure import invalid_result, matches_source_operation
from filing_fetch.transport.ff_pathless_payload import contains_physical_field as _contains_physical_field
from filing_fetch.jobs.ff_local_preparation_observation import (
    local_preparation_observation as _local_preparation_observation,
)
from filing_fetch.jobs.ff_source_candidate import (
    interpret_operation_candidates as _interpret_operation_candidates,
    validate_source_candidate,
)
from filing_fetch.domain.stats import record_download_events

_SOURCE_OPERATION_VERSION = "1.0"
_SOURCE_OPERATION_FIELDS = frozenset(
    {
        "operation_schema_version",
        "operation",
        "status",
        "request_id",
        "outcome",
        "download_events",
        "policy_hash",
        "source_ref",
        "candidate",
        "gap_plan",
        "acquisition_failure",
        "acquisition_observation",
        "local_preparation",
        # FF-1: optional candidate detail for ambiguous/not_found operations
        # and the optional machine-readable non-completed reason. Both stay
        # optional forever; legacy payloads without them validate unchanged.
        "candidates",
        "reason",
    }
)
_SOURCE_OPERATION_STATUSES = frozenset(
    {
        "completed",
        "gap",
        "ambiguous",
        "not_found",
        "unavailable",
        "blocked",
    }
)
# FF-1 candidate-detail contract (consumed here, produced by the CWP lane
# under the same shared text): candidates ride only ambiguous/not_found
# operations. FF reads the fields it uses; the producer may add extension
# fields and new business reasons, and the candidate list is never capped.
_OPERATION_CANDIDATE_STATUSES = frozenset({"ambiguous", "not_found"})
# The optional top-level reason is a closed-set machine token for a
# non-completed status (same token shape as local_preparation reasons).
_OPERATION_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,79}")


def _validated_operation_candidates(
    payload: dict[str, Any],
    *,
    operation: str,
    upstream_cause: dict[str, Any] | None,
    receipt: dict[str, Any] | None,
    observation: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """FF-1: validate the optional candidate detail and machine reason.

    Shared contract with the CWP producer lane: ``candidates`` is a
    ``list[object]`` legal only on ambiguous/not_found operations (a
    completed/gap payload carrying it is invalid, fail-closed), and
    ``reason`` is an optional closed-set machine token for a non-completed
    status. Both fields stay optional; payloads without them pass through
    unchanged.

    FF-G02: the candidate list itself is never a gate. It is read with the
    one shared interpretation rule (ff_source_candidate), which keeps every
    record it can interpret and isolates a record it cannot; the isolation
    lines come back as diagnostics. A real top-level protocol error (the
    wrong status, a payload that is not a list) still fails closed.
    """
    status = payload.get("status")
    reason = payload.get("reason")
    raw_candidates = payload.get("candidates")

    def _invalid(message: str) -> FilingFetchError:
        return FilingFetchError(
            message, code="upstream_error",
            upstream_cause=upstream_cause or source_condition(
                operation, "invalid_producer_schema"),
            acquisition_failure=receipt,
            acquisition_observation=observation,
        )

    if reason is not None:
        if (status == "completed"
                or not isinstance(reason, str)
                or not _OPERATION_REASON_RE.fullmatch(reason)):
            raise _invalid("company-wiki operation reason is invalid")
    if raw_candidates is None:
        return payload, []
    if status not in _OPERATION_CANDIDATE_STATUSES:
        # completed/gap (and every other status) must not carry candidates.
        raise _invalid("company-wiki operation candidates are invalid")
    if not isinstance(raw_candidates, list):
        raise _invalid("company-wiki operation candidates are invalid")
    records, isolated = _interpret_operation_candidates(raw_candidates)
    return {**payload, "candidates": records}, isolated


def _validated_operation(payload: dict[str, Any], operation: str) -> dict[str, Any]:
    """Validate one operation payload against the published contract."""
    result, _isolated = _validated_operation_detail(payload, operation)
    return result


def _validated_operation_detail(
    payload: dict[str, Any], operation: str,
) -> tuple[dict[str, Any], list[str]]:
    """Validate one operation payload and report the candidate isolations.

    The isolation lines are the FF-G02 diagnostics for the candidate records
    the reader could not interpret. They explain the evidence that is
    missing; they never change the business outcome.
    """
    if not isinstance(payload, dict):
        raise FilingFetchError(
            "company-wiki operation result must be an object", code="upstream_error",
            upstream_cause=source_condition(operation, "invalid_producer_schema"),
        )
    upstream_cause = diagnose_acquisition_failure(
        operation, payload.get("acquisition_failure")
    )
    receipt = validated_acquisition_failure(payload.get("acquisition_failure"))
    observation = validated_acquisition_observation(
        payload.get("acquisition_observation"))
    if (
        payload.get("operation_schema_version") != _SOURCE_OPERATION_VERSION
        or payload.get("operation") != operation
    ):
        raise FilingFetchError(
            "company-wiki operation contract is unsupported", code="upstream_error",
            upstream_cause=upstream_cause or source_condition(operation, "invalid_producer_schema"),
            acquisition_failure=receipt,
            acquisition_observation=observation,
        )
    if not isinstance(payload.get("status"), str) or payload["status"] not in _SOURCE_OPERATION_STATUSES:
        raise FilingFetchError(
            "company-wiki operation status is invalid", code="upstream_error",
            upstream_cause=upstream_cause or source_condition(operation, "invalid_producer_schema"),
            acquisition_failure=receipt,
            acquisition_observation=observation,
        )
    payload, isolated = _validated_operation_candidates(
        payload, operation=operation, upstream_cause=upstream_cause,
        receipt=receipt, observation=observation,
    )
    local = payload.get("local_preparation")
    if local is not None:
        checked_local = _validated_local_refusal(local, payload["status"])
        if checked_local is None:
            raise invalid_result(operation)
        payload = {**payload, "local_preparation": checked_local}
    if _contains_physical_field({
        key: value for key, value in payload.items() if key != "acquisition_failure"
    }):
        raise FilingFetchError(
            "company-wiki operation result leaked a physical location", code="upstream_error",
            upstream_cause=upstream_cause or source_condition(
                operation, "invalid_producer_schema",
            ),
            acquisition_failure=receipt,
            acquisition_observation=observation,
        )
    request_id = payload.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or request_id != request_id.strip()
    ):
        raise FilingFetchError(
            "company-wiki operation request_id is invalid", code="upstream_error",
            upstream_cause=upstream_cause,
            acquisition_failure=receipt,
            acquisition_observation=observation,
        )
    result = {key: value for key, value in payload.items() if key in _SOURCE_OPERATION_FIELDS}
    policy_hash = result.get("policy_hash")
    if policy_hash is not None and (
        not isinstance(policy_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", policy_hash)
    ):
        # Current physical read policy is enforced by company-wiki on open.
        result["policy_hash"] = None
    return result, isolated


def _validated_local_refusal(local: Any, status: str) -> dict[str, Any] | None:
    fields = {"status", "reason", "blocks_download", "causes"}
    if (not isinstance(local, dict) or set(local) not in (fields, fields | {"local_read_budget"})
            or status not in ("blocked", "unavailable", "ambiguous") or local.get("status") != status
            or local.get("blocks_download") is not True or not isinstance(local.get("causes"), list)
            or not all(isinstance(token, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", token)
                       for token in [local.get("reason"), *local["causes"]])):
        return None
    if "local_read_budget" in local and _local_preparation_observation_from_operation(local) is None:
        return {key: value for key, value in local.items() if key != "local_read_budget"}
    return local


def legacy_ensure_refusal(payload: dict[str, Any]) -> FilingFetchError | None:
    """Keep an older local match diagnostic when the enclosing ensure did not succeed."""
    status = payload.get("status")
    if status not in ("missing", "ambiguous"):
        return None
    result = {
        "status": "not_found" if status == "missing" else "ambiguous",
        "acquisition_failure": payload.get("acquisition_failure"),
        "acquisition_observation": payload.get("acquisition_observation"),
    }
    acquisition = payload.get("acquisition")
    local = acquisition.get("local_preparation") if isinstance(acquisition, dict) else None
    if isinstance(local, dict) and local.get("status") in ("blocked", "unavailable", "ambiguous"):
        checked_local = _validated_local_refusal(local, local["status"])
        if checked_local is not None:
            result.update(status=checked_local["status"], local_preparation=checked_local)
    return _source_operation_refusal(result, "ensure")


def _local_preparation_observation_from_operation(
    local: dict[str, Any],
) -> dict[str, Any] | None:
    """Adapt CWP's validated owner counters to FF's existing local-IO envelope."""
    budget = local.get("local_read_budget")
    if not isinstance(budget, dict):
        return None
    limits = budget.get("limits")
    if not isinstance(limits, dict):
        return None
    local_limits = {
        key: limits.get(key)
        for key in ("max_candidates", "max_bytes", "timeout_seconds")
    }
    payload = {
        "status": local.get("status"),
        "reason": local.get("reason"),
        "blocks_download": local.get("blocks_download"),
        "operations": [budget],
        "diagnostics": [{"reason": reason} for reason in local.get("causes", [])],
    }
    return _local_preparation_observation(payload, local_limits)


def _pathless_operation_gap(result: dict[str, Any], *, operation: str) -> dict[str, Any]:
    plan = result.get("gap_plan")
    if (
        not isinstance(plan, dict)
        or plan.get("schema_version") != "1.0"
        or not isinstance(plan.get("gap_hash"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", plan["gap_hash"])
        or plan.get("request_id") != result["request_id"]
    ):
        raise FilingFetchError("company-wiki gap plan is incomplete", code="upstream_error")
    if (
        result.get("outcome") != "gap"
        or result.get("download_events") != 0
    ):
        raise FilingFetchError("company-wiki gap receipt is inconsistent", code="upstream_error")

    resolution = {
        "status": "missing",
        "reason": "metadata_only_gap_plan",
        "request_id": result["request_id"],
        "resolution_envelope": {"policy_hash": result.get("policy_hash")},
    }
    gap = {"status": "gap", "gap_plan": plan, "resolution": resolution}
    upstream_cause = diagnose_acquisition_failure(
        operation, result.get("acquisition_failure")
    )
    if upstream_cause is not None:
        gap["upstream_cause"] = upstream_cause
    receipt = validated_acquisition_failure(result.get("acquisition_failure"))
    if receipt is not None:
        gap["acquisition_failure"] = receipt
    observation = validated_acquisition_observation(
        result.get("acquisition_observation"))
    if observation is not None:
        gap["acquisition_observation"] = observation
    return gap


def failed_legacy_operation(
    payload: dict[str, Any], *, operation: str, expected_request_id: str,
    producer_exit_code: int,
) -> FilingFetchError:
    """Bind a nonzero legacy reply before consuming its validated failure facts."""
    if not matches_source_operation(payload, action=operation, expected_request_id=expected_request_id):
        return invalid_result(operation, producer_exit_code)
    try:
        result, isolated = _validated_operation_detail(payload, operation)
    except FilingFetchError as failure:
        failure.producer_exit_code = producer_exit_code
        return failure
    if (result["status"] not in {"blocked", "unavailable", "ambiguous", "not_found"}
            or result.get("source_ref") is not None or result.get("candidate") is not None
            or type(result.get("download_events")) is not int
            or result["download_events"] != 0 or result.get("outcome") is not None):
        return invalid_result(operation, producer_exit_code)
    return _source_operation_refusal(
        result, operation, producer_exit_code=producer_exit_code,
        candidate_diagnostics=isolated,
    )


def _source_operation_refusal(
    result: dict[str, Any], operation: str, *, producer_exit_code: int | None = None,
    candidate_diagnostics: list[str] | None = None,
) -> FilingFetchError:
    errors = {
        "ambiguous": ("ambiguous", "ambiguous"),
        "not_found": ("not_found", "not_found"),
        "unavailable": ("upstream_error", "upstream_error"),
        "blocked": ("source_blocked", "source_operation"),
    }
    code, stage = errors.get(result["status"], ("upstream_error", "source_operation"))
    local = result.get("local_preparation")
    local_cause = None
    local_observation = None
    if isinstance(local, dict):
        local_cause = source_condition(operation, local["reason"])
        local_cause.update(provider_started=False, usage_complete=True)
        if "local_read_budget" in local:
            local_observation = _local_preparation_observation_from_operation(local)
    # FF-1: the validated candidate detail rides only the disambiguation
    # codes; the optional machine reason token joins the message so every
    # envelope (v1/v2/job) sees it without a new protocol field.
    detail = result.get("candidates")
    candidates = detail if detail and result["status"] in _OPERATION_CANDIDATE_STATUSES else None
    machine_reason = result.get("reason")
    message = f"company-wiki {operation} {result['status']}"
    if isinstance(machine_reason, str):
        message = f"{message}: {machine_reason}"
    return FilingFetchError(
        message,
        code=code,
        stage=stage,
        candidates=candidates,
        # FF-G02: the candidate records the reader could not interpret ride
        # the existing per-candidate trace, so the missing evidence is
        # explainable without repeating any producer value.
        debug_trace=list(candidate_diagnostics) if candidate_diagnostics else None,
        producer_exit_code=producer_exit_code,
        upstream_cause=diagnose_acquisition_failure(
            operation, result.get("acquisition_failure")
        ) or local_cause or source_condition(
            operation,
            machine_reason
            if isinstance(machine_reason, str) and machine_reason
            else ("source_not_found" if result["status"] == "not_found" else "unknown"),
        ),
        acquisition_failure=validated_acquisition_failure(result.get("acquisition_failure")),
        acquisition_observation=validated_acquisition_observation(
            result.get("acquisition_observation")),
        local_preparation_observation=local_observation,
    )


def interpret_pathless_operation(
    payload: dict[str, Any],
    *,
    operation: str,
    request: dict[str, Any],
    company_identity: dict[str, Any],
    source_identity: dict[str, Any] | None = None,
    stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Interpret one catalog reply without issuing another acquisition."""
    result, isolated = _validated_operation_detail(payload, operation)
    if result["status"] not in {"completed", "gap"}:
        raise _source_operation_refusal(result, operation, candidate_diagnostics=isolated)

    def invalid_receipt(message: str) -> FilingFetchError:
        return FilingFetchError(
            message,
            code="upstream_error",
            upstream_cause=source_condition(operation, "invalid_producer_schema"),
        )

    events = result.get("download_events")
    if type(events) is not int or events not in (0, 1):
        raise invalid_receipt("company-wiki operation download_events is invalid")
    if result["status"] == "gap":
        gap = _pathless_operation_gap(result, operation=operation)
        if isinstance(company_identity, dict) and company_identity:
            gap["company_identity"] = dict(company_identity)
        if stats is not None:
            stats["downloads"] = 0
        return gap
    outcome = result.get("outcome")
    if not isinstance(outcome, str) or outcome not in {"reused_existing", "reused_after_discovery", "downloaded_new"}:
        raise invalid_receipt("company-wiki operation outcome is invalid")
    if (outcome == "downloaded_new") != (events == 1):
        raise invalid_receipt("company-wiki operation download receipt is inconsistent")

    handle = validate_source_candidate(
        result.get("candidate"), result.get("source_ref"), request_id=result["request_id"],
        request=request, company_identity=company_identity, source_identity=source_identity,
        context="operation",
    )
    handle["resolution_outcome"] = outcome
    handle["download_events"] = events
    handle["operation_receipt"] = {
        "operation_schema_version": _SOURCE_OPERATION_VERSION,
        "operation": operation,
        "request_id": result["request_id"],
        "outcome": outcome,
        "download_events": events,
        "policy_hash": result.get("policy_hash"),
    }
    observation = validated_acquisition_observation(
        result.get("acquisition_observation"))
    if observation is not None:
        handle["acquisition_observation"] = observation
    record_download_events(stats, handle)
    return handle
