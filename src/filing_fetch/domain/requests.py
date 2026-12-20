"""Interpret filing requests before selecting a source owner operation."""

from __future__ import annotations

import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import FILING_V2_REQUEST_SCHEMA_VERSION


def bind_source_scope(
    request: dict[str, Any], *, source_identity: dict[str, Any], source_market: str,
) -> dict[str, Any]:
    """Bind a filing request to the source owner's verified listing or issuer."""
    normalized_request = {
        key: value
        for key, value in request.items()
        if key not in {
            "company_query", "exchange", "filing_intent", "companion_transcript",
            "source_market",
        }
    }
    normalized_request.update({
        "entity": source_identity["canonical_name"],
        "market": source_market,
    })
    if source_identity.get("security_id") is not None:
        normalized_request["security_id"] = source_identity["security_id"]
    else:
        normalized_request.pop("security_id", None)
    # Recompute the cross-market scope only from company-wiki's verified identity
    # result; request-supplied values cannot widen a listing to an issuer.
    normalized_request.pop("identity_scope", None)
    normalized_request.pop("issuer_link_id", None)
    if source_identity.get("issuer_link_id") is not None:
        normalized_request["issuer_link_id"] = source_identity["issuer_link_id"]
        normalized_request["identity_scope"] = (
            "listing" if source_identity.get("security_id") is not None else "issuer"
        )
    return normalized_request


def legacy_download_bounds(request: dict[str, Any]) -> dict[str, Any]:
    """Return only selectors and resource ceilings carried by legacy callers.

    FF-G03: the retired ``authorization`` blob is read only for the pre-2.0
    requests it was written for. A v2 request declares its own intent and
    limits, so an inert field left in the caller's payload can no longer
    reroute a v2 acquisition onto the legacy path.
    """
    if request.get("schema_version") == FILING_V2_REQUEST_SCHEMA_VERSION:
        return {}
    prior = request.get("authorization")
    if not isinstance(prior, dict):
        return {}
    return {key: prior[key] for key in ("provider", "allowed_accessions", "max_items", "max_bytes")
            if key in prior}


def has_acquisition_identity(request: dict[str, Any]) -> bool:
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


def use_source_query(source_ref_v2: bool, allow_download: bool, request: dict) -> bool:
    """Keep the opt-in reuse decision out of the legacy orchestrator."""
    if not isinstance(source_ref_v2, bool):
        raise TypeError("source_ref_v2 must be boolean")
    mode = str(request.get("mode") or "").strip().lower()
    return source_ref_v2 and not allow_download and mode != "latest_as_of"


def download_intent(request: dict[str, Any], explicit: bool | None) -> bool:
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
