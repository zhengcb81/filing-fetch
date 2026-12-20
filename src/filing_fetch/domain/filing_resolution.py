"""Validate CWP resolution and pathless evidence without opening a source file."""

from __future__ import annotations

import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import validate_iso_date


RESOLUTION_ENVELOPE_SCHEMA_VERSION = "1.0"
RESOLUTION_ENVELOPE_OUTCOMES = frozenset(
    {
        "reused_existing",
        "reused_after_discovery",
        "downloaded_new",
        "gap",
        "ambiguous",
        "rejected",
        "missing",
        "failed",
    }
)
RESOLUTION_ENVELOPE_BUNDLE_STATUSES = frozenset({"unavailable", "available"})
# FC-905-a: diagnostic review state; byte and identity checks decide v2 readiness.
RESOLUTION_ENVELOPE_PROMPT_INJECTION_STATUSES = frozenset(
    {"not_detected", "detected_and_ignored", "not_reviewed"}
)


def validate_resolution_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Deep-validate the company-wiki resolution envelope (FC-704 + FC-903).

    The envelope carries the journal-reconciled acquisition outcome and the
    download event count — the evidence the revenue receipt derives from.
    Anything outside the taxonomy or an impossible event count is an
    upstream error: fabricated evidence must never reach a consumer.

    FC-903 (N/N-1): returns the envelope dict, possibly a normalized copy —
    a pre-FC-902 company-wiki envelope that omits ``bundle_status`` gains the
    explicit honest ``bundle_status="unavailable"`` (never a faked
    empty-green ``available``).  ``bundle_status="available"`` requires a
    SHA-256 ``bundle_hash`` and a bundle dict whose hash matches — fail
    closed.  Artifact validity is NOT re-decided: valid/invalid handles are
    forwarded verbatim.
    """
    if not isinstance(envelope, dict):
        raise FilingFetchError("resolution_envelope must be an object", code="upstream_error")
    if envelope.get("envelope_schema_version") != RESOLUTION_ENVELOPE_SCHEMA_VERSION:
        raise FilingFetchError(
            f"resolution_envelope schema_version must be {RESOLUTION_ENVELOPE_SCHEMA_VERSION}",
            code="upstream_error",
        )
    outcome = envelope.get("outcome")
    if outcome not in RESOLUTION_ENVELOPE_OUTCOMES:
        raise FilingFetchError(
            f"resolution_envelope outcome is outside the taxonomy: {outcome!r}",
            code="upstream_error",
        )
    events = envelope.get("download_events")
    if isinstance(events, bool) or events not in (0, 1):
        raise FilingFetchError(
            f"resolution_envelope download_events must be 0 or 1: {events!r}",
            code="upstream_error",
        )
    policy_hash = envelope.get("policy_hash")
    if policy_hash is not None and not (
        isinstance(policy_hash, str) and re.fullmatch(r"[0-9a-f]{64}", policy_hash)
    ):
        raise FilingFetchError(
            "resolution_envelope policy_hash must be a lowercase SHA-256 or null",
            code="upstream_error",
        )
    epoch = envelope.get("activation_epoch")
    if epoch is not None and not (isinstance(epoch, str) and epoch.strip()):
        raise FilingFetchError(
            "resolution_envelope activation_epoch must be text or null",
            code="upstream_error",
        )
    bundle_status = envelope.get("bundle_status")
    if bundle_status is None:
        # FC-903 N-1: a pre-FC-902 company-wiki envelope carries no bundle
        # status.  Normalize a COPY to the explicit honest 'unavailable' —
        # never a faked green — and leave the caller's dict untouched.
        envelope = dict(envelope)
        envelope["bundle_status"] = "unavailable"
        bundle_status = "unavailable"
    if bundle_status not in RESOLUTION_ENVELOPE_BUNDLE_STATUSES:
        raise FilingFetchError(
            f"resolution_envelope bundle_status is outside the enum: {bundle_status!r}",
            code="upstream_error",
        )
    if bundle_status == "available":
        bundle_hash = envelope.get("bundle_hash")
        if not (isinstance(bundle_hash, str) and re.fullmatch(r"[0-9a-f]{64}", bundle_hash)):
            raise FilingFetchError(
                "bundle_status=available requires a SHA-256 bundle_hash",
                code="upstream_error",
            )
        bundle = envelope.get("bundle")
        if not isinstance(bundle, dict) or bundle.get("bundle_hash") != bundle_hash:
            raise FilingFetchError(
                "bundle_status=available requires a bundle dict whose "
                "bundle_hash matches the envelope's",
                code="upstream_error",
            )
        if bundle.get("schema_version") != "1.0":
            raise FilingFetchError(
                "bundle schema_version must be '1.0'",
                code="upstream_error",
            )
    # FC-905-b N-1: normalize missing trusted-evidence fields to their
    # explicit honest defaults on a COPY (never faked, never clobbered).
    changed = False
    if "prompt_injection_status" not in envelope:
        envelope = dict(envelope)
        changed = True
        envelope["prompt_injection_status"] = "not_reviewed"
    for count_key in ("parser_calls", "llm_calls"):
        if count_key not in envelope:
            if not changed:
                envelope = dict(envelope)
                changed = True
            envelope[count_key] = None
    prompt_injection_status = envelope.get("prompt_injection_status")
    if prompt_injection_status not in RESOLUTION_ENVELOPE_PROMPT_INJECTION_STATUSES:
        raise FilingFetchError(
            "resolution_envelope prompt_injection_status is outside the enum: "
            f"{prompt_injection_status!r}",
            code="upstream_error",
        )
    for count_key in ("parser_calls", "llm_calls"):
        value = envelope.get(count_key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise FilingFetchError(
                f"resolution_envelope {count_key} must be a non-negative "
                f"integer or null: {value!r}",
                code="upstream_error",
            )
    return envelope


# ---------------------------------------------------------------------------
# Handle validation
# ---------------------------------------------------------------------------

FILING_HANDLE_FIELDS = frozenset(
    {
        "request_id",
        "document_id",
        "source_id",
        "title",
        "published_date",
        "https_url",
        "canonical_path",
        "snapshot_sha256",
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


def validate_handle_metadata(
    handle: dict[str, Any],
    request: dict[str, Any],
    *,
    allow_unknown_publication_date: bool = False,
) -> None:
    """Validate the identity needed for a pathless source candidate.

    The final consumer opens the SourceRef through company-wiki.  A candidate
    therefore does not interpret root policy or claim that bytes were read.
    Collector, URL, and ``capture_ready`` fields are diagnostic metadata; they
    do not decide whether the consumer may open a locally verified SourceRef.
    A logical SourceRef candidate may explicitly preserve a null publication
    date for the consumer's verified-open availability check. Missing and
    malformed dates remain errors; all other callers retain strict defaults.
    """
    required = FILING_HANDLE_FIELDS - {
        "canonical_path", "https_url", "retrieved_at", "provider",
        "provider_document_id", "collector_name", "collector_version",
        "capture_ready",
    }
    missing = required - set(handle)
    if missing:
        raise FilingFetchError(
            f"handle missing required field(s): {', '.join(sorted(missing))}",
            code="upstream_error",
        )
    for name in ("request_id", "document_id", "source_id", "mime_type"):
        value = handle.get(name)
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise FilingFetchError(
                f"handle {name} must be non-empty trimmed text", code="upstream_error"
            )
    digest = handle.get("snapshot_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise FilingFetchError("handle snapshot_sha256 is invalid", code="upstream_error")
    if handle.get("content_sha256", digest) != digest:
        raise FilingFetchError("handle content_sha256 differs from snapshot_sha256", code="upstream_error")
    size = handle.get("byte_size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise FilingFetchError("handle byte_size is invalid", code="upstream_error")
    published = handle.get("published_date")
    if published is None and allow_unknown_publication_date is True:
        return
    published = validate_iso_date(published, "handle published_date", code="upstream_error")
    as_of = request.get("as_of_date")
    if isinstance(as_of, str) and as_of and published > as_of:
        raise FilingFetchError("handle published_date is after as_of_date", code="upstream_error")
