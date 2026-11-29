"""Application orchestration: the public v2 result and its companion stage.

Use-case layer. Completes the v2 envelope within the filing operation's
deadline; the optional earnings-call companion keeps its original bounded
request and never changes the filing outcome.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from filing_fetch._host import DEFAULT_COMPANY_WIKI_CONFIG
from filing_fetch.adapters import catalog
from ff_request_context import RequestContext


def _resolve_v2_companion(
    *,
    request: dict[str, Any],
    handle: dict[str, Any],
    config_path: Path | None,
    deadline: float,
    stats: dict[str, int],
    request_context: RequestContext | None = None,
) -> dict[str, Any]:
    """Resolve one exact-period companion without changing filing success."""
    if handle.get("status") == "gap":
        return {
            "status": "not_applicable",
            "reason": "filing_not_capture_ready",
            "retryable": False,
        }
    option = request.get("companion_transcript")
    if option is None:
        return {"status": "not_requested", "retryable": False}
    if (
        not isinstance(option, dict)
        or option.get("fiscal_year") is None
        or option.get("fiscal_quarter") is None
    ):
        return {"status": "period_unresolved", "reason": "exact_fy_q_required", "retryable": False}
    try:
        if request_context is not None:
            wiki_root = request_context.connection
            launch_config = request_context.config_path
        else:
            wiki_root = catalog.load_company_wiki_root(config_path=config_path)
            launch_config = config_path or DEFAULT_COMPANY_WIKI_CONFIG
        from transcript_companion import resolve_companion_transcript
        from transcript_tool_transport import EarningsTranscriptsTransport

        transport = EarningsTranscriptsTransport(
            wiki_root=wiki_root,
            config_path=launch_config,
            deadline=deadline,
        )
        result = resolve_companion_transcript(
            request=request,
            filing_handle=handle,
            transport=transport,
        )
        stats["calls"] = stats.get("calls", 0) + transport.company_wiki_calls
        return result
    except Exception as exc:
        return {
            "status": "upstream_error",
            "reason": f"transcript_transport_unavailable:{type(exc).__name__}",
            "retryable": True,
        }


def complete_filing_v2(
    *,
    request: dict[str, Any],
    handle: dict[str, Any],
    config_path: Path | None,
    deadline: float,
    stats: dict[str, int],
    request_context: RequestContext | None = None,
) -> dict[str, Any]:
    """Complete the public v2 result within the filing operation's deadline."""
    from ff_v2_envelope import success_envelope

    transcript = _resolve_v2_companion(
        request=request, handle=handle, config_path=config_path, deadline=deadline,
        stats=stats, request_context=request_context,
    )
    return success_envelope(request, handle, transcript, stats)
