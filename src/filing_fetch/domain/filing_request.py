"""Validate the caller's filing request before resolving or acquiring a source."""

from __future__ import annotations

from decimal import Decimal

from filing_fetch.domain.transcript_view import TranscriptViewRequest

import math
import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_request_diagnostic_contract import build_request_diagnostic
from filing_fetch.domain.filing_protocol import (
    FILING_REQUEST_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    LEGACY_REQUEST_SCHEMA_VERSIONS,
    REQUEST_MODES,
    require_text,
    validate_iso_date,
)


# FF-G03/G04: request fields are open. The legacy ``authorization`` receipt and
# any other retired key are simply not interpreted any more, and a caller
# extension field rides along until the CWP wire, which has its own filter.
# Only the schema versions this consumer implements are a closed set.
_SUPPORTED_VERSIONS = (
    {FILING_REQUEST_SCHEMA_VERSION, FILING_V2_REQUEST_SCHEMA_VERSION}
    | set(LEGACY_REQUEST_SCHEMA_VERSIONS)
)
# ISO 3166-1 alpha-2 listing markets. The owner is CWP's catalog, not this
# consumer: a market this deployment has no acquisition adapter for must fail
# where the adapter is chosen, not as an unreadable request.
_MARKET = re.compile(r"[A-Z]{2}")
# FF-G04: a fee ceiling is a decimal amount, not a fixed two-decimal shape.
_MAX_COST = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")


def _require_market(value: Any, field: str) -> None:
    if not isinstance(value, str) or _MARKET.fullmatch(value) is None:
        raise FilingFetchError(
            f"{field} must be an ISO 3166-1 alpha-2 market code: {value!r}",
            code="request_error",
        )


def _decimal_cost(value: Any) -> Decimal | None:
    """Parse a non-negative finite decimal fee ceiling, or None if invalid."""
    if not isinstance(value, str) or _MAX_COST.fullmatch(value) is None:
        return None
    try:
        amount = Decimal(value)
    except (ArithmeticError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _validate_v2_request(request: dict[str, Any]) -> None:
    if request.get("filing_intent") not in {"reuse_only", "fetch_if_missing"}:
        raise FilingFetchError(
            "filing_intent must be reuse_only or fetch_if_missing",
            code="request_error",
        )
    validate_acquisition_limits(
        request.get("filing_intent"),
        request.get("acquisition_limits"),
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
    if version not in _SUPPORTED_VERSIONS:
        raise FilingFetchError(
            f"unsupported request schema_version: {version} "
            f"(expected {FILING_REQUEST_SCHEMA_VERSION})",
            code="request_error",
        )
    require_text(request.get("company_query"), "company_query")
    market = request.get("market")
    if market is not None:
        _require_market(market, "market")
    source_market = request.get("source_market")
    if source_market is not None:
        _require_market(source_market, "source_market")
    require_text(request.get("document_kind"), "document_kind")
    for name in ("form_type", "fiscal_period"):
        value = request.get(name)
        if value is not None:
            require_text(value, name)
    # FG-21: normalize shorthand integer quarter / fiscal_quarter (1..4) into
    # canonical fiscal_period ("Q1".."Q4") instead of silently dropping it.
    for q_key in ("quarter", "fiscal_quarter"):
        if q_key in request and request[q_key] is not None:
            q_val = request[q_key]
            if isinstance(q_val, bool) or not isinstance(q_val, int) or q_val not in {1, 2, 3, 4}:
                raise FilingFetchError(
                    f"{q_key} must be an integer in 1..4: {q_val!r}",
                    code="request_error",
                )
            derived_period = f"Q{q_val}"
            existing_period = request.get("fiscal_period")
            if existing_period is not None and existing_period != derived_period:
                raise FilingFetchError(
                    f"{q_key}={q_val} conflicts with fiscal_period={existing_period!r}",
                    code="request_error",
                )
            request["fiscal_period"] = derived_period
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
    intent: Any, value: Any, *, request_diagnostics: bool = True,
) -> None:
    """Bind provider work to explicit byte, time and fee ceilings.

    FF-G04 / FG-03: any ``reuse_only`` request (``exact`` or ``latest_as_of``)
    may omit ``acquisition_limits`` because local reuse never downloads bytes;
    when provided, the declared ceiling is validated so one caller shape can
    serve both intents.
    Companion limits have no filing field_path in this sibling contract.
    """
    def invalid(message: str, reason: str, field_path: str) -> FilingFetchError:
        diagnostic = build_request_diagnostic(reason, field_path) if request_diagnostics else None
        return FilingFetchError(message, code="request_error", request_diagnostic=diagnostic)

    if intent == "reuse_only" and value is None:
        return
    if not isinstance(value, dict) or not {
        "max_bytes", "timeout_seconds", "max_cost_usd"
    } <= set(value):
        if intent == "reuse_only":
            message = "reuse_only acquisition_limits must carry max_bytes, timeout_seconds and max_cost_usd"
        else:
            message = "fetch_if_missing requires max_bytes, timeout_seconds and max_cost_usd"
        raise invalid(message, "acquisition_limits_invalid", "acquisition_limits")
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
    if _decimal_cost(cost) is None:
        raise invalid("invalid acquisition_limits.max_cost_usd",
                      "acquisition_limits_invalid", "acquisition_limits.max_cost_usd")


def validate_companion_request(value: Any) -> None:
    """Validate an optional transcript intent without inventing a fiscal quarter."""
    if value is None:
        return
    if not isinstance(value, dict):
        raise FilingFetchError("companion_transcript must be an object", code="request_error")
    # FF-G04: an option extension field is tolerated; the fields this consumer
    # interprets are validated below.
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
    if intent == "reuse_only" or (year is not None and quarter is not None) or limits is not None:
        validate_acquisition_limits(intent, limits, request_diagnostics=False)
    validate_companion_provider(value.get("provider"))


def validate_companion_provider(provider: object) -> None:
    """Validate the provider identifier. Availability belongs to its owner."""
    if provider is not None and (
        not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", provider)
    ):
        raise FilingFetchError("invalid companion_transcript.provider", code="request_error")


# ---------------------------------------------------------------------------
# Resolution envelope validation (FC-704)
# ---------------------------------------------------------------------------
