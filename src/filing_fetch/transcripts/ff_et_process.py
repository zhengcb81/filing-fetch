"""Invoke the public transcript tool and preserve its request-bound usage."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any

from filing_fetch.transcripts.et_v2_contract import ET_NOT_FOUND_DIAGNOSTICS
from filing_fetch.transport.ff_process_transport import (
    ChildStartFailed,
    ChildTimeout,
    OutputLimitExceeded,
    TransportError,
    configured_cap,
    run_bounded_json,
)


# The ET CLI supervises a worker whose own deadline is ``timeout_seconds``.
# FF must leave time for ET to terminate/reap that worker and remove its result
# directory before the outer subprocess timeout expires.
_ET_CLEANUP_GRACE_SECONDS = 3.0
# A source payload expands through JSON escaping and base64 inside the result.
# This allocation is a representation default, not a business rule (FF-G06).
_STDOUT_CAP_ALLOCATION = 18
_STDOUT_CAP_OVERHEAD = 2 * 1024 * 1024


def _stdout_cap(limits: dict[str, Any]) -> int:
    """The stdout allowance for one acquisition, in bytes.

    FF-G06: derived from the request's own byte ceiling, and raisable for an
    operator whose larger payload is honest rather than oversized.
    """
    return configured_cap(
        "FF_ET_STDOUT_CAP_BYTES",
        _STDOUT_CAP_ALLOCATION * limits["max_bytes"] + _STDOUT_CAP_OVERHEAD,
    )


# ET owns actual raw-response/body accounting. Forward the explicit FF
# allocation; no separate protocol-size or timeout permission is imposed here.
_KNOWN_ET_ERRORS = frozenset({
    "provider_credentials_missing", "provider_credentials_rejected",
    "provider_credentials_file_unavailable", "provider_credentials_file_empty",
    "provider_credentials_file_invalid", "provider_credentials_leaked",
    "provider_entitlement_required", "provider_entitlement_denied",
    "provider_disabled", "provider_cost_unknown", "provider_cost_budget_exceeded",
    "candidate_discovery_unavailable", "candidate_fetch_unavailable",
    "unsupported_market", "unsupported_exchange", "provider_unavailable",
    "provider_deadline", "byte_limit", "provider_response", "unexpected_provider_failure",
    "retrieval_worker_failure", "request_schema", "invalid_json", "request_too_large",
    "source_payload_flag", "source_payload_not_valid_for_discovery",
    "candidate_request_schema_or_identity", "candidate_effective_url_or_mime",
    "provider_identity_or_host",
}) | frozenset(f"provider_http_{code}" for code in range(100, 600))


class _CredentialExposed(ValueError):
    pass


def _decoded_string_exposed(value: Any, credential: str) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and credential in item:
            return True
        if isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


def _stream_credential_exposed(raw: bytes, credential: str | None) -> bool:
    if not credential:
        return False
    if credential.encode("utf-8") in raw:
        return True
    def checked_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        for name, value in pairs:
            if credential in name or _decoded_string_exposed(value, credential):
                raise _CredentialExposed
        return dict(pairs)
    try:
        decoded = json.loads(raw, object_pairs_hook=checked_pairs)
        return _decoded_string_exposed(decoded, credential)
    except _CredentialExposed:
        return True
    except (ValueError, UnicodeError, RecursionError):
        return False


def _usage_counters(usage: object) -> tuple[int, int] | None:
    """Validate the two measured counters independently from receipt identity."""
    if not isinstance(usage, dict):
        return None
    count, size = usage.get("requests_used"), usage.get("response_bytes_used")
    if type(count) is not int or count < 0 or type(size) is not int or size < 0:
        return None
    return count, size


def parse_provider_usage(raw: bytes, request_id: str, credential: str | None = None) -> dict[str, Any]:
    """Read one final supervisor receipt; absent/partial usage stays unknown."""
    unknown = {"provider_requests": None, "provider_response_bytes": None, "provider_usage_complete": False}
    if _stream_credential_exposed(raw, credential):
        return unknown
    try:
        receipt = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, ValueError, RecursionError):
        return unknown
    if not isinstance(receipt, dict) or set(receipt) != {"schema_version", "request_id", "usage_complete", "usage"} or receipt.get("schema_version") != "earnings-retrieval-usage/1":
        return unknown
    if receipt.get("request_id") != request_id or receipt.get("usage_complete") is not True:
        return unknown
    counters = _usage_counters(receipt.get("usage"))
    if counters is None:
        return unknown
    count, size = counters
    return {"provider_requests": count, "provider_response_bytes": size, "provider_usage_complete": True}


def _credential_exposed(stdout: bytes, stderr: bytes, credential: str | None) -> bool:
    """Check wire semantics and unchanged decoded original, not one byte encoding."""
    if not credential:
        return False
    if _stream_credential_exposed(stdout, credential) or _stream_credential_exposed(stderr, credential):
        return True
    try:
        result = json.loads(stdout)
        encoded = result.get("provider_payload_base64") if isinstance(result, dict) else None
        if not isinstance(encoded, str):
            return False
        payload = base64.b64decode(encoded, validate=True)
        return _stream_credential_exposed(payload, credential)
    except (ValueError, binascii.Error, UnicodeError, RecursionError):
        return False


class TranscriptProcess:
    """One bounded acquisition process and its independently measured receipt."""

    def __init__(
        self, *, tool_location: tuple[Path | None, str],
        remaining: Callable[[], float],
        environment: Callable[[], tuple[dict[str, str], str | None]],
        execute: Callable[..., tuple[bytes, bytes, int]] = run_bounded_json,
    ) -> None:
        self._tool_location = tool_location
        self._remaining = remaining
        self._environment = environment
        self._execute = execute
        self.usage: dict[str, Any] = {}

    @staticmethod
    def _provider_started(usage: dict[str, Any]) -> bool | None:
        count = usage.get("provider_requests")
        return count > 0 if type(count) is int else None

    @staticmethod
    def _local_unavailable(reason: str) -> dict[str, Any]:
        return {"status": "provider_unavailable", "reason": reason, "retryable": False,
                "provider_calls": 0, "provider_started": False,
                "provider_requests": 0, "provider_response_bytes": 0,
                "provider_usage_complete": True}


    def fetch(
        self,
        *,
        request: dict[str, Any],
        limits: dict[str, Any],
    ) -> dict[str, Any]:
        tool, reason = self._tool_location
        if tool is None:
            return self._local_unavailable(reason)
        if not tool.is_file():
            return self._local_unavailable("transcript_tool_unavailable")
        remaining = self._remaining()
        # The provider deadline is a cap; reserve bounded time for the ET
        # process to start, enforce its worker deadline and clean up. If the
        # enclosing FF request is already too close to its deadline, do not
        # start a child that FF would have to kill before ET can reap it.
        provider_budget = min(
            float(limits["timeout_seconds"]),
            remaining - _ET_CLEANUP_GRACE_SECONDS,
        )
        timeout_seconds = int(math.floor(provider_budget))
        if timeout_seconds < 1:
            return {
                "status": "provider_unavailable",
                "reason": "provider_deadline",
                "retryable": True,
                "provider_calls": 0,
            }
        et_request = {
            "schema_version": "earnings-transcript-request/1",
            "request_id": request["request_id"],
            "ticker": request["security_id"],
            # FF's canonical identity uses uppercase exchange names while
            # ET's public CLI contract uses lowercase exchange slugs.
            "exchange": (
                request["exchange"].strip().lower()
                if isinstance(request.get("exchange"), str)
                else request.get("exchange")
            ),
            "fiscal_year": request["fiscal_year"],
            "fiscal_quarter": request["fiscal_quarter"],
            "as_of_date": request["as_of_date"],
            "provider": request["provider"],
            # ET-G01 removed the legacy download approval: the FF acquisition
            # intent has already selected this operation, and ET no longer
            # reads an authorized flag on its request wire.
            "timeout_seconds": timeout_seconds,
            "max_body_bytes": limits["max_bytes"],
            "max_response_bytes": limits["max_bytes"],
            "max_cost_usd": limits["max_cost_usd"],
        }
        if "selected_record_key" in request:
            et_request["fmp_record_selection"] = {"key": request["selected_record_key"]}
        try:
            et_env, credential = self._environment()
        except (ValueError, OSError) as exc:
            safe = str(exc) if isinstance(exc, ValueError) else "provider_credentials_config_invalid"
            return self._local_unavailable(safe)
        command = [
            sys.executable,
            str(tool),
            "--request-stdin",
            "--include-source-payload",
            "--report-usage",
        ]
        try:
            stdout, usage_stderr, code = self._execute(
                command,
                timeout_seconds=min(
                    float(timeout_seconds) + _ET_CLEANUP_GRACE_SECONDS,
                    self._remaining(),
                ),
                input_bytes=json.dumps(
                    et_request, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8"),
                # Exact source payload plus extracted text/title can expand
                # through JSON escaping (6x) and base64. Derive the allocation
                # from the actual operation quota, not the generic32MiB default.
                stdout_cap_bytes=_stdout_cap(limits),
                allow_nonzero_exit=True,
                cwd=str(tool.parent),
                env=et_env,
            )
        except (ChildTimeout, subprocess.TimeoutExpired):
            # FF-G06: the child ran and was stopped at its deadline. That is an
            # unnamed outcome, not an oversized result: the caller may retry it.
            return {
                "status": "provider_timeout",
                "reason": "provider_timeout",
                "retryable": True,
                "provider_calls": 1,
                **parse_provider_usage(b"", request["request_id"]),
            }
        except ChildStartFailed:
            # Nothing of the child ever ran, so no provider work is claimed.
            return {
                "status": "provider_unavailable",
                "reason": "transcript_tool_unavailable",
                "retryable": True,
                "provider_calls": 0,
                **parse_provider_usage(b"", request["request_id"]),
            }
        except OutputLimitExceeded:
            return {
                "status": "provider_unavailable",
                "reason": "provider_result_oversized",
                "retryable": False,
                "provider_calls": 1,
                **parse_provider_usage(b"", request["request_id"]),
            }
        except TransportError:
            # The child ran and the transport could not deliver its reply. That
            # is a named tool failure, never an oversized result.
            return {
                "status": "provider_unavailable",
                "reason": "provider_tool_failed",
                "retryable": False,
                "provider_calls": 1,
                **parse_provider_usage(b"", request["request_id"]),
            }
        except ValueError:
            return {
                "status": "provider_unavailable",
                "reason": "provider_result_invalid",
                "retryable": False,
                "provider_calls": 1,
                **parse_provider_usage(b"", request["request_id"]),
            }
        # Transport usage is independent of whether stdout is a valid document.
        # Parse the bounded, request-bound receipt once and preserve that snapshot
        # in all later failure projections, including malformed JSON/type errors.
        provider_usage = parse_provider_usage(usage_stderr, request["request_id"], credential)
        self.usage = provider_usage

        def unavailable(
            reason: str, *, calls: int = 1, retryable: bool = False,
        ) -> dict[str, Any]:
            return {
                "status": "provider_unavailable",
                "reason": reason,
                "retryable": retryable,
                "provider_calls": calls,
                "provider_started": self._provider_started(provider_usage),
                **provider_usage,
            }

        if _credential_exposed(stdout, usage_stderr, credential):
            return unavailable("provider_credentials_leaked")
        try:
            result = json.loads(stdout.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError):
            return unavailable("provider_result_invalid")
        if not isinstance(result, dict):
            return unavailable("provider_result_invalid")
        status = result.get("status")
        identifiers = ((result.get("request_id"), et_request["request_id"]),
                       (result.get("provider"), et_request["provider"]))
        bound = all(actual == expected for actual, expected in identifiers)
        contradicted = any(actual is not None and actual != expected for actual, expected in identifiers)
        if contradicted or (status in ("not_found", "fetched") and not bound):
            # Usage comes from the separate, bound supervisor receipt. An error
            # from a different job cannot turn that measured work into a retry.
            if status == "fetched":
                reason = ("provider_request_id_mismatch" if result.get("request_id") != et_request["request_id"]
                          else "transcript_provider_mismatch")
                return {**unavailable(reason), "status": "upstream_error"}
            return unavailable("provider_tool_failed" if code != 0 else "provider_result_invalid")
        if result.get("status") == "not_found":
            # Bind this one process receipt to the current request. This is not
            # another company-identity lookup or a source-byte validation.
            invalid = (
                result.get("schema_version") not in (
                    "earnings-transcript-result/1", "earnings-transcript-result/2",
                )
                or result.get("fiscal_period")
                != f"{et_request['fiscal_year']}-Q{et_request['fiscal_quarter']}"
                or type(result.get("candidate_count")) is not int
                or result["candidate_count"] != 0
            )
            if code != 0 or invalid:
                return unavailable(
                    "provider_tool_failed" if code != 0 else "provider_result_invalid",
                )
            # A completed lookup with no eligible transcript is not a provider
            # outage. Only a producer-declared finite date diagnostic can name
            # a cutoff; neither zero candidates nor child free text proves one.
            diagnostic = result.get("error_code")
            reason = (diagnostic if isinstance(diagnostic, str)
                      and diagnostic in ET_NOT_FOUND_DIAGNOSTICS else "exact_transcript_missing")
            return {
                "status": "not_found",
                "reason": reason,
                "retryable": False,
                "provider_calls": 1,
                "provider_started": self._provider_started(provider_usage),
                **provider_usage,
            }
        if result.get("status") == "ambiguous" and "selected_record_key" in request:
            # A paid ambiguity must never enter FF job accounting as a local ambiguous lookup.
            return {**unavailable("provider_selection_not_confirmed"), "status": "selection_unresolved"}
        if result.get("status") != "fetched":
            error_code = result.get("error_code")
            safe_code = (
                error_code
                if isinstance(error_code, str) and error_code in _KNOWN_ET_ERRORS
                else "provider_unavailable"
            )
            preflight = safe_code in {"provider_credentials_missing", "provider_disabled", "provider_cost_unknown", "provider_cost_budget_exceeded", "candidate_discovery_unavailable", "candidate_fetch_unavailable", "unsupported_market", "unsupported_exchange", "provider_credentials_file_unavailable", "provider_credentials_file_empty", "provider_credentials_file_invalid"}
            calls = 0 if preflight and provider_usage["provider_requests"] == 0 else 1
            return unavailable(
                safe_code, calls=calls,
                retryable=bound and provider_usage["provider_usage_complete"] and result.get("status")
                in ("rate_limited", "provider_error"),
            )
        if code != 0:
            return unavailable("provider_tool_failed")
        return result
