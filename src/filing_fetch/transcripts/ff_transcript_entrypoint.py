"""Configure the public CWP and transcript ports for standalone transcript lookups."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import filing_fetch.transcripts.transcript_tool_transport as transcript_tool_transport
from filing_fetch.transport.ff_company_wiki_connection import WikiConnection, WikiEndpoint
from filing_fetch.transport.ff_configuration import expand_config_path, validate_company_wiki_root
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_owner_paths import OWNER_ROOT
from filing_fetch import composition
from filing_fetch.host import DEFAULT_COMPANY_WIKI_CONFIG
from filing_fetch.adapters import catalog
from filing_fetch.domain.deadlines import filing_operation_deadline
from filing_fetch.domain.filing_protocol import CWP_TRANSCRIPT_DOCUMENT_KIND
from filing_fetch.domain.settings import COMPANY_WIKI_ROOT_ENV, FFSettings
from filing_fetch.domain.stats import normalize_stats
from filing_fetch.transcripts.transcript_companion import (
    resolve_standalone_transcript,
    validate_standalone_transcript_request,
    validate_transcript_query_request,
)

TRANSCRIPT_RESPONSE_SCHEMA_VERSION = "ff-transcript-response/1"


def _resolve_wiki_root(
    *,
    config_path: Path | None,
    company_wiki_root: WikiEndpoint | None,
    settings: FFSettings,
) -> tuple[WikiEndpoint, Path | None]:
    if company_wiki_root is not None:
        root: WikiEndpoint = (
            company_wiki_root
            if isinstance(company_wiki_root, WikiConnection)
            else validate_company_wiki_root(company_wiki_root)
        )
        return root, DEFAULT_COMPANY_WIKI_CONFIG
    if config_path is None and settings.company_wiki_root is not None:
        raw_root = str(settings.company_wiki_root)
        resolved = (
            expand_config_path(
                raw_root,
                field=COMPANY_WIKI_ROOT_ENV,
                skill_root=OWNER_ROOT,
                absolute=True,
            )
            if "${" in raw_root
            else settings.company_wiki_root
        )
        return validate_company_wiki_root(resolved), DEFAULT_COMPANY_WIKI_CONFIG
    return catalog.load_company_wiki_root(config_path=config_path), (
        config_path or DEFAULT_COMPANY_WIKI_CONFIG
    )


def fetch_standalone_transcript(
    request: dict, *, config_path: Path | None, timeout_seconds: float, stats: dict[str, int],
) -> dict:
    """Use the original transcript transport after verified listing lookup."""
    validate_standalone_transcript_request(request)
    deadline = filing_operation_deadline(request, timeout_seconds=timeout_seconds)
    selected = request["identity"]
    try:
        root = catalog.load_company_wiki_root(config_path=config_path)
        query = {
            "company_query": selected["ticker"], "market": selected["market"],
            "exchange": selected.get("exchange"), "document_kind": "earnings_transcript",
            "as_of_date": request["as_of_date"],
        }
        identity = composition.identify_company(request=query, root=root, deadline=deadline, stats=stats)
        if identity["ticker"].casefold() != selected["ticker"].casefold():
            raise FilingFetchError("transcript listing ticker differs from resolved ticker",
                                   code="identity_error")
        transport = transcript_tool_transport.EarningsTranscriptsTransport(
            wiki_root=root, config_path=config_path or DEFAULT_COMPANY_WIKI_CONFIG, deadline=deadline,
        )
    except FilingFetchError as exc:
        exc.stage = "identify"
        raise
    result = resolve_standalone_transcript(request, identity, transport)
    stats["calls"] += transport.company_wiki_calls
    stats["downloads"] += int(result["status"] == "downloaded")
    return result


def fetch_company_transcript(
    request: dict[str, Any],
    *,
    config_path: Path | None = None,
    company_wiki_root: WikiEndpoint | None = None,
    timeout_seconds: float | None = None,
    stats: dict[str, int] | None = None,
    settings: FFSettings | None = None,
) -> dict[str, Any]:
    """Query or fetch one exact-period company transcript without any filing request.

    Local company-wiki catalog reuse ($0) is always checked first; external
    transcript acquisition runs only when ``intent == "fetch_if_missing"`` and
    no local match exists.
    """
    normalized = validate_transcript_query_request(request)
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    effective_timeout = (
        effective_settings.filing_timeout_seconds
        if timeout_seconds is None
        else timeout_seconds
    )
    if effective_timeout <= 0 or not math.isfinite(effective_timeout):
        raise ValueError("timeout_seconds must be positive and finite")
    if company_wiki_root is not None and config_path is not None:
        raise ValueError("company_wiki_root cannot be combined with config_path")
    stats = normalize_stats(stats)
    deadline = filing_operation_deadline(normalized, timeout_seconds=effective_timeout)
    try:
        root, launch_config = _resolve_wiki_root(
            config_path=config_path,
            company_wiki_root=company_wiki_root,
            settings=effective_settings,
        )
        identify_query: dict[str, Any] = {
            "company_query": normalized["company_query"],
            "document_kind": CWP_TRANSCRIPT_DOCUMENT_KIND,
            "as_of_date": normalized["as_of_date"],
        }
        if "market" in normalized:
            identify_query["market"] = normalized["market"]
        if "exchange" in normalized:
            identify_query["exchange"] = normalized["exchange"]
        identity = composition.identify_company(
            request=identify_query, root=root, deadline=deadline, stats=stats,
        )
        if effective_settings.transcript_tool is not None:
            transport = transcript_tool_transport.EarningsTranscriptsTransport(
                wiki_root=root,
                transcript_tool=effective_settings.transcript_tool,
                config_path=launch_config,
                deadline=deadline,
            )
        else:
            transport = transcript_tool_transport.EarningsTranscriptsTransport(
                wiki_root=root,
                config_path=launch_config,
                deadline=deadline,
            )
    except FilingFetchError as exc:
        if exc.stage is None:
            exc.stage = "identify"
        raise
    result = resolve_standalone_transcript(normalized, identity, transport)
    stats["calls"] += transport.company_wiki_calls
    stats["downloads"] += int(result["status"] == "downloaded")
    envelope: dict[str, Any] = {
        "schema_version": TRANSCRIPT_RESPONSE_SCHEMA_VERSION,
        "status": result["status"],
        "company_identity": {
            key: identity[key]
            for key in ("canonical_name", "market", "security_id", "ticker", "exchange")
            if key in identity and identity[key] is not None
        },
        "request_period": {
            "fiscal_year": normalized["fiscal_year"],
            "fiscal_quarter": normalized["fiscal_quarter"],
            "as_of_date": normalized["as_of_date"],
        },
        "intent": normalized["intent"],
        "transcript": result,
        "calls": stats["calls"],
        "downloads": stats["downloads"],
    }
    if "reason" in result:
        envelope["reason"] = result["reason"]
    if "hint" in result:
        envelope["hint"] = result["hint"]
    if "source_ref" in result:
        envelope["source_ref"] = result["source_ref"]
    return envelope
