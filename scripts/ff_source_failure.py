"""Closed failure DTO recognition at the CWP bounded process boundary.

This validates the published request fingerprint, not company identity or raw
bytes. An exception without a request ID remains bound to its one child call;
only the small producer error shape (no matches or candidates) is admissible.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ff_errors import FilingFetchError
from ff_operation_usage import contradicts_no_provider_start
from ff_provider_cause import (
    condition_cause,
    diagnose_producer_failure,
    diagnose_stderr_observation,
    source_condition,
)
from ff_pathless_payload import contains_physical_field

_REQUEST_FIELDS = (
    "entity",
    "market",
    "security_id",
    "document_kind",
    "form_type",
    "fiscal_year",
    "fiscal_period",
    "language",
    "provider",
    "provider_document_id",
    "as_of_date",
    "mode",
)
SOURCE_OPERATION_FAILURE_SCHEMA = "source-operation-failure/1"
_QUERY_FAILURE_FIELDS = {"schema_version", "status", "reason", "matches", "candidates"}
_SOURCE_REQUEST_ID_PREFIX = "urn:company-wiki:source-request:sha256:"


def source_request_id(request: dict[str, Any]) -> str:
    """The source-request/1 public canonical JSON fingerprint, without IO."""
    identity: dict[str, Any] = {key: request.get(key) for key in _REQUEST_FIELDS}
    issuer_link_id = request.get("issuer_link_id")
    identity["schema_version"] = "1.1" if issuer_link_id is not None else "1.0"
    if issuer_link_id is not None:
        identity["identity_scope"] = request.get("identity_scope")
        identity["issuer_link_id"] = issuer_link_id
    for key in _REQUEST_FIELDS:
        if isinstance(identity[key], str):
            identity[key] = identity[key].strip() or None
    for key in ("document_kind", "provider", "mode"):
        if identity[key] is not None:
            identity[key] = identity[key].lower()
    if identity["market"] is not None:
        identity["market"] = identity["market"].upper()
    data = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return _SOURCE_REQUEST_ID_PREFIX + hashlib.sha256(data).hexdigest()


def uses_source_request_fingerprint(value: Any) -> bool:
    """Recognize the public fingerprint namespace, including a malformed digest."""
    return isinstance(value, str) and value.startswith(_SOURCE_REQUEST_ID_PREFIX)


def matches_source_operation(
    payload: dict[str, Any], *, action: str, expected_request_id: str,
) -> bool:
    """Acquisition data belongs only to the attempt whose public request produced it."""
    return payload.get("operation") == action and payload.get("request_id") == expected_request_id


def invalid_result(action: str, returncode: int | None = None) -> FilingFetchError:
    return FilingFetchError(
        "company-wiki business failure contract is invalid",
        code="upstream_error",
        stage=action,
        producer_exit_code=returncode,
        upstream_cause=source_condition(action, "invalid_producer_schema"),
    )


def decode_failure(stdout: bytes, *, action: str, returncode: int) -> dict[str, Any]:
    try:
        result = json.loads(stdout.decode("utf-8", errors="strict"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise invalid_result(action, returncode) from exc
    if not isinstance(result, dict) or returncode not in (1, 2):
        raise invalid_result(action, returncode)
    return result


def operation_failure_error(
    payload: dict[str, Any], request: dict[str, Any], *, action: str, returncode: int,
) -> FilingFetchError:
    """Bind the returned failure to the original request before using accounting."""
    if not matches_source_operation(
        payload, action=action, expected_request_id=source_request_id(request),
    ):
        return FilingFetchError(
            "company-wiki failure receipt does not name the original request", code="fatal", stage=action,
            producer_exit_code=returncode, upstream_cause=source_condition(action, "invalid_producer_schema"),
        )
    machine = {name: payload.get(name) for name in (
        "error_type", "acquisition_failure", "acquisition_observation",
    )}
    return _operation_failure(
        action, returncode, *diagnose_producer_failure(action, machine),
    )


def stderr_failure_error(
    stderr: bytes, *, action: str, returncode: int | None,
) -> FilingFetchError:
    """Decode the legacy fallback with the same retry rule as a bound result."""
    return _operation_failure(
        action, returncode,
        *diagnose_stderr_observation(action, stderr.decode("utf-8", errors="replace").strip()),
    )


def _operation_failure(
    action: str,
    returncode: int | None,
    code: str,
    cause: dict[str, Any],
    receipt: dict[str, Any] | None,
    observation: dict[str, Any] | None,
) -> FilingFetchError:
    # Local catalog actions can retry locks. Acquiring actions can incur
    # spend before a lock failure is reported, regardless of wire format.
    prevent_replay = (
        action in {"ensure", "close-gap"} and cause["retry_scope"] != "none"
        and not _proved_no_provider_start(receipt, observation)
    )
    if prevent_replay:
        cause["retry_scope"] = "none"
    error = FilingFetchError(
        f"company-wiki {action} exited {returncode}", code=code, stage=action,
        attempts=1, producer_exit_code=returncode, upstream_cause=cause,
        acquisition_failure=receipt, acquisition_observation=observation,
    )
    if prevent_replay:
        error.retryable = False
    return error


def _proved_no_provider_start(receipt: dict[str, Any] | None, observation: dict[str, Any] | None) -> bool:
    if contradicts_no_provider_start(observation, receipt):
        return False
    known = tuple(value for value in (receipt, observation) if value is not None)
    return any(value["provider_started"] is False and value["usage_complete"] is True for value in known)


def _incomplete_source_input(action: str, stage: str, returncode: int) -> FilingFetchError:
    code, cause = condition_cause(action, "producer_transport_failure")
    return FilingFetchError(
        "company-wiki child closed request input early", code=code, stage=stage,
        producer_exit_code=returncode, upstream_cause=cause,
    )


def decode_local_source_reply(
    stdout: bytes, *, action: str, returncode: int, input_incomplete: bool = False,
) -> Any:
    """Decode local producer replies and retain only explicit early refusals.

    The query and preparation owners still validate their own message shape.
    An incomplete write cannot supply a match or an authoritative lookup miss.
    """
    stage = "source_query" if action == "query" else action
    if input_incomplete and returncode not in (1, 2):
        raise _incomplete_source_input(action, stage, returncode)
    try:
        payload = json.loads(stdout.decode("utf-8", errors="strict"))
    except (ValueError, RecursionError) as exc:
        if input_incomplete:
            raise _incomplete_source_input(action, stage, returncode) from exc
        if action == "query":
            message = "company-wiki source query stdout is not JSON"
        else:
            message = "invalid local preparation receipt"
        raise FilingFetchError(
            message, code="upstream_error", stage=stage,
            producer_exit_code=returncode if action == "query" else None,
            upstream_cause=source_condition(action, "invalid_producer_schema"),
        ) from exc
    if input_incomplete and (
        not isinstance(payload, dict) or payload.get("status") not in ("blocked", "unavailable")
    ):
        raise _incomplete_source_input(action, stage, returncode)
    return payload


def validate_query_failure(
    payload: dict[str, Any], request: dict[str, Any], *, returncode: int
) -> None:
    keys = set(payload)
    if (
        returncode not in (1, 2)
        or not _QUERY_FAILURE_FIELDS <= keys
        or not keys
        <= _QUERY_FAILURE_FIELDS
        | {"request_id", "source_read_policy_sha256", "excluded_candidates"}
        or payload.get("schema_version") != "2.0"
        or not isinstance(payload.get("status"), str)
        or payload["status"] not in {"blocked", "unavailable", "not_found", "ambiguous"}
        or payload.get("matches") != []
        or payload.get("candidates") != []
        or contains_physical_field(payload)
        or not isinstance(payload.get("reason"), str)
        or ("request_id" in payload and payload["request_id"] != source_request_id(request))
    ):
        raise invalid_result("query", returncode)
    # Unknown reasons remain a bounded named 'unknown'; never copy arbitrary
    # producer text. Nonzero exception shapes cannot carry excluded bodies.
    if payload.get("excluded_candidates") not in (None, []):
        raise invalid_result("query", returncode)
