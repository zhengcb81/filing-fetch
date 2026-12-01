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

from ff_errors import FilingFetchError
from ff_provider_cause import (
    diagnose_acquisition_failure,
    validated_acquisition_failure,
    validated_acquisition_observation,
    source_condition,
)
from ff_source_failure import invalid_result, matches_source_operation
from ff_pathless_payload import contains_physical_field as _contains_physical_field
from ff_local_preparation_observation import (
    local_preparation_observation as _local_preparation_observation,
)
from ff_source_candidate import (
    CANDIDATE_DETAIL_FIELDS as _CANDIDATE_DETAIL_FIELDS,
    CANDIDATE_DETAIL_LIMIT as _CANDIDATE_DETAIL_LIMIT,
    validate_source_candidate,
)
from filing_fetch.domain.stats import _record_download_events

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
# operations; every item is a closed pathless field set; at most 5 items
# (field set and limit shared with ff_source_candidate so the error-envelope
# projection cannot drift from intake validation).
_OPERATION_CANDIDATE_STATUSES = frozenset({"ambiguous", "not_found"})
_OPERATION_CANDIDATE_PUBLICATION_STATUSES = frozenset({"known", "unknown", "future"})
_OPERATION_CANDIDATE_EXCLUSION_REASONS = frozenset(
    {
        "published_date_unknown",
        "fiscal_year_mismatch",
        "multiple_candidates",
        "identity_mismatch",
        "capture_not_ready",
        "other_excluded",
    }
)
_URN_RE = re.compile(r"urn:[a-z0-9][a-z0-9.:-]{0,255}")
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
) -> dict[str, Any]:
    """FF-1: validate the optional candidate detail and machine reason.

    Shared contract with the CWP producer lane: ``candidates`` is a
    ``list[object]`` legal only on ambiguous/not_found operations (a
    completed/gap payload carrying it is invalid, fail-closed), each item is
    exactly the closed pathless field set below, and there are at most five
    items. ``reason`` is an optional closed-set machine token for a
    non-completed status. Both fields stay optional; payloads without them
    pass through unchanged.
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
        return payload
    if status not in _OPERATION_CANDIDATE_STATUSES:
        # completed/gap (and every other status) must not carry candidates.
        raise _invalid("company-wiki operation candidates are invalid")
    if not isinstance(raw_candidates, list) or len(raw_candidates) > _CANDIDATE_DETAIL_LIMIT:
        raise _invalid("company-wiki operation candidates are invalid")
    validated: list[dict[str, Any]] = []
    for item in raw_candidates:
        if not isinstance(item, dict) or set(item) != _CANDIDATE_DETAIL_FIELDS:
            raise _invalid("company-wiki operation candidates are invalid")
        copy = dict(item)
        for field in ("document_id", "title", "document_kind"):
            value = copy[field]
            if field == "document_id":
                if (not isinstance(value, str) or not value.strip()
                        or value != value.strip() or not _URN_RE.fullmatch(value)):
                    raise _invalid("company-wiki operation candidates are invalid")
            elif not isinstance(value, str) or not value.strip() or value != value.strip():
                raise _invalid("company-wiki operation candidates are invalid")
        for field in ("provider", "provider_document_id", "form_type",
                      "fiscal_period", "language"):
            value = copy[field]
            if value is not None and (not isinstance(value, str) or not value.strip()
                                      or value != value.strip()):
                raise _invalid("company-wiki operation candidates are invalid")
        fiscal_year = copy["fiscal_year"]
        if fiscal_year is not None and type(fiscal_year) is not int:
            raise _invalid("company-wiki operation candidates are invalid")
        sha = copy["content_sha256"]
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise _invalid("company-wiki operation candidates are invalid")
        if type(copy["byte_size"]) is not int or copy["byte_size"] < 0:
            raise _invalid("company-wiki operation candidates are invalid")
        publication_status = copy["publication_status"]
        if not isinstance(publication_status, str) or publication_status not in _OPERATION_CANDIDATE_PUBLICATION_STATUSES:
            raise _invalid("company-wiki operation candidates are invalid")
        exclusion_reason = copy["exclusion_reason"]
        if not isinstance(exclusion_reason, str) or exclusion_reason not in _OPERATION_CANDIDATE_EXCLUSION_REASONS:
            raise _invalid("company-wiki operation candidates are invalid")
        validated.append(copy)
    return {**payload, "candidates": validated}


def _validated_operation(payload: dict[str, Any], operation: str) -> dict[str, Any]:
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
    payload = _validated_operation_candidates(payload, operation=operation,
                                               upstream_cause=upstream_cause,
                                               receipt=receipt, observation=observation)
    local = payload.get("local_preparation")
    local_fields = {"status", "reason", "blocks_download", "causes"}
    if local is not None and (
        not isinstance(local, dict)
        or set(local) not in (local_fields, local_fields | {"local_read_budget"})
        or not isinstance(local.get("status"), str)
        or local["status"] not in {"blocked", "unavailable", "ambiguous"}
        or local.get("status") != payload.get("status") or local.get("blocks_download") is not True
        or not isinstance(local.get("causes"), list)
        or not all(isinstance(x, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", x)
                   for x in [local.get("reason"), *local.get("causes", [])])
    ):
        raise invalid_result(operation)
    if isinstance(local, dict) and "local_read_budget" in local:
        if _local_preparation_observation_from_operation(local) is None:
            # Optional counters are not authority over the actual blocked outcome.
            # Copy the public core so bad diagnostics cannot leak or mutate input.
            payload = {**payload, "local_preparation": {
                key: value for key, value in local.items() if key != "local_read_budget"
            }}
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
    return result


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
        result = _validated_operation(payload, operation)
    except FilingFetchError as failure:
        failure.producer_exit_code = producer_exit_code
        return failure
    if (result["status"] not in {"blocked", "unavailable", "ambiguous", "not_found"}
            or result.get("source_ref") is not None or result.get("candidate") is not None
            or type(result.get("download_events")) is not int
            or result["download_events"] != 0 or result.get("outcome") is not None):
        return invalid_result(operation, producer_exit_code)
    return _source_operation_refusal(result, operation, producer_exit_code=producer_exit_code)


def _source_operation_refusal(
    result: dict[str, Any], operation: str, *, producer_exit_code: int | None = None,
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
        producer_exit_code=producer_exit_code,
        upstream_cause=diagnose_acquisition_failure(
            operation, result.get("acquisition_failure")
        ) or local_cause or source_condition(operation, "source_not_found" if result["status"] == "not_found" else "unknown"),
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
    result = _validated_operation(payload, operation)
    if result["status"] not in {"completed", "gap"}:
        raise _source_operation_refusal(result, operation)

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
    _record_download_events(stats, handle)
    return handle
