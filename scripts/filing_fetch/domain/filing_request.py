"""Validate the caller's filing request before resolving or acquiring a source."""

from __future__ import annotations

from filing_fetch.domain.transcript_view import TranscriptViewRequest

import math
import re
from typing import Any

from ff_errors import FilingFetchError
from ff_request_diagnostic_contract import build_request_diagnostic
from filing_fetch.domain.filing_protocol import (
    FILING_REQUEST_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    LEGACY_REQUEST_SCHEMA_VERSIONS,
    REQUEST_MODES,
    require_text,
    validate_iso_date,
)


_REQUEST_SCHEMA_1_1_FIELDS = frozenset(
    {
        "schema_version",
        "company_query",
        "market",
        "exchange",
        "document_kind",
        "fiscal_year",
        "as_of_date",
        "form_type",
        "fiscal_period",
        "language",
        "provider",
        "provider_document_id",
        "acquisition_limits",
    }
)

# WU-4.1: 1.2 adds the explicit mode field; FC-802 adds the optional
# legacy authorization field (optional target scope, never a permission receipt).
_REQUEST_SCHEMA_1_2_FIELDS = _REQUEST_SCHEMA_1_1_FIELDS | {"mode", "authorization"}
_REQUEST_SCHEMA_2_0_FIELDS = (_REQUEST_SCHEMA_1_2_FIELDS - {"authorization"}) | {
    "filing_intent", "companion_transcript", "acquisition_limits", "source_market",
}

_AUTHORIZATION_REQUIRED_FIELDS = frozenset(
    {
        "provider",
        "allowed_accessions",
        "max_items",
        "max_bytes",
    }
)


def _request_fields(version: Any) -> frozenset[str]:
    if version == FILING_V2_REQUEST_SCHEMA_VERSION:
        return _REQUEST_SCHEMA_2_0_FIELDS
    if version == FILING_REQUEST_SCHEMA_VERSION:
        return _REQUEST_SCHEMA_1_2_FIELDS
    if version in LEGACY_REQUEST_SCHEMA_VERSIONS:
        return _REQUEST_SCHEMA_1_1_FIELDS
    raise FilingFetchError(
        f"unsupported request schema_version: {version} "
        f"(expected {FILING_REQUEST_SCHEMA_VERSION})",
        code="request_error",
    )


def _validate_v2_request(request: dict[str, Any]) -> None:
    if request.get("filing_intent") not in {"reuse_only", "fetch_if_missing"}:
        raise FilingFetchError(
            "filing_intent must be reuse_only or fetch_if_missing",
            code="request_error",
        )
    validate_acquisition_limits(
        request.get("filing_intent"),
        request.get("acquisition_limits"),
        required_for_reuse_only=request.get("mode") == "latest_as_of",
    )
    validate_companion_request(request.get("companion_transcript"))


def validate_request(request: dict[str, Any]) -> None:
    """Validate a filing-fetch request against the 1.2 schema.

    WU-4.1 semantics:
    - ``mode="exact"`` (or a legacy 1.1 request without mode): fiscal_year
      is REQUIRED — a null year must never silently mean "latest".
    - ``mode="latest_as_of"``: fiscal_year is FORBIDDEN; the latest period
      is derived from as_of_date + document_kind + provider calendar.
    """
    version = request.get("schema_version")
    allowed_fields = _request_fields(version)
    unknown = set(request) - allowed_fields
    if unknown:
        raise FilingFetchError(
            f"unknown request field(s): {', '.join(sorted(unknown))}",
            code="request_error",
        )
    require_text(request.get("company_query"), "company_query")
    market = request.get("market")
    if market is not None and market not in {"CN", "HK", "US"}:
        raise FilingFetchError(
            f"market must be one of CN, HK, US: {market!r}", code="request_error"
        )
    source_market = request.get("source_market")
    if source_market is not None and source_market not in {"CN", "HK", "US"}:
        raise FilingFetchError(
            f"source_market must be one of CN, HK, US: {source_market!r}",
            code="request_error",
        )
    require_text(request.get("document_kind"), "document_kind")
    for name in ("form_type", "fiscal_period"):
        value = request.get(name)
        if value is not None:
            require_text(value, name)
    require_text(request.get("as_of_date"), "as_of_date")
    validate_iso_date(request["as_of_date"], "as_of_date", code="request_error")
    mode = request.get("mode")
    if mode is not None and mode not in REQUEST_MODES:
        raise FilingFetchError(
            f"mode must be one of {', '.join(sorted(REQUEST_MODES))}: {mode!r}",
            code="request_error",
        )
    if version == FILING_V2_REQUEST_SCHEMA_VERSION:
        _validate_v2_request(request)
    elif "acquisition_limits" in request:
        validate_acquisition_limits("fetch_if_missing", request["acquisition_limits"])
    authorization = request.get("authorization")
    if authorization is not None:
        # Legacy scope preserves provider/accessions/caps. Expiry and
        # unsigned policy digests do not determine download permission.
        if not isinstance(authorization, dict):
            raise FilingFetchError("authorization must be an object", code="request_error")
        missing = _AUTHORIZATION_REQUIRED_FIELDS - set(authorization)
        if missing:
            raise FilingFetchError(
                f"authorization missing field(s): {', '.join(sorted(missing))}",
                code="request_error",
            )
        require_text(authorization.get("provider"), "authorization.provider")
        accessions = authorization.get("allowed_accessions")
        if (
            not isinstance(accessions, list)
            or not accessions
            or not all(isinstance(a, str) and a.strip() for a in accessions)
        ):
            raise FilingFetchError(
                "authorization.allowed_accessions must be a non-empty list of non-empty strings",
                code="request_error",
            )
        for name in ("max_items", "max_bytes"):
            value = authorization.get(name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise FilingFetchError(
                    f"authorization.{name} must be a positive integer",
                    code="request_error",
                )
    fiscal_year = request.get("fiscal_year")
    if mode == "exact" or (
        mode is None and version in {FILING_REQUEST_SCHEMA_VERSION, FILING_V2_REQUEST_SCHEMA_VERSION}
    ):
        # schema 1.2: explicit mode is expected; a missing mode defaults to
        # exact and MUST carry fiscal_year (a null year must not silently
        # mean "latest"). Legacy 1.1 requests keep the old exact-any-year
        # behavior.
        if fiscal_year is None:
            raise FilingFetchError(
                "schema 1.2 requests require mode or fiscal_year: pass "
                "mode=exact with fiscal_year, or mode=latest_as_of",
                code="request_error",
                request_diagnostic=build_request_diagnostic("exact_requires_fiscal_year", "fiscal_year"),
            )
    elif mode == "latest_as_of":
        if fiscal_year is not None:
            raise FilingFetchError(
                "mode=latest_as_of forbids fiscal_year; the latest period is "
                "derived from as_of_date + document_kind",
                code="request_error",
                request_diagnostic=build_request_diagnostic("latest_forbids_fiscal_year", "fiscal_year"),
            )
    if fiscal_year is not None:
        if isinstance(fiscal_year, bool) or not isinstance(fiscal_year, int):
            raise FilingFetchError("fiscal_year must be an integer", code="request_error")
        if fiscal_year < 1900:
            raise FilingFetchError(
                f"fiscal_year is out of range: {fiscal_year}", code="request_error"
            )



def validate_acquisition_limits(
    intent: Any, value: Any, *, required_for_reuse_only: bool = False,
    request_diagnostics: bool = True,
) -> None:
    """Bind provider work to explicit byte, time and fee ceilings.

    Ordinary reuse_only requests stay provider-free and forbid limits. A
    latest_as_of reuse_only request performs a bounded metadata lookup to prove
    whether the local filing is current, but still cannot download bytes.
    Companion limits have no filing field_path in this sibling contract.
    """
    def invalid(message: str, reason: str, field_path: str) -> FilingFetchError:
        diagnostic = build_request_diagnostic(reason, field_path) if request_diagnostics else None
        return FilingFetchError(message, code="request_error", request_diagnostic=diagnostic)

    if intent == "reuse_only" and not required_for_reuse_only:
        if value is not None:
            raise invalid("reuse_only forbids acquisition_limits",
                          "acquisition_limits_invalid", "acquisition_limits")
        return
    if not isinstance(value, dict) or set(value) != {
        "max_bytes", "timeout_seconds", "max_cost_usd"
    }:
        if intent == "reuse_only":
            message = "latest_as_of reuse_only requires max_bytes, timeout_seconds and max_cost_usd limits"
            reason = "latest_reuse_requires_acquisition_limits"
        else:
            message = "fetch_if_missing requires max_bytes, timeout_seconds and max_cost_usd"
            reason = "acquisition_limits_invalid"
        raise invalid(message, reason, "acquisition_limits")
    size = value["max_bytes"]
    if type(size) is not int or size <= 0:
        raise invalid("invalid acquisition_limits.max_bytes",
                      "acquisition_limits_invalid", "acquisition_limits.max_bytes")
    seconds = value["timeout_seconds"]
    if (
        isinstance(seconds, bool) or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds) or seconds <= 0
    ):
        raise invalid("invalid acquisition_limits.timeout_seconds",
                      "acquisition_limits_invalid", "acquisition_limits.timeout_seconds")
    cost = value["max_cost_usd"]
    if not isinstance(cost, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?", cost
    ):
        raise invalid("invalid acquisition_limits.max_cost_usd",
                      "acquisition_limits_invalid", "acquisition_limits.max_cost_usd")


def validate_companion_request(value: Any) -> None:
    """Validate an optional transcript intent without inventing a fiscal quarter."""
    if value is None:
        return
    if not isinstance(value, dict):
        raise FilingFetchError("companion_transcript must be an object", code="request_error")
    allowed = {"intent", "fiscal_year", "fiscal_quarter", "provider", "acquisition_limits",
               "transcript_view"}
    unknown = set(value) - allowed
    if unknown:
        raise FilingFetchError(
            f"unknown companion_transcript field(s): {', '.join(sorted(unknown))}",
            code="request_error",
        )
    if value.get("intent") not in {"reuse_only", "fetch_if_missing"}:
        raise FilingFetchError("invalid companion_transcript.intent", code="request_error")
    year = value.get("fiscal_year")
    if year is not None and (type(year) is not int or not 1900 <= year <= 2100):
        raise FilingFetchError("invalid companion_transcript.fiscal_year", code="request_error")
    quarter = value.get("fiscal_quarter")
    if quarter is not None and (type(quarter) is not int or quarter not in {1, 2, 3, 4}):
        raise FilingFetchError("invalid companion_transcript.fiscal_quarter", code="request_error")
    TranscriptViewRequest.from_option(value)
    intent = value["intent"]
    limits = value.get("acquisition_limits")
    if intent == "reuse_only":
        validate_acquisition_limits(intent, limits, request_diagnostics=False)
    elif year is not None and quarter is not None:
        validate_acquisition_limits(intent, limits, request_diagnostics=False)
    elif limits is not None:
        validate_acquisition_limits(intent, limits, request_diagnostics=False)
    provider = value.get("provider")
    if provider is not None and (
        not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", provider)
    ):
        raise FilingFetchError("invalid companion_transcript.provider", code="request_error")


# ---------------------------------------------------------------------------
# Resolution envelope validation (FC-704)
# ---------------------------------------------------------------------------
