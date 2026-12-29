"""Financial statements request and response policy through a semantic port."""

from __future__ import annotations

from collections.abc import Callable
from sys import float_info
from typing import Any, Protocol

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.settings import DEFAULT_SETTINGS


STATEMENTS_REQUEST_SCHEMA_VERSION = "financial-statements-request/1"
STATEMENTS_RESPONSE_SCHEMA_VERSION = "financial-statements-response/1"

STATEMENT_TYPES = ("income_statement", "balance_sheet", "cash_flow")
REPORT_TYPES = ("annual", "semi_annual", "q1", "q3")
REPORT_TYPE_ALIASES: dict[str, tuple[str, ...]] = {"quarterly": ("q1", "q3")}
INTENTS = ("reuse_only", "fetch_if_missing", "refresh")
DEFAULT_INTENT = "reuse_only"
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
    """Pre-dispatch transport gate on the FF side; CWP owns the domain rules.

    Only the checks the thin client must make before a child process starts
    stay here: the wire version and the enum-shaped fields whose refusal the
    FF job protocol records as not_started. Everything else — unknown fields,
    company_query text, continuation, knowledge_mode, intent, all_history
    conflicts and acquisition_limits — is validated by the CWP owner, whose
    request_error envelope passes through unchanged (exit code 2).
    """
    if not isinstance(payload, dict):
        raise FilingFetchError("request must be a JSON object", code="request_error")
    if payload.get("schema_version") != STATEMENTS_REQUEST_SCHEMA_VERSION:
        raise FilingFetchError(
            f"schema_version must be {STATEMENTS_REQUEST_SCHEMA_VERSION}",
            code="request_error",
        )
    market = payload.get("market", "CN")
    if market not in SUPPORTED_MARKETS:
        raise FilingFetchError(
            f"market must be one of {list(SUPPORTED_MARKETS)}: {market!r}",
            code="request_error",
        )
    allowed_report_types = (*REPORT_TYPES, *REPORT_TYPE_ALIASES)
    for name, default_values, allowed in (
        ("statements", STATEMENT_TYPES, STATEMENT_TYPES),
        ("report_types", REPORT_TYPES, allowed_report_types),
    ):
        values = payload.get(name, list(default_values))
        if not isinstance(values, list) or not values:
            raise FilingFetchError(f"{name} must be a non-empty list", code="request_error")
        bad = [value for value in values if value not in allowed]
        if bad:
            raise FilingFetchError(f"unsupported {name}: {bad}", code="request_error")
    # Transport encapsulation: this client serializes the request to JSON, so
    # a time limit that cannot survive that round trip is refused here, before
    # the owner ever sees a malformed envelope (NaN/Infinity are not JSON).
    limits = payload.get("acquisition_limits")
    if isinstance(limits, dict):
        seconds = limits.get("timeout_seconds")
        if (
            isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not 0 < seconds <= float_info.max
        ):
            raise FilingFetchError(
                "acquisition_limits.timeout_seconds must be positive and finite",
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
