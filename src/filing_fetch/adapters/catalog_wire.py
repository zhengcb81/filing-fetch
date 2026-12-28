"""Serialize filing requests to the published CWP command and query protocol."""

from __future__ import annotations

import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import require_text
from filing_fetch.domain.requests import legacy_download_bounds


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
    ``close-gap`` both. Any ``reuse_only`` request (including ``latest_as_of``)
    and legacy v1 requests may omit ``acquisition_limits`` and contribute
    nothing; when provided, limits are forwarded without enabling
    ``--allow-download``.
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


def legacy_download_options(
    request: dict[str, Any], remaining_seconds: float,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Translate old acquisition targets and real limits only when downloading."""
    bounds = legacy_download_bounds(request)
    if not bounds:
        return request, None
    effective = dict(request)
    provider = request.get("provider")
    if "provider" in bounds:
        old_provider = require_text(bounds["provider"], "acquisition provider")
        if provider is not None and require_text(provider, "provider").lower() != old_provider.lower():
            raise FilingFetchError("requested acquisition providers disagree", code="request_error")
        provider = provider or old_provider
    for key in ("max_items", "max_bytes"):
        if key in bounds and (type(bounds[key]) is not int or bounds[key] <= 0):
            raise FilingFetchError(f"acquisition {key} must be a positive integer", code="request_error")
    if "max_bytes" in bounds:
        current = request.get("acquisition_limits")
        if current is None:
            effective["acquisition_limits"] = {
                "max_bytes": bounds["max_bytes"], "timeout_seconds": max(0, remaining_seconds),
                "max_cost_usd": "0",
            }
        elif provider is None or "allowed_accessions" not in bounds:
            # Without a CWP binding the argv limit is the only representation
            # of the old byte ceiling. A binding narrows the budget in CWP.
            effective["acquisition_limits"] = dict(current, max_bytes=min(current["max_bytes"], bounds["max_bytes"]))
    if "allowed_accessions" not in bounds:
        # A standalone provider selector must reach the CWP acquisition request.
        if provider is not None:
            effective["provider"] = provider
        return effective, None
    accessions = bounds["allowed_accessions"]
    if not isinstance(accessions, list) or not accessions or not all(isinstance(x, str) and x.strip() for x in accessions):
        raise FilingFetchError("acquisition allowed_accessions must name one or more targets", code="request_error")
    document = request.get("provider_document_id")
    if document is not None:
        if document not in accessions:
            raise FilingFetchError("requested document falls outside acquisition targets", code="request_error")
        accessions = [document]
    if provider is None:
        if len(set(accessions)) == 1:
            effective["provider_document_id"] = accessions[0]
            return effective, None
        raise FilingFetchError("multiple legacy accession targets require their provider", code="request_error")
    # The binding applies to acquisition candidates. Keep the local filing query's own provider.
    return effective, {**bounds, "provider": provider, "allowed_accessions": accessions}


def source_arguments(request: dict[str, Any], *, include_limits: bool = True) -> list[str]:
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
    return arguments + _limit_arguments(request) if include_limits else arguments


def identity_arguments(request: dict[str, Any]) -> list[str]:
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


def query_request(normalized_request: dict[str, Any]) -> dict[str, Any]:
    query = {key: value for key, value in normalized_request.items() if key in _QUERY_REQUEST_FIELDS}
    query["schema_version"] = "1.1" if query.get("issuer_link_id") else "1.0"
    query["allow_download"] = False
    return query
