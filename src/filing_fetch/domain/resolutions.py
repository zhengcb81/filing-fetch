"""Pure resolution evidence projection and pathless source references."""

from __future__ import annotations

from typing import Any

from filing_fetch.jobs.ff_source_candidate import project_source_candidate_fields


def source_candidate(handle: dict[str, Any], envelope: dict[str, Any]) -> dict[str, Any]:
    """Project one source reference without physical storage or bundle fields."""
    candidate = project_source_candidate_fields(handle)
    candidate["source_ref"] = {
        "schema_version": "2.0",
        "document_id": handle["document_id"],
        "source_id": handle["source_id"],
        "content_sha256": handle["snapshot_sha256"],
        "byte_size": handle["byte_size"],
        "mime_type": handle["mime_type"],
    }
    candidate["resolution_outcome"] = envelope["outcome"]
    candidate["download_events"] = envelope["download_events"]
    candidate["prompt_injection_status"] = envelope["prompt_injection_status"]
    return candidate


def resolution_trace(resolution: dict | None) -> dict[str, Any] | None:
    """Build a compact trace of the upstream resolution evidence.

    ZR-307: the trace survives downstream handle/validation failures so the
    error envelope never swallows the exact-reuse / download=0 evidence.
    """
    if not isinstance(resolution, dict):
        return None
    return {
        "request_id": resolution.get("request_id"),
        "status": resolution.get("status"),
        "reason": resolution.get("reason"),
    }
