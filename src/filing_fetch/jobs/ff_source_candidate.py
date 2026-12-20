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

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_resolution import validate_handle_metadata
from filing_fetch.transport.ff_pathless_payload import contains_physical_field
from filing_fetch.transport.ff_redaction import redact_text
from filing_fetch.transport.ff_source_ref import validate_source_ref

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

# Identifying facts from the producer. Optional metadata contributes context
# and cannot invalidate the candidate by itself.
_OPERATION_CANDIDATE_CORE = (
    "byte_size", "content_sha256", "document_id", "document_kind", "title",
)
_CANDIDATE_REQUIRED_TEXT = frozenset({"title", "document_kind"})
_CANDIDATE_OPTIONAL_TEXT = (
    "provider",
    "provider_document_id",
    "form_type",
    "fiscal_period",
    "language",
)
# The producer extends these vocabularies as it learns new business reasons;
# FF reads them, it does not police them.
_CANDIDATE_OPEN_VOCABULARY = frozenset({"publication_status", "exclusion_reason"})
_DIAGNOSTIC_TOKEN = re.compile(r"[a-z][a-z0-9_]*")
# An absolute local location is not a public metadata value. Match the
# start of a value so a document title mentioning a path remains readable.
_ABSOLUTE_LOCAL_LOCATION = re.compile(r"(?:[a-z]:[\\/]|[\\/]|file:)", re.IGNORECASE)
_URN_RE = re.compile(r"urn:[a-z0-9][a-z0-9.:-]{0,255}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def candidate_isolation(index: int, category: str) -> str:
    """One diagnostic line for an isolated candidate record.

    The line carries the record's ordinal and the defect category only, so an
    operator can locate the record without the diagnostic ever repeating
    producer content.
    """
    return f"candidate[{index}]: {category}"



def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _candidate_value_is_public(field: str, value: object) -> bool:
    if isinstance(value, str) and (
        _ABSOLUTE_LOCAL_LOCATION.match(value.lstrip()) or redact_text(value) != value
    ):
        return False
    if field in _CANDIDATE_OPEN_VOCABULARY:
        return isinstance(value, str) and _DIAGNOSTIC_TOKEN.fullmatch(value) is not None
    if field in _CANDIDATE_REQUIRED_TEXT:
        return _has_text(value)
    if field in _CANDIDATE_OPTIONAL_TEXT:
        return value is None or _has_text(value)
    if field == "fiscal_year":
        return value is None or type(value) is int
    if field == "document_id":
        return isinstance(value, str) and _URN_RE.fullmatch(value) is not None
    if field == "content_sha256":
        return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None
    if field == "byte_size":
        return type(value) is int and value >= 0
    # Error views also accept the legacy partial identity candidate shape.
    return value is None or type(value) in (str, bool, int)


def _project_known_values(
    item: dict[str, Any], fields: frozenset[str],
) -> tuple[dict[str, Any], list[str]]:
    """Copy only typed public values; invalid values never reach diagnostics."""
    record = {}
    discarded = []
    for field, value in item.items():
        if field not in fields:
            continue
        if _candidate_value_is_public(field, value):
            record[field] = value
        else:
            discarded.append(field)
    return record, discarded


def _interpret_operation_candidate(item: object) -> tuple[dict[str, Any] | None, list[str]]:
    if not isinstance(item, dict):
        return None, [CANDIDATE_NOT_AN_OBJECT]
    if contains_physical_field(item):
        return None, [CANDIDATE_PHYSICAL_LOCATION]
    if not CANDIDATE_DETAIL_FIELDS.intersection(item):
        return None, [CANDIDATE_UNRECOGNIZED_FIELDS]
    record, discarded = _project_known_values(item, CANDIDATE_DETAIL_FIELDS)
    for field in _OPERATION_CANDIDATE_CORE:
        if field not in record:
            reason = CANDIDATE_INVALID if field in item else CANDIDATE_MISSING
            return None, [f"{reason}:{field}"]
    return record, [f"{CANDIDATE_INVALID}:{field}" for field in sorted(discarded)]


def interpret_operation_candidates(value: object) -> tuple[list[dict[str, Any]], list[str]]:
    """Interpret the optional operation candidate detail (FF-G02).

    Returns the records in producer order and diagnostic lines for discarded
    fields or records.

    The candidate list is diagnostic evidence, not a gate, so the reader is
    deliberately tolerant:

    - no cap: every record the producer published is read;
    - an extension field the producer added is tolerated and dropped from the
      public copy (it is not a field FF uses);
    - ``exclusion_reason`` and ``publication_status`` are open vocabularies:
      a new reason is readable, never a reason to reject the whole list;
    - malformed optional values are omitted; a broken identifying field
      isolates only its own record.
    """
    if not isinstance(value, list):
        return [], []
    records: list[dict[str, Any]] = []
    isolated: list[str] = []
    for index, item in enumerate(value):
        record, defects = _interpret_operation_candidate(item)
        isolated.extend(candidate_isolation(index, category) for category in defects)
        if record is not None:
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
        cleaned, _ = _project_known_values(item, _ERROR_CANDIDATE_FIELDS)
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
