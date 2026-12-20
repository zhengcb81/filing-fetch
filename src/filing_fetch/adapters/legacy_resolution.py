"""Validation of the published local-file handle, including its physical scope."""

from __future__ import annotations

from filing_fetch.transport.ff_company_wiki_connection import WikiEndpoint, legacy_handle_root
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.adapters.legacy_filing_handle import validate_handle
from filing_fetch.domain.filing_resolution import validate_handle_metadata, validate_resolution_envelope
from filing_fetch.domain.resolutions import resolution_trace, source_candidate


def handle_from_resolution(
    resolution: dict,
    request: dict,
    root: WikiEndpoint,
    *,
    envelope: dict | None = None,
    source_ref_v2: bool = False,
) -> dict:
    """Build either the legacy local handle or a pathless source candidate.

    Shared by the reuse path and the FC-802 close-gap path so the handle
    contract (exactly-one match and capture provenance) stays single-sourced.
    """
    matches = resolution.get("matches")
    if not isinstance(matches, list) or len(matches) != 1 or not isinstance(matches[0], dict):
        raise FilingFetchError(
            "company-wiki did not return exactly one source handle",
            code="upstream_error",
            resolution_trace=resolution_trace(resolution),
        )
    handle = dict(matches[0])
    if not source_ref_v2 and handle.get("capture_ready") is not True:
        raise FilingFetchError(
            "source lacks capture provenance: "
            + ", ".join(str(item) for item in handle.get("missing_capture_fields", [])),
            code="not_found",
            resolution_trace=resolution_trace(resolution),
        )
    handle["request_id"] = resolution.get("request_id")
    # The old local-file contract still uses policy_export for containment.
    # The source-ref contract leaves physical eligibility to the one final
    # company-wiki open performed by the consumer.
    policy_snapshot = resolution.get("policy_export") if not source_ref_v2 else None
    expected_policy_hash = None
    if isinstance(policy_snapshot, dict):
        expected_policy_hash = policy_snapshot.get("policy_hash")
    # ZR-307: validate handle and resolution envelope; any failure carries
    # the upstream resolution trace so the error envelope never swallows
    # the exact-reuse / download=0 evidence.
    try:
        if source_ref_v2:
            validate_handle_metadata(handle, request)
        else:
            validate_handle(
                handle,
                request,
                legacy_handle_root(root),
                policy_snapshot=policy_snapshot,
                expected_policy_hash=expected_policy_hash,
            )
        # Validate the upstream acquisition outcome. Legacy mode forwards the
        # full envelope; source-ref mode projects only pathless audit scalars.
        if envelope is None:
            envelope = resolution.get("resolution_envelope")
        if source_ref_v2 and envelope is None:
            raise FilingFetchError(
                "resolution envelope is required for SourceRef v2",
                code="upstream_error",
            )
        if envelope is not None:
            # FC-903: normalize N-1 fields and validate the outcome taxonomy.
            envelope = validate_resolution_envelope(envelope)
            # ZR-405: legacy local handles keep their root-policy hash fence.
            # SourceRef candidates leave current read policy to the consumer.
            envelope_policy_hash = envelope.get("policy_hash")
            if (
                not source_ref_v2
                and envelope_policy_hash is not None
                and expected_policy_hash is not None
                and envelope_policy_hash != expected_policy_hash
            ):
                raise FilingFetchError(
                    "resolution envelope policy_hash does not match the exported root policy",
                    code="upstream_error",
                    resolution_trace=resolution_trace(resolution),
                )
            if not source_ref_v2:
                handle["resolution_envelope"] = dict(envelope)
        if source_ref_v2:
            assert envelope is not None
            return source_candidate(handle, envelope)
    except FilingFetchError as exc:
        exc.resolution_trace = resolution_trace(resolution)
        raise
    return handle
