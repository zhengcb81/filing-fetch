"""Read-only job recovery policy, independent of deployment and job storage."""

from __future__ import annotations

from typing import Any, Protocol

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.jobs.ff_job_contracts import FFJobError, build_result_view


class RecoverySources(Protocol):
    """Find an earlier outcome without starting an acquisition."""

    def lookup_filing(self, request: dict[str, Any], *, stats: dict[str, int]) -> dict[str, Any]: ...

    def lookup_statements(self, request: dict[str, Any], *, stats: dict[str, int]) -> dict[str, Any]: ...

    def lookup_transcript(self, request: dict[str, Any], *, stats: dict[str, int]) -> dict[str, Any]: ...


def query_recovery(
    kind: str,
    request: dict[str, Any],
    *,
    owner_job_id: str,
    sources: RecoverySources,
) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
    """Read the actual source owner once and project a pathless recovery result."""
    stats = {"calls": 0, "downloads": 0}
    try:
        if kind == "filing.acquire":
            # Preserve the recorded period policy. The read port can query only the indexed catalog.
            envelope = sources.lookup_filing(request, stats=stats)
            status = "succeeded" if envelope.get("status") == "source_candidate" else "failed"
            code = "not_found" if envelope.get("status") == "gap" else "upstream_error"
            reason = (envelope.get("filing") or {}).get("reason") or envelope.get("status")
        elif kind == "statements.acquire":
            reuse = {key: value for key, value in request.items()
                     if key not in {"acquisition_limits", "continuation"}}
            reuse["intent"] = "reuse_only"
            envelope = sources.lookup_statements(reuse, stats=stats)
            landed = envelope.get("status")
            status = "succeeded" if landed in {"complete", "partial"} else "failed"
            code = "not_found" if landed == "not_found" else "upstream_error"
            reason = landed
        else:
            reuse = {key: value for key, value in request.items() if key != "acquisition_limits"}
            reuse["intent"] = "reuse_only"
            envelope = sources.lookup_transcript(reuse, stats=stats)
            landed = envelope.get("status")
            status = "succeeded" if landed == "reused" else "failed"
            code = "not_found" if landed == "not_found" else "upstream_error"
            reason = envelope.get("reason") or landed
    except FilingFetchError as exc:
        # The read failed too. Keep the original job unknown and preserve the causal chain.
        raise FFJobError(f"reconcile query failed: {exc}", code=exc.code) from exc

    error = None
    if status == "failed":
        error = {
            "code": code,
            "message": f"reconcile read-only query confirms absence: {reason}",
            "owner": "filing-fetch",
            "retryable": code == "upstream_error",
            "next_actions": (["correct_scope_and_resubmit"] if code == "not_found"
                             else ["retry_then_reconcile"]),
            "correlation_id": owner_job_id,
        }
    return status, error, build_result_view(kind, envelope, stats)
