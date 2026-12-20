"""Pure identity interpretation of company-wiki's published identity payloads.

Domain layer: zero I/O. CWP owns identity, scope, original bytes and hash;
this module only interprets the payloads company-wiki already published and
raises the shared typed failures when they cannot be trusted.
"""

from __future__ import annotations

import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import SUPPORTED_COMPANY_WIKI_CONTRACTS
from filing_fetch.jobs.ff_source_candidate import COMPANY_IDENTITY_FIELDS as _COMPANY_IDENTITY_FIELDS


def resolved_company_identity(payload: dict[str, Any]) -> dict[str, Any]:
    status = payload.get("status")
    reason = payload.get("reason")
    if status != "resolved":
        # Surface any candidate identities company-wiki returned so the caller
        # can disambiguate (e.g. dual-class tickers GOOGL/GOOG) instead of
        # seeing a bare identity_error.
        raw_candidates = payload.get("candidates")
        candidates = raw_candidates if isinstance(raw_candidates, list) else None
        raise FilingFetchError(
            f"company identity is not uniquely resolved: {status} / {reason}",
            code="identity_error",
            candidates=candidates,
        )
    if payload.get("schema_version") not in SUPPORTED_COMPANY_WIKI_CONTRACTS[
        "supported_identity_schema_versions"
    ]:
        raise FilingFetchError(
            "company identity schema_version is unsupported",
            code="identity_error",
        )
    resolved = payload.get("resolved")
    if not isinstance(resolved, dict):
        raise FilingFetchError("resolved company identity is missing", code="identity_error")
    for name in (
        "canonical_name",
        "market",
        "exchange",
        "ticker",
        "security_id",
        "match_basis",
        "matched_value",
        "source_name",
        "source_url",
        "source_record_id",
    ):
        value = resolved.get(name)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise FilingFetchError(
                f"company_identity.{name} must be non-empty trimmed text",
                code="identity_error",
            )
    issuer_link_id = resolved.get("issuer_link_id")
    if issuer_link_id is not None and (
        not isinstance(issuer_link_id, str)
        or re.fullmatch(r"issuer-link-v1:[0-9a-f]{64}", issuer_link_id) is None
    ):
        raise FilingFetchError("company_identity.issuer_link_id is invalid", code="identity_error")
    if resolved.get("verified") is not True or resolved.get("active") is not True:
        raise FilingFetchError(
            "company identity must be verified and active before source resolution",
            code="identity_error",
        )
    if resolved["market"] not in {"CN", "HK", "US"}:
        raise FilingFetchError("company identity market is unsupported", code="identity_error")
    return dict(resolved)


def resolved_source_identity(
    payload: dict[str, Any], *, market: str,
) -> dict[str, Any]:
    """Resolve a market-level issuer scope when several exact listings share one link.

    A company filing belongs to the issuer, not to one share counter or class.
    Collapsing an ambiguous set is safe only when every candidate is active,
    verified, exact, in the requested source market, and carries the same
    owner-provided issuer link. Fuzzy or unlinked ambiguity remains an error.
    """
    try:
        return resolved_company_identity(payload)
    except FilingFetchError as original_error:
        if payload.get("status") != "ambiguous":
            raise
        raw_candidates = payload.get("candidates")
        if not isinstance(raw_candidates, list) or not raw_candidates:
            raise original_error
        validated: list[dict[str, Any]] = []
        for candidate in raw_candidates:
            try:
                validated.append(resolved_company_identity({
                    "schema_version": payload.get("schema_version"),
                    "status": "resolved",
                    "reason": payload.get("reason"),
                    "resolved": candidate,
                }))
            except FilingFetchError as candidate_error:
                raise original_error from candidate_error
        link_ids = {item.get("issuer_link_id") for item in validated}
        names = {item["canonical_name"] for item in validated}
        exact_bases = {
            "issuer_link_exact", "ticker_exact", "official_name_exact", "alias_exact",
        }
        if (
            len(link_ids) != 1
            or None in link_ids
            or len(names) != 1
            or any(item["market"] != market for item in validated)
            or any(item["match_basis"] not in exact_bases for item in validated)
        ):
            raise original_error
        return {
            "canonical_name": validated[0]["canonical_name"],
            "market": market,
            "match_basis": "issuer_link_exact",
            "matched_value": validated[0]["matched_value"],
            "issuer_link_id": next(iter(link_ids)),
            "verified": True,
            "active": True,
            "identity_scope": "issuer",
            "security_id": None,
            "ticker": None,
            "exchange": None,
            "source_name": None,
            "source_url": None,
            "source_record_id": None,
        }


def same_issuer_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Require the owner-provided cross-market link when listings differ.

    Names and tickers are display/discovery fields; normalization cannot prove
    that two market-specific securities belong to one issuer.
    """
    left_link = left.get("issuer_link_id")
    right_link = right.get("issuer_link_id")
    return (
        isinstance(left_link, str)
        and isinstance(right_link, str)
        and left_link == right_link
    )


def _candidate_company_identity(identity: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in identity.items() if key in _COMPANY_IDENTITY_FIELDS}
