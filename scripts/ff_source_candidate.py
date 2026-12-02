"""Pure logical candidate binding/projection shared by query and ensure.

This boundary never opens original bytes or reinterprets CWP storage policy.
The consumer's verified-open remains responsible for actual byte validation.

FF-G02: one candidate interpretation rule covers the whole read-to-output
chain. The optional candidate detail is diagnostic evidence, not a gate: the
reader takes every record it can interpret, keeps the producer's order, and
isolates a record it cannot interpret instead of discarding the whole list.
"""

from __future__ import annotations

import re
from typing import Any

from ff_errors import FilingFetchError
from filing_fetch.domain.filing_resolution import validate_handle_metadata
from ff_pathless_payload import contains_physical_field
from ff_source_ref import validate_source_ref

SOURCE_CANDIDATE_FIELDS = frozenset(
    {
        "request_id",
        "document_id",
        "source_id",
        "title",
        "document_kind",
        "fiscal_year",
        "fiscal_period",
        "period_end",
        "form_type",
        "market",
        "security_id",
        "issuer_link_id",
        "language",
        "published_date",
        "https_url",
        "snapshot_sha256",
        "content_sha256",
        "retrieved_at",
        "provider",
        "provider_document_id",
        "collector_name",
        "collector_version",
        "byte_size",
        "mime_type",
        "capture_ready",
    }
)

COMPANY_IDENTITY_FIELDS = frozenset(
    {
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
        "issuer_link_id",
        "identity_scope",
        "verified",
        "active",
    }
)

# FF-1: the candidate-detail field set the CWP producer lane emits on
# ambiguous/not_found operations (shared consumer contract). FF reads the
# fields it uses; a producer extension field is tolerated and dropped from
# the public copy, because it is not a field FF uses.
CANDIDATE_DETAIL_FIELDS = frozenset(
    {
        "document_id",
        "title",
        "document_kind",
        "provider",
        "provider_document_id",
        "form_type",
        "fiscal_year",
        "fiscal_period",
        "language",
        "content_sha256",
        "byte_size",
        "publication_status",
        "exclusion_reason",
    }
)
# The public candidate DTO covers both producer shapes: an operation candidate
# detail and a company-identity candidate.
PUBLIC_CANDIDATE_FIELDS = CANDIDATE_DETAIL_FIELDS | COMPANY_IDENTITY_FIELDS
_ERROR_CANDIDATE_FIELDS = PUBLIC_CANDIDATE_FIELDS
# The error codes whose responses may carry candidate details (shared by the
# v2 error envelope and the job error view so the two faces cannot drift).
ERROR_CANDIDATE_CODES = frozenset({"ambiguous", "identity_error", "not_found"})

# FF-G02: the categories a candidate record can be isolated under. A category
# names the defect only - the offending record's values never reach a
# diagnostic, so isolating a record can never leak producer content.
CANDIDATE_NOT_AN_OBJECT = "not_an_object"
CANDIDATE_PHYSICAL_LOCATION = "physical_location"
CANDIDATE_UNRECOGNIZED_FIELDS = "unrecognized_fields"
CANDIDATE_MISSING = "missing"
CANDIDATE_INVALID = "invalid"

# The fields FF uses, in a stable order: the missing-field diagnostic names
# the first absent field, so the same broken record always reports the same
# category.
_CANDIDATE_DETAIL_ORDER = tuple(sorted(CANDIDATE_DETAIL_FIELDS))
_CANDIDATE_REQUIRED_TEXT = ("title", "document_kind")
_CANDIDATE_OPTIONAL_TEXT = (
    "provider",
    "provider_document_id",
    "form_type",
    "fiscal_period",
    "language",
)
# The producer extends these vocabularies as it learns new business reasons;
# FF reads them, it does not police them.
_CANDIDATE_OPEN_VOCABULARY = ("publication_status", "exclusion_reason")
_URN_RE = re.compile(r"urn:[a-z0-9][a-z0-9.:-]{0,255}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def candidate_isolation(index: int, category: str) -> str:
    """One diagnostic line for an isolated candidate record.

    The line carries the record's ordinal and the defect category only, so an
    operator can locate the record without the diagnostic ever repeating
    producer content.
    """
    return f"candidate[{index}]: {category}"


def _interpret_operation_candidate(item: object) -> tuple[dict[str, Any] | None, str]:
    """Interpret one operation candidate record against the fields FF uses.

    Returns the public copy and an empty category, or None and the category
    that isolated the record.
    """
    if not isinstance(item, dict):
        return None, CANDIDATE_NOT_AN_OBJECT
    if contains_physical_field(item):
        return None, CANDIDATE_PHYSICAL_LOCATION
    if not any(field in item for field in _CANDIDATE_DETAIL_ORDER):
        # Nothing FF uses is here: the record carries no candidate detail.
        return None, CANDIDATE_UNRECOGNIZED_FIELDS
    for field in _CANDIDATE_DETAIL_ORDER:
        if field not in item:
            return None, f"{CANDIDATE_MISSING}:{field}"
    document_id = item["document_id"]
    if (
        not isinstance(document_id, str)
        or not document_id.strip()
        or document_id != document_id.strip()
        or not _URN_RE.fullmatch(document_id)
    ):
        return None, f"{CANDIDATE_INVALID}:document_id"
    for field in _CANDIDATE_REQUIRED_TEXT:
        value = item[field]
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            return None, f"{CANDIDATE_INVALID}:{field}"
    for field in _CANDIDATE_OPTIONAL_TEXT:
        value = item[field]
        if value is not None and (
            not isinstance(value, str) or not value.strip() or value != value.strip()
        ):
            return None, f"{CANDIDATE_INVALID}:{field}"
    fiscal_year = item["fiscal_year"]
    if fiscal_year is not None and type(fiscal_year) is not int:
        return None, f"{CANDIDATE_INVALID}:fiscal_year"
    digest = item["content_sha256"]
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return None, f"{CANDIDATE_INVALID}:content_sha256"
    byte_size = item["byte_size"]
    if type(byte_size) is not int or byte_size < 0:
        return None, f"{CANDIDATE_INVALID}:byte_size"
    for field in _CANDIDATE_OPEN_VOCABULARY:
        value = item[field]
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            return None, f"{CANDIDATE_INVALID}:{field}"
    return {field: item[field] for field in _CANDIDATE_DETAIL_ORDER}, ""


def interpret_operation_candidates(value: object) -> tuple[list[dict[str, Any]], list[str]]:
    """Interpret the optional operation candidate detail (FF-G02).

    Returns the interpretable records (public copies, producer order kept)
    and one diagnostic line per isolated record.

    The candidate list is diagnostic evidence, not a gate, so the reader is
    deliberately tolerant:

    - no cap: every record the producer published is read;
    - an extension field the producer added is tolerated and dropped from the
      public copy (it is not a field FF uses);
    - ``exclusion_reason`` and ``publication_status`` are open vocabularies:
      a new reason is readable, never a reason to reject the whole list;
    - a record that breaks the shape of a field FF uses is isolated to that
      record; the rest of the list still reaches the caller.
    """
    if not isinstance(value, list):
        return [], []
    records: list[dict[str, Any]] = []
    isolated: list[str] = []
    for index, item in enumerate(value):
        record, category = _interpret_operation_candidate(item)
        if record is None:
            isolated.append(candidate_isolation(index, category))
            continue
        records.append(record)
    return records, isolated


def projected_error_candidates(value: object) -> list[dict[str, Any]] | None:
    """Safety projection for candidate details riding error envelopes.

    Accepts either producer shape — operation candidate detail (closed field
    set, already validated at operation intake) or company-identity
    candidates from an ambiguous resolve — and returns only closed, pathless
    copies.

    FF-G02: a record that cannot be projected (not an object, carrying a
    physical location, or contributing no recognized field) is isolated to
    that record instead of costing the caller the whole list; the surviving
    records keep the producer's order. Nothing unsafe is ever projected, and
    a bad record never empties the unrelated ones. Returns None when nothing
    survives.
    """
    if not isinstance(value, list) or not value:
        return None
    projected: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict) or contains_physical_field(item):
            continue
        cleaned = {key: child for key, child in item.items() if key in _ERROR_CANDIDATE_FIELDS}
        if not cleaned:
            continue
        projected.append(cleaned)
    return projected or None


def project_source_candidate_fields(candidate: dict[str, Any]) -> dict[str, Any]:
    """Project known source fields and omit unknown capture diagnostics."""
    return {
        key: value for key, value in candidate.items()
        if key in SOURCE_CANDIDATE_FIELDS and (key != "capture_ready" or type(value) is bool)
    }


def validate_source_candidate(
    candidate: object,
    source_ref: object,
    *,
    request_id: object,
    request: dict[str, Any],
    company_identity: dict[str, Any],
    source_identity: dict[str, Any] | None = None,
    context: str,
) -> dict[str, Any]:
    """Validate once, project one owned shape, and bind the known logical identity."""
    ref = validate_source_ref(source_ref)
    if not isinstance(candidate, dict) or candidate.get("source_ref") != ref:
        raise FilingFetchError(f"company-wiki {context} SourceRef mismatch", code="upstream_error")
    if contains_physical_field(candidate):
        raise FilingFetchError(
            f"company-wiki {context} leaked a physical location", code="upstream_error"
        )
    handle = project_source_candidate_fields(candidate)
    handle["source_ref"] = ref
    handle["request_id"] = request_id
    # Unknown publication is metadata, not availability authority. Keep it
    # explicit for the consumer's verified-open; never invent it from retrieval.
    validate_handle_metadata(handle, request, allow_unknown_publication_date=True)
    bindings = {
        "document_id": "document_id",
        "source_id": "source_id",
        "snapshot_sha256": "content_sha256",
        "byte_size": "byte_size",
        "mime_type": "mime_type",
    }
    if any(handle.get(field) != ref[ref_field] for field, ref_field in bindings.items()):
        raise FilingFetchError(
            f"company-wiki {context} candidate identity mismatch", code="upstream_error"
        )
    if handle.get("document_kind") != request.get("document_kind"):
        raise FilingFetchError(
            f"company-wiki {context} document_kind mismatch", code="upstream_error"
        )
    if (
        request.get("fiscal_year") is not None
        and handle.get("fiscal_year") != request["fiscal_year"]
    ):
        raise FilingFetchError(
            f"company-wiki {context} fiscal_year mismatch", code="upstream_error"
        )
    for field in ("form_type", "fiscal_period", "provider", "provider_document_id"):
        expected = request.get(field)
        if expected is not None and handle.get(field) != expected:
            raise FilingFetchError(
                f"company-wiki {context} {field} mismatch", code="upstream_error"
            )
    source_identity = source_identity or company_identity
    expected_market = request.get("source_market") or source_identity.get("market")
    expected_security_id = source_identity.get("security_id")
    if source_identity.get("market") != expected_market:
        raise FilingFetchError(
            f"company-wiki {context} source identity market mismatch", code="upstream_error"
        )
    for field, expected in (("market", expected_market), ("security_id", expected_security_id)):
        if expected is not None and handle.get(field) != expected:
            raise FilingFetchError(
                f"company-wiki {context} source {field} mismatch", code="upstream_error"
            )
    expected_link_id = source_identity.get("issuer_link_id")
    if expected_link_id is not None and handle.get("issuer_link_id") != expected_link_id:
        raise FilingFetchError(
            f"company-wiki {context} source issuer_link_id mismatch", code="upstream_error"
        )
    handle["company_identity"] = {
        key: value for key, value in company_identity.items() if key in COMPANY_IDENTITY_FIELDS
    }
    if (
        source_identity.get("market") != company_identity.get("market")
        or source_identity.get("security_id") != company_identity.get("security_id")
        or source_identity.get("issuer_link_id") != company_identity.get("issuer_link_id")
    ):
        handle["source_identity"] = {
            key: value for key, value in source_identity.items() if key in COMPANY_IDENTITY_FIELDS
        }
    handle["prompt_injection_status"] = candidate.get("prompt_injection_status")
    handle["byte_verified"] = False
    return handle
