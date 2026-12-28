"""Exact-period transcript orchestration with a replaceable transport."""

from __future__ import annotations

from datetime import date
import logging
import re
from typing import Any, NamedTuple, Protocol, cast

from filing_fetch.transport.ff_source_ref import validate_source_ref
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import require_text, validate_iso_date
from filing_fetch.domain.filing_request import validate_acquisition_limits, validate_companion_provider
from filing_fetch.domain.transcript_view import TranscriptViewRequest

_LOGGER = logging.getLogger("filing_fetch.transcript_companion")

TRANSCRIPT_QUERY_SCHEMA_VERSION = "ff-transcript-query/1"
_MARKET_CODE = re.compile(r"[A-Z]{2}")

# Closed, non-leaky local-first hints for transcript provider unavailability
# (FG-05). Never copy provider text, credentials, or filesystem paths.
_TRANSCRIPT_UNAVAILABLE_HINTS: dict[str, str] = {
    "provider_entitlement_required": (
        "Local company-wiki catalog was checked first ($0) with no matching transcript; "
        "the external transcript provider lacks entitlement for this request. "
        "This is non-fatal: downstream consumers may record latest_earnings_call as not_available."
    ),
    "provider_entitlement_denied": (
        "Local company-wiki catalog was checked first ($0) with no matching transcript; "
        "the external transcript provider denied entitlement for this request. "
        "This is non-fatal: downstream consumers may record latest_earnings_call as not_available."
    ),
    "entitlement_required": (
        "Local company-wiki catalog was checked first ($0) with no matching transcript; "
        "the external transcript provider lacks entitlement for this request. "
        "This is non-fatal: downstream consumers may record latest_earnings_call as not_available."
    ),
    "provider_credentials_missing": (
        "Local company-wiki catalog was checked first ($0) with no matching transcript; "
        "external transcript provider credentials are not configured. "
        "This is non-fatal: downstream consumers may record latest_earnings_call as not_available."
    ),
    "transcript_tool_not_configured": (
        "Local company-wiki catalog was checked first ($0) with no matching transcript; "
        "external transcript tool is not configured. "
        "This is non-fatal: downstream consumers may record latest_earnings_call as not_available."
    ),
}
_DEFAULT_PROVIDER_UNAVAILABLE_HINT = (
    "Local company-wiki catalog was checked first ($0) with no matching transcript; "
    "the external transcript provider is unavailable for this request. "
    "This is non-fatal: downstream consumers may record latest_earnings_call as not_available."
)


def provider_unavailable_hint(reason: str) -> str:
    """Return a closed, non-leaky local-first hint for transcript provider unavailability."""
    return _TRANSCRIPT_UNAVAILABLE_HINTS.get(reason, _DEFAULT_PROVIDER_UNAVAILABLE_HINT)


class TranscriptTransport(Protocol):
    def lookup_exact(self, **kwargs: Any) -> dict[str, Any] | None: ...

    def acquire_exact(self, **kwargs: Any) -> dict[str, Any]: ...


class _Ready(NamedTuple):
    option: dict[str, Any]
    identity: dict[str, Any]
    year: int
    quarter: int


def _result(
    status: str, *, reason: str | None = None, retryable: bool = False,
    **fields: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {"status": status, "retryable": retryable}
    if reason is not None:
        result["reason"] = reason
    result.update(fields)
    return result


def _valid_period(option: dict[str, Any]) -> tuple[int, int] | None:
    year = option.get("fiscal_year")
    quarter = option.get("fiscal_quarter")
    if type(year) is not int or not 1900 <= year <= 2100:
        return None
    if type(quarter) is not int or quarter not in {1, 2, 3, 4}:
        return None
    return year, quarter


def _option_error(option: dict[str, Any]) -> dict[str, Any] | None:
    intent = option.get("intent")
    if intent not in {"reuse_only", "fetch_if_missing"}:
        return _result("request_error", reason="invalid_transcript_intent")
    try:
        validate_companion_provider(option.get("provider"))
    except FilingFetchError:
        return _result("request_error", reason="invalid_transcript_provider")
    try:
        TranscriptViewRequest.from_option(option)
    except FilingFetchError:
        return _result("request_error", reason="invalid_transcript_view")
    try:
        validate_acquisition_limits(intent, option.get("acquisition_limits"))
    except FilingFetchError:
        return _result("request_error", reason="invalid_acquisition_limits")
    return None


def _identity_error(identity: object) -> dict[str, Any] | None:
    if not isinstance(identity, dict) or identity.get("verified") is not True:
        return _result("not_applicable", reason="verified_security_unavailable")
    if identity.get("active") is not True:
        return _result("not_applicable", reason="active_security_unavailable")
    return None


def _prepare(
    request: dict[str, Any], filing_handle: dict[str, Any],
) -> _Ready | dict[str, Any]:
    option = request.get("companion_transcript")
    if option is None:
        return _result("not_requested")
    if not isinstance(option, dict):
        return _result("period_unresolved", reason="exact_fy_q_required")
    period = _valid_period(option)
    if period is None:
        return _result("period_unresolved", reason="exact_fy_q_required")
    error = _option_error(option)
    if error is not None:
        return error
    identity = filing_handle.get("company_identity")
    error = _identity_error(identity)
    if error is not None:
        return error
    return _Ready(option, cast(dict[str, Any], identity), *period)


def _optional_fields(source: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: source[name] for name in names if name in source}


def _lookup_resolved(
    existing: dict[str, Any], year: int, quarter: int,
) -> dict[str, Any]:
    status = existing["status"]
    try:
        ref = validate_source_ref(existing.get("source_ref"))
    except FilingFetchError:
        return _result("upstream_error", reason="transcript_lookup_contract")
    fields = _optional_fields(existing, (
        "provider", "publication_date", "as_of_cutoff_verified", "provider_calls",
        "qualification", "excluded_candidates", "selected_view", "call_date",
    ))
    if status == "unknown_publication":
        fields["as_of_cutoff_verified"] = False
        return _result(
            "unknown_publication", reason="publication_date_unknown",
            source_ref=ref, fiscal_year=year, fiscal_quarter=quarter, **fields,
        )
    return _result(
        "reused", source_ref=ref, fiscal_year=year, fiscal_quarter=quarter, **fields,
    )


def _lookup_unavailable(existing: dict[str, Any]) -> dict[str, Any]:
    status = existing["status"] if existing["status"] in {"ambiguous", "contract_pending"} else "upstream_error"
    return _result(
        status, reason=existing.get("reason") or "transcript_lookup_unavailable",
        **_optional_fields(existing, (
            "provider_calls", "excluded_candidates", "excluded_publication_statuses",
        )),
    )


def _lookup_legacy(existing: object, year: int, quarter: int) -> dict[str, Any]:
    try:
        ref = validate_source_ref(existing)
    except FilingFetchError:
        return _result("upstream_error", reason="transcript_lookup_contract")
    return _result(
        "reused", source_ref=ref, fiscal_year=year, fiscal_quarter=quarter,
    )


def _lookup(
    transport: TranscriptTransport, arguments: dict[str, Any],
    year: int, quarter: int,
) -> dict[str, Any] | None:
    try:
        existing = transport.lookup_exact(**arguments)
    except Exception as exc:
        _LOGGER.debug(
            "companion transcript lookup failed: %s",
            type(exc).__name__,
            exc_info=True,
        )
        return _result("upstream_error", reason="transcript_lookup_failed", retryable=True)
    if existing is None:
        return None
    if isinstance(existing, dict) and existing.get("status") in {
        "found", "unknown_publication",
    }:
        return _lookup_resolved(existing, year, quarter)
    if isinstance(existing, dict) and existing.get("status") in {
        "ambiguous", "blocked", "unavailable", "upstream_error", "contract_pending",
    }:
        return _lookup_unavailable(existing)
    return _lookup_legacy(existing, year, quarter)


def _acquire(
    transport: TranscriptTransport, arguments: dict[str, Any], ready: _Ready,
) -> dict[str, Any]:
    try:
        fetched = transport.acquire_exact(
            **arguments, acquisition_limits=ready.option["acquisition_limits"],
        )
    except Exception as exc:
        _LOGGER.debug(
            "companion transcript acquisition failed: %s",
            type(exc).__name__,
            exc_info=True,
        )
        return _result("upstream_error", reason=f"transcript_acquisition_failed:{type(exc).__name__}", retryable=True)
    if not isinstance(fetched, dict):
        return _result("upstream_error", reason="transcript_acquisition_contract")
    status = fetched.get("status")
    if status == "downloaded":
        try:
            ref = validate_source_ref(fetched.get("source_ref"))
        except FilingFetchError:
            return _result("upstream_error", reason="transcript_import_source_ref")
        return _result(
            "downloaded", source_ref=ref,
            fiscal_year=ready.year, fiscal_quarter=ready.quarter,
            **_optional_fields(fetched, (
                "provider", "provider_document_id", "call_date",
                "publication_date", "as_of_cutoff_verified", "provider_calls", "selected_view",
                "provider_requests", "provider_response_bytes", "provider_usage_complete", "provider_started",
            )),
        )
    if status in {"provider_unavailable", "provider_timeout", "not_found", "upstream_error",
                  "provider_outcome_unknown", "selection_unresolved", "contract_pending"}:
        reason = str(fetched.get("reason") or status)
        extra = _optional_fields(
            fetched,
            (
                "provider_calls",
                "provider_requests",
                "provider_response_bytes",
                "provider_usage_complete",
                "provider_started",
            ),
        )
        if status == "provider_unavailable":
            extra["hint"] = provider_unavailable_hint(reason)
        return _result(
            status,
            reason=reason,
            retryable=fetched.get("retryable") is True,
            **extra,
        )
    return _result("upstream_error", reason="transcript_acquisition_contract")


def resolve_companion_transcript(
    *,
    request: dict[str, Any], filing_handle: dict[str, Any],
    transport: TranscriptTransport | None = None,
) -> dict[str, Any]:
    """Reuse an exact transcript, then acquire at most once if requested."""
    prepared = _prepare(request, filing_handle)
    if not isinstance(prepared, _Ready):
        return prepared
    if transport is None:
        return _result("contract_pending", reason="cwp_fmp_import_contract_pending")
    return _resolve_exact(
        prepared, request.get("as_of_date"), transport, filing_handle.get("source_ref"),
    )


def _resolve_exact(
    prepared: _Ready, as_of_date: str | None, transport: TranscriptTransport,
    filing_source_ref: dict | None, *, track_local_usage: bool = False,
) -> dict[str, Any]:
    arguments = {
        "identity": prepared.identity,
        "filing_source_ref": filing_source_ref,
        "fiscal_year": prepared.year,
        "fiscal_quarter": prepared.quarter,
        "as_of_date": as_of_date,
        # Omitted stays omitted: reuse is source-neutral locally, and the
        # acquisition provider is the transport's separate FMP decision.
        "provider": prepared.option.get("provider"),
    }
    selected_view = TranscriptViewRequest.from_option(prepared.option)
    if selected_view is not None:
        arguments["transcript_view"] = selected_view
    existing = _lookup(transport, arguments, prepared.year, prepared.quarter)
    record_local_zero = (
        track_local_usage
        or selected_view is not None
        or prepared.option["intent"] == "reuse_only"
    )
    if existing is not None:
        if record_local_zero:
            existing.update(provider_started=False, provider_usage_complete=True,
                            provider_requests=0, provider_response_bytes=0)
        return existing
    if prepared.option["intent"] == "reuse_only":
        result = _result("not_found", reason="exact_transcript_missing")
        if record_local_zero:
            result.update(provider_started=False, provider_usage_complete=True,
                          provider_requests=0, provider_response_bytes=0)
        return result
    return _acquire(transport, arguments, prepared)


def validate_transcript_query_request(request: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a lightweight standalone transcript query request.

    Defaults ``intent`` to ``reuse_only``. ``acquisition_limits`` is required
    only when ``intent == "fetch_if_missing"``; for ``reuse_only`` it is
    optional (validated when supplied).
    """
    if not isinstance(request, dict):
        raise FilingFetchError("transcript request must be a JSON object", code="request_error")
    version = request.get("schema_version")
    if version is not None and version != TRANSCRIPT_QUERY_SCHEMA_VERSION:
        raise FilingFetchError(
            f"unsupported transcript request schema_version: {version!r} "
            f"(expected {TRANSCRIPT_QUERY_SCHEMA_VERSION})",
            code="request_error",
        )
    company_query = require_text(request.get("company_query"), "company_query")
    market = request.get("market")
    if market is not None:
        if not isinstance(market, str) or _MARKET_CODE.fullmatch(market) is None:
            raise FilingFetchError(
                f"market must be an ISO 3166-1 alpha-2 market code: {market!r}",
                code="request_error",
            )
    exchange = request.get("exchange")
    if exchange is not None:
        exchange = require_text(exchange, "exchange")
    period = _valid_period(request)
    if period is None:
        raise FilingFetchError(
            "transcripts require an exact fiscal_year and fiscal_quarter (1-4)",
            code="request_error",
        )
    as_of = request.get("as_of_date")
    require_text(as_of, "as_of_date")
    as_of_date = validate_iso_date(as_of, "as_of_date", code="request_error")
    raw_intent = request.get("intent")
    intent = "reuse_only" if raw_intent is None else raw_intent
    normalized: dict[str, Any] = {
        "schema_version": TRANSCRIPT_QUERY_SCHEMA_VERSION,
        "company_query": company_query,
        "fiscal_year": period[0],
        "fiscal_quarter": period[1],
        "as_of_date": as_of_date,
        "intent": intent,
    }
    if market is not None:
        normalized["market"] = market
    if exchange is not None:
        normalized["exchange"] = exchange
    if request.get("provider") is not None:
        normalized["provider"] = request["provider"]
    if request.get("acquisition_limits") is not None:
        normalized["acquisition_limits"] = request["acquisition_limits"]
    if request.get("transcript_view") is not None:
        normalized["transcript_view"] = request["transcript_view"]
    option_error = _option_error(normalized)
    if option_error is not None:
        raise FilingFetchError(option_error["reason"], code="request_error")
    return normalized


def validate_standalone_transcript_request(request: dict) -> None:
    fields = {"schema_version", "identity", "fiscal_year", "fiscal_quarter", "as_of_date",
              "intent", "provider", "acquisition_limits", "transcript_view"}
    if request.get("schema_version") != "ff-transcript-request/1" or set(request) - fields:
        raise FilingFetchError("invalid exact transcript request", code="request_error")
    if _valid_period(request) is None:
        raise FilingFetchError("transcripts require an exact fiscal_year and fiscal_quarter",
                               code="request_error")
    identity = request.get("identity")
    if (
        not isinstance(identity, dict)
        or set(identity) - {"entity_id", "listing_id", "ticker", "market", "exchange"}
        or identity.get("market") not in ("CN", "HK", "US")
        or any(
            not isinstance(identity.get(key), str) or not identity[key] or identity[key].strip() != identity[key]
            for key in ("entity_id", "listing_id", "ticker")
        )
        or "exchange" in identity and (not isinstance(identity["exchange"], str) or not identity["exchange"])
    ):
        raise FilingFetchError("transcript request needs an explicit listing", code="request_error")
    as_of = request.get("as_of_date")
    try:
        if not isinstance(as_of, str) or date.fromisoformat(as_of).isoformat() != as_of:
            raise ValueError
    except ValueError as exc:
        raise FilingFetchError("transcript as_of_date must be YYYY-MM-DD", code="request_error") from exc
    option_error = _option_error(request)
    if option_error is not None:
        raise FilingFetchError(option_error["reason"], code="request_error")


def resolve_standalone_transcript(
    request: dict, identity: dict[str, Any], transport: TranscriptTransport,
) -> dict:
    """Apply the exact-period policy after the entrypoint verified a listing."""
    return _resolve_exact(
        _Ready(request, identity, request["fiscal_year"], request["fiscal_quarter"]),
        request["as_of_date"], transport, None, track_local_usage=True,
    )
