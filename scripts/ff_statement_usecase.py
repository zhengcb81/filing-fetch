"""Financial statements request and response policy through a semantic port."""

from __future__ import annotations

from collections.abc import Callable
from sys import float_info
from typing import Any, Protocol

from ff_errors import FilingFetchError
from filing_fetch.domain.settings import DEFAULT_SETTINGS


STATEMENTS_REQUEST_SCHEMA_VERSION = "financial-statements-request/1"
STATEMENTS_RESPONSE_SCHEMA_VERSION = "financial-statements-response/1"

STATEMENT_TYPES = ("income_statement", "balance_sheet", "cash_flow")
REPORT_TYPES = ("annual", "semi_annual", "q1", "q3")
INTENTS = ("reuse_only", "fetch_if_missing", "refresh")
KNOWLEDGE_MODES = ("current_snapshot", "point_in_time")
RESPONSE_STATUSES = ("complete", "partial", "not_found", "unavailable")
ERROR_STATUSES = ("request_error", "config_error", "fatal")
#: markets the public read entry accepts; mirrors the CWP contracts owner.
SUPPORTED_MARKETS = ("CN", "US", "HK")

DEFAULT_TIMEOUT_SECONDS = DEFAULT_SETTINGS.statements_timeout_seconds


class StatementsPort(Protocol):
    """Retrieve one response through the owner of statements and usage evidence."""

    def retrieve(
        self, request: dict[str, Any], *, timeout_seconds: float,
        before_dispatch: Callable[[], None] | None,
        on_child_exit: Callable[[int, bool], None] | None,
    ) -> object: ...


def validate_request(payload: Any) -> dict[str, Any]:
    """One validation owner on the FF side (CWP validates again server-side)."""
    if not isinstance(payload, dict):
        raise FilingFetchError("request must be a JSON object", code="request_error")
    if payload.get("schema_version") != STATEMENTS_REQUEST_SCHEMA_VERSION:
        raise FilingFetchError(
            f"schema_version must be {STATEMENTS_REQUEST_SCHEMA_VERSION}",
            code="request_error",
        )
    allowed_fields = {
        "schema_version", "company_query", "market", "statements", "report_types",
        "period_end_from", "period_end_to", "all_history", "knowledge_mode",
        "as_of_date", "intent", "acquisition_limits", "fields", "continuation",
    }
    unknown = set(payload) - allowed_fields
    if unknown:
        raise FilingFetchError(
            f"unknown request fields: {sorted(unknown)}", code="request_error"
        )
    fields = payload.get("fields")
    if fields is not None:
        if not isinstance(fields, list) or not fields:
            raise FilingFetchError("fields must be a non-empty list", code="request_error")
        if not all(isinstance(item, str) and item.strip() for item in fields):
            raise FilingFetchError(
                "fields items must be non-empty text", code="request_error"
            )
    continuation = payload.get("continuation")
    if continuation is not None and (
        not isinstance(continuation, str) or not continuation.strip()
    ):
        raise FilingFetchError(
            "continuation must be non-empty text", code="request_error"
        )
    if continuation is not None and payload.get("intent", "fetch_if_missing") == "reuse_only":
        raise FilingFetchError(
            "continuation is not supported with reuse_only", code="request_error"
        )
    query = payload.get("company_query")
    if not isinstance(query, str) or not query.strip() or query != query.strip():
        raise FilingFetchError(
            "company_query must be trimmed non-empty text", code="request_error"
        )
    market = payload.get("market", "CN")
    if market not in SUPPORTED_MARKETS:
        raise FilingFetchError(
            f"market must be one of {list(SUPPORTED_MARKETS)}: {market!r}",
            code="request_error",
        )
    for name, known in (("statements", STATEMENT_TYPES), ("report_types", REPORT_TYPES)):
        values = payload.get(name, list(known))
        if not isinstance(values, list) or not values:
            raise FilingFetchError(f"{name} must be a non-empty list", code="request_error")
        bad = [value for value in values if value not in known]
        if bad:
            raise FilingFetchError(f"unsupported {name}: {bad}", code="request_error")
    intent = payload.get("intent", "fetch_if_missing")
    if intent not in INTENTS:
        raise FilingFetchError(f"unsupported intent: {intent!r}", code="request_error")
    knowledge_mode = payload.get("knowledge_mode", "current_snapshot")
    if knowledge_mode not in KNOWLEDGE_MODES:
        raise FilingFetchError(
            f"unsupported knowledge_mode: {knowledge_mode!r}", code="request_error"
        )
    if payload.get("all_history") and payload.get("period_end_from"):
        raise FilingFetchError(
            "all_history and period_end_from are mutually exclusive",
            code="request_error",
        )
    limits = payload.get("acquisition_limits")
    if intent != "reuse_only":
        if not isinstance(limits, dict):
            raise FilingFetchError(
                "acquisition_limits are required for fetching intents",
                code="request_error",
            )
        size = limits.get("max_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise FilingFetchError("acquisition_limits.max_bytes must be positive", code="request_error")
        seconds = limits.get("timeout_seconds")
        if (
            isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not 0 < seconds <= float_info.max
        ):
            raise FilingFetchError(
                "acquisition_limits.timeout_seconds must be positive and finite", code="request_error",
            )
        cost = limits.get("max_cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (str, int)):
            raise FilingFetchError(
                "acquisition_limits.max_cost_usd must be a decimal string",
                code="request_error",
            )
    return payload


def read_statements(
    *, request: dict[str, Any], port: StatementsPort,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    before_dispatch: Callable[[], None] | None = None,
    on_child_exit: Callable[[int, bool], None] | None = None,
) -> dict[str, Any]:
    """Validate before entering the producer and check the response contract once."""
    validate_request(request)
    envelope = port.retrieve(request, timeout_seconds=timeout_seconds,
                             before_dispatch=before_dispatch, on_child_exit=on_child_exit)
    if not isinstance(envelope, dict):
        raise FilingFetchError(
            "company-wiki financial statements response must be an object",
            code="upstream_error",
        )
    if envelope.get("schema_version") != STATEMENTS_RESPONSE_SCHEMA_VERSION:
        raise FilingFetchError(
            f"response schema_version must be {STATEMENTS_RESPONSE_SCHEMA_VERSION}",
            code="upstream_error",
        )
    status = envelope.get("status")
    if status not in RESPONSE_STATUSES and status not in ERROR_STATUSES:
        raise FilingFetchError(
            f"unknown response status: {status!r}", code="upstream_error"
        )
    return envelope
