"""Pure request interpretation: one download intent, argv and query projection.

Domain layer: zero I/O, no process transport, no deployment config. Every
request a caller hands to filing-fetch is interpreted here exactly once and
every producer-facing argument string is derived here, so the reuse/miss
decisions and the wire contract cannot drift between the CLI and the
library entries.
"""

from __future__ import annotations

import re
from typing import Any

from ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import FILING_V2_REQUEST_SCHEMA_VERSION, require_text

# The opt-in v2 result contains only source/business facts. A path in the
# upstream legacy match is a transient storage detail, never a consumer handle.
_QUERY_REQUEST_FIELDS = frozenset(
    {
        "entity",
        "market",
        "security_id",
        "identity_scope",
        "issuer_link_id",
        "document_kind",
        "form_type",
        "fiscal_year",
        "fiscal_period",
        "language",
        "provider",
        "provider_document_id",
        "as_of_date",
        "mode",
    }
)


def _limit_arguments(request: dict[str, Any]) -> list[str]:
    """Return ceilings for bounded provider work declared by the request.

    They ride every argv built from this request - ``ensure`` and
    ``close-gap`` both. Ordinary reuse_only and legacy v1 requests contribute
    nothing; latest_as_of + reuse_only carries limits for metadata discovery
    while still omitting ``--allow-download``.
    """
    limits = request.get("acquisition_limits")
    if limits is None:
        return []
    seconds = limits["timeout_seconds"]
    rendered = str(int(seconds)) if float(seconds).is_integer() else str(seconds)
    return [
        "--max-download-bytes",
        str(limits["max_bytes"]),
        "--max-download-seconds",
        rendered,
        # The fee ceiling is already a decimal string; pass it through
        # unchanged so the producer sees exactly what the caller wrote.
        "--max-download-cost-usd",
        str(limits["max_cost_usd"]),
    ]


def _command_arguments(request: dict[str, Any]) -> list[str]:
    required = ("entity", "document_kind", "as_of_date")
    for name in required:
        require_text(request.get(name), name)
    arguments = [
        "--entity",
        request["entity"],
        "--document-kind",
        request["document_kind"],
        "--as-of-date",
        request["as_of_date"],
    ]
    options = {
        "market": "--market",
        "security_id": "--security-id",
        "identity_scope": "--identity-scope",
        "issuer_link_id": "--issuer-link-id",
        "form_type": "--form-type",
        "fiscal_period": "--fiscal-period",
        "language": "--language",
        "provider": "--provider",
        "provider_document_id": "--provider-document-id",
    }
    for name, flag in options.items():
        value = request.get(name)
        if value is not None:
            arguments.extend((flag, require_text(value, name)))
    identity_scope = request.get("identity_scope")
    issuer_link_id = request.get("issuer_link_id")
    if identity_scope is not None or issuer_link_id is not None:
        if identity_scope not in {"listing", "issuer"} or not isinstance(issuer_link_id, str) or re.fullmatch(
            r"issuer-link-v1:[0-9a-f]{64}", issuer_link_id
        ) is None:
            raise FilingFetchError("verified issuer identity scope is incomplete")
        if identity_scope == "issuer" and request.get("security_id") is not None:
            raise FilingFetchError("issuer identity scope cannot include security_id")
        if identity_scope == "listing" and request.get("security_id") is None:
            raise FilingFetchError("listing identity scope requires security_id")
    fiscal_year = request.get("fiscal_year")
    if fiscal_year is not None:
        if isinstance(fiscal_year, bool) or not isinstance(fiscal_year, int):
            raise FilingFetchError("fiscal_year must be an integer")
        arguments.extend(("--fiscal-year", str(fiscal_year)))
    mode = request.get("mode")
    if mode is not None:
        arguments.extend(("--mode", str(mode)))
    return arguments + _limit_arguments(request)


def _identity_arguments(request: dict[str, Any]) -> list[str]:
    query = require_text(request.get("company_query"), "company_query")
    for name in ("document_kind", "as_of_date"):
        require_text(request.get(name), name)
    arguments = ["--query", query]
    for name, flag in (("market", "--market"), ("exchange", "--exchange")):
        value = request.get(name)
        if name == "market" and value is None:
            value = request.get("source_market")
        if value is not None:
            arguments.extend((flag, require_text(value, name)))
    return arguments


def _source_query_request(normalized_request: dict[str, Any]) -> dict[str, Any]:
    query = {key: value for key, value in normalized_request.items() if key in _QUERY_REQUEST_FIELDS}
    query["schema_version"] = "1.1" if query.get("issuer_link_id") else "1.0"
    query["allow_download"] = False
    return query


def _has_acquisition_identity(request: dict[str, Any]) -> bool:
    """Accept either one exact listing or a source-verified issuer scope."""
    if not request.get("market"):
        return False
    if request.get("security_id"):
        return True
    return (
        request.get("identity_scope") == "issuer"
        and isinstance(request.get("issuer_link_id"), str)
        and re.fullmatch(r"issuer-link-v1:[0-9a-f]{64}", request["issuer_link_id"]) is not None
    )


def _use_source_query(source_ref_v2: bool, allow_download: bool, request: dict) -> bool:
    """Keep the opt-in reuse decision out of the legacy orchestrator."""
    if not isinstance(source_ref_v2, bool):
        raise TypeError("source_ref_v2 must be boolean")
    mode = str(request.get("mode") or "").strip().lower()
    return source_ref_v2 and not allow_download and mode != "latest_as_of"


def _download_intent(request: dict[str, Any], explicit: bool | None) -> bool:
    """One download intent per request, derived in exactly one place.

    v2 declares it as ``filing_intent``; that is the authority, and both the
    CLI and the library go through here.  v1 keeps the caller's flag as a thin
    compatibility input.  An explicit value that contradicts a v2 request is a
    named request error rather than a second, silently different decision.
    """
    if request.get("schema_version") != FILING_V2_REQUEST_SCHEMA_VERSION:
        return bool(explicit)
    derived = request.get("filing_intent") == "fetch_if_missing"
    if explicit is not None and bool(explicit) != derived:
        raise FilingFetchError(
            "allow_download contradicts filing_intent; a v2 request carries "
            "exactly one download intent",
            code="request_error",
        )
    return derived
