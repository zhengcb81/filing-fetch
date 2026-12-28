"""Complete a v2 filing response through the declared companion capability."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any, Protocol

import filing_fetch.transport.ff_v2_envelope as ff_v2_envelope
from filing_fetch.transcripts.transcript_companion import TranscriptTransport, resolve_companion_transcript

_LOGGER = logging.getLogger("filing_fetch.usecases.complete")


class ObservedTranscript(TranscriptTransport, Protocol):
    """Transcript operations and their measured catalog calls."""

    @property
    def company_wiki_calls(self) -> int: ...


def _has_verified_identity(identity: Any) -> bool:
    return (
        isinstance(identity, dict)
        and identity.get("verified") is True
        and identity.get("active") is True
    )


def _resolve_v2_companion(
    *,
    request: dict[str, Any],
    handle: dict[str, Any],
    stats: dict[str, int],
    open_transcript: Callable[[], ObservedTranscript],
) -> dict[str, Any]:
    """Resolve one exact-period companion without changing filing success."""
    option = request.get("companion_transcript")
    if handle.get("status") == "gap":
        # FG-05: a non-fatal filing gap does not drop a requested reuse_only
        # transcript lookup when verified company identity is available.
        can_reuse_companion = (
            isinstance(option, dict)
            and option.get("intent") == "reuse_only"
            and _has_verified_identity(handle.get("company_identity"))
        )
        if not can_reuse_companion:
            return {
                "status": "not_applicable",
                "reason": "filing_not_capture_ready",
                "retryable": False,
            }
    if option is None:
        return {"status": "not_requested", "retryable": False}
    if (
        not isinstance(option, dict)
        or option.get("fiscal_year") is None
        or option.get("fiscal_quarter") is None
    ):
        return {"status": "period_unresolved", "reason": "exact_fy_q_required", "retryable": False}
    try:
        transport = open_transcript()
        result = resolve_companion_transcript(
            request=request,
            filing_handle=handle,
            transport=transport,
        )
        stats["calls"] = stats.get("calls", 0) + transport.company_wiki_calls
        return result
    except Exception as exc:
        _LOGGER.debug(
            "companion transcript transport unavailable: %s",
            type(exc).__name__,
            exc_info=True,
        )
        return {
            "status": "upstream_error",
            "reason": f"transcript_transport_unavailable:{type(exc).__name__}",
            "retryable": True,
        }


def resolve_companion_reuse_for_identity(
    *,
    request: dict[str, Any],
    company_identity: dict[str, Any],
    stats: dict[str, int],
    open_transcript: Callable[[], ObservedTranscript],
) -> dict[str, Any]:
    """Resolve a requested reuse_only companion using an already-verified identity."""
    return _resolve_v2_companion(
        request=request,
        handle={"status": "gap", "company_identity": company_identity},
        stats=stats,
        open_transcript=open_transcript,
    )


def complete_with_transcript(
    *,
    request: dict[str, Any],
    handle: dict[str, Any],
    stats: dict[str, int],
    open_transcript: Callable[[], ObservedTranscript],
) -> dict[str, Any]:
    """Complete the public result without owning the companion's deployment."""
    transcript = _resolve_v2_companion(
        request=request, handle=handle, stats=stats, open_transcript=open_transcript,
    )
    return ff_v2_envelope.success_envelope(request, handle, transcript, stats)
