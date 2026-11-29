"""Application orchestration: reuse-first resolution with explicit miss handling.

Use-case layer. Consumes the typed CatalogPort (adapters) and the pure
domain rules; decides local reuse, explicit missing-source attempts, the
optional latest_as_of metadata discovery, issuer-scoped identity and the
error attribution. No process transport here - the port owns it.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from ff_errors import FilingFetchError
from ff_provider_cause import (
    diagnose_acquisition_failure,
    source_condition,
    validated_acquisition_failure,
)
from filing_contracts import (
    FILING_V2_REQUEST_SCHEMA_VERSION,
    SUPPORTED_COMPANY_WIKI_CONTRACTS,
    validate_request,
)
from ff_company_wiki_connection import WikiConnection, WikiEndpoint
from ff_request_context import RequestContext
from ff_source_candidate import validate_source_candidate
from filing_fetch._host import DEFAULT_COMPANY_WIKI_CONFIG
from filing_fetch.adapters import catalog
from filing_fetch.adapters.catalog import WikiCatalogAdapter, _validate_company_wiki_root
from filing_fetch.domain.deadlines import filing_operation_deadline
from filing_fetch.domain.identity import (
    _candidate_company_identity,
    _resolved_company_identity,
    _resolved_source_identity,
    _same_issuer_identity,
)
from filing_fetch.domain.operations import (
    _pathless_operation_gap,
    _pathless_operation_handle,
)
from filing_fetch.domain.requests import (
    _command_arguments,
    _download_intent,
    _has_acquisition_identity,
    _identity_arguments,
    _source_query_request,
    _use_source_query,
)
from filing_fetch.domain.resolutions import _handle_from_resolution, _resolution_trace
from filing_fetch.domain.stats import _normalize_stats, _record_download_events


def identify_company(
    *, request: dict[str, Any], root: WikiEndpoint, deadline: float,
    stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Resolve the requested listing through CWP without source discovery."""
    port = WikiCatalogAdapter(root)
    issuer_scope = request.get("market") is None and request.get("source_market") is not None
    identity_request = {**request, "market": request["source_market"]} if issuer_scope else request
    identity_payload = port.run_json_retry(
        command=[*port.catalog_command(), "identify", *_identity_arguments(identity_request)],
        action="identify", deadline=deadline, stats=stats,
    )
    try:
        identity = (_resolved_source_identity(identity_payload, market=request["source_market"])
                    if issuer_scope else _resolved_company_identity(identity_payload))
    except FilingFetchError as exc:
        exc.stage = "identify"
        raise
    if identity_request.get("market") is not None and identity["market"] != identity_request["market"]:
        raise FilingFetchError(
            "company-wiki identity market does not match the selected listing market",
            code="identity_error", stage="identify",
        )
    return identity


def _source_query_candidate(
    *,
    port: WikiCatalogAdapter,
    normalized_request: dict[str, Any],
    request: dict[str, Any],
    company_identity: dict[str, Any],
    source_identity: dict[str, Any],
    deadline: float,
    stats: dict[str, int],
    prepare_missing: bool,
) -> dict[str, Any]:
    """Get a provisional pathless candidate from CWP's DB-only query CLI.

    No source bytes or root paths cross this boundary. The downstream CWP
    ``open_version(filing_reuse)`` remains the sole verified source read.
    """
    try:
        payload = port.source_query(
            normalized_request=normalized_request, deadline=deadline, stats=stats,
        )
    except FilingFetchError as exc:
        if (not prepare_missing or exc.code != "not_found"
                or request.get("schema_version") != FILING_V2_REQUEST_SCHEMA_VERSION
                or request.get("filing_intent") != "reuse_only"):
            raise
        port.prepare_local_source(
            source_request=_source_query_request(normalized_request),
            deadline=deadline, stats=stats,
        )
        payload = port.source_query(
            normalized_request=normalized_request, deadline=deadline, stats=stats,
        )
    matches = payload.get("matches")
    candidates = payload.get("candidates")
    if (
        not isinstance(matches, list)
        or len(matches) != 1
        or not isinstance(candidates, list)
        or len(candidates) != 1
        or not isinstance(matches[0], dict)
        or not isinstance(candidates[0], dict)
    ):
        raise FilingFetchError(
            "company-wiki source query did not return one candidate",
            code="upstream_error",
        )
    handle = validate_source_candidate(
        candidates[0], matches[0], request_id=payload.get("request_id"),
        request=request, company_identity=company_identity, source_identity=source_identity,
        context="source query",
    )
    handle["resolution_outcome"] = "reused_existing"
    handle["download_events"] = 0
    return handle


def _resolve_source_ref_v2(
    *,
    source_query_route: bool,
    catalog_only: bool,
    port: WikiCatalogAdapter,
    normalized_request: dict[str, Any],
    request: dict[str, Any],
    company_identity: dict[str, Any],
    source_identity: dict[str, Any],
    deadline: float,
    allow_download: bool,
    stats: dict[str, int],
) -> dict[str, Any]:
    # Recovery only observes indexed state: no local preparation or ensure.
    if source_query_route:
        return _source_query_candidate(
            port=port,
            normalized_request=normalized_request,
            request=request,
            company_identity=company_identity,
            source_identity=source_identity,
            deadline=deadline,
            stats=stats,
            prepare_missing=not catalog_only,
        )

    command = [
        *port.catalog_command(),
        "ensure",
        *_command_arguments(normalized_request),
        "--source-ref-v2",
    ]
    if allow_download:
        if not _has_acquisition_identity(normalized_request):
            raise FilingFetchError(
                "explicit download requires a market-qualified listing or verified issuer link"
            )
        command.extend(port.acquisition_arguments())
    payload = port.run_json_retry(
        command=command,
        action="ensure",
        deadline=deadline,
        stats=stats,
        source_request=normalized_request,
    )

    if payload.get("status") != "gap":
        return _pathless_operation_handle(
            payload,
            operation="ensure",
            request=request,
            company_identity=company_identity,
            source_identity=source_identity,
            stats=stats,
        )

    # V2 emits the exact CWP gap as a pathless result. All versions use
    # one ensure transaction; a producer GAP is never a second download.
    # The request's byte/time/fee ceilings are already on this ensure argv;
    # a gap the producer still reports is returned as the honest gap, never
    # rewritten into a capture that did not happen.
    gap_result = _pathless_operation_gap(payload, operation="ensure")
    stats["downloads"] = 0
    return gap_result


def resolve_filing(
    *,
    request: dict[str, Any],
    company_wiki_root: WikiEndpoint | None = None,
    config_path: Path | None = None,
    allow_download: bool | None = None,
    timeout_seconds: float = 900.0,
    # P5-FF compat no-ops: the old worker pause-around orchestration was
    # retired upstream; these kwargs stay accepted because revenue-forecast
    # reps and older callers still pass them. They no longer probe, pause,
    # resume, or write any pause state.
    pause_worker: bool = True,
    worker_graceful_timeout_seconds: float = 5.0,
    worker_resume_wait_seconds: float = 5.0,
    stats: dict[str, int] | None = None,
    source_ref_v2: bool = False,
    deadline: float | None = None,
    request_context: RequestContext | None = None,
    context_out: dict[str, RequestContext] | None = None,
    catalog_only: bool = False,
) -> dict[str, Any]:
    """Identify an optional company query, then resolve or explicitly ensure a filing.

    The default path calls the read-only ``resolve`` command and reuses an
    existing company-wiki filing. An explicit download intent calls
    ``ensure --allow-download``; company-wiki then routes the download by market
    through its configured adapters/storage layer (CN uses StockInfoDLSimple;
    HK/US use the configured Dayu integration). A ``company_query`` is resolved to one
    verified active security before either source command is constructed.

    The download intent is derived once, in :func:`_download_intent`: a v2
    request declares it as ``filing_intent`` and ``allow_download`` may only
    confirm it, never contradict it; a v1 request keeps the caller's flag.
    The deadline every subprocess shares is :func:`filing_operation_deadline`, the
    smallest of the remaining global deadline, the configured
    ``timeout_seconds`` and the request's own ``acquisition_limits``.

    ``pause_worker`` / ``worker_graceful_timeout_seconds`` /
    ``worker_resume_wait_seconds`` are accepted as inert compatibility
    arguments since the CWP worker route was retired; they no longer spawn
    worker-status/pause/resume subprocesses nor write pause files.

    ``stats`` (optional, mutated in place): ZR-205 reconciliation counters.
    ``stats["calls"]`` counts every real company-wiki subprocess invocation
    (including retries); ``stats["downloads"]`` is the download event count
    from the final resolution envelope (0 unless a download actually
    committed).  Final success and failure both preserve these counts in the
    response envelope (READ-09/READ-10).

    ``request_context`` / ``context_out`` let a composition root resolve the
    deployment config once and hand the same connection to the companion
    stage.  Passing neither keeps the historical per-stage loading behaviour;
    ``context_out["context"]`` receives the snapshot actually used.
    ``catalog_only`` is for the owner recovering a submitted v2 job. It keeps the
    original selection (including latest_as_of) and only queries indexed local
    records. It cannot prove external freshness, initiate a provider, or add
    previously unindexed documents to the catalog.
    """
    stats = _normalize_stats(stats)

    if company_wiki_root is not None and config_path is not None:
        raise ValueError("company_wiki_root cannot be combined with config_path")
    if request_context is not None and (company_wiki_root is not None or config_path is not None):
        raise ValueError("request_context cannot be combined with company_wiki_root/config_path")
    if not isinstance(request, dict):
        raise TypeError("request must be a dict")
    if allow_download is not None and not isinstance(allow_download, bool):
        raise TypeError("allow_download must be boolean")
    if timeout_seconds <= 0 or not math.isfinite(timeout_seconds):
        raise ValueError("timeout_seconds must be positive and finite")
    validate_request(request)
    if catalog_only:
        if not source_ref_v2 or allow_download is True:
            raise ValueError("catalog_only requires a pathless, non-acquiring query")
        allow_download = False
    else:
        allow_download = _download_intent(request, allow_download)
    source_query_route = catalog_only or _use_source_query(source_ref_v2, allow_download, request)
    if request.get("schema_version") == FILING_V2_REQUEST_SCHEMA_VERSION and not source_ref_v2:
        raise FilingFetchError(
            "v2 requests require the pathless SourceRef route",
            code="request_error",
        )
    deadline = filing_operation_deadline({} if catalog_only else request,
                                         deadline=deadline, timeout_seconds=timeout_seconds)
    if request_context is not None:
        root = request_context.connection
    else:
        root = (
            (company_wiki_root if isinstance(company_wiki_root, WikiConnection)
             else _validate_company_wiki_root(company_wiki_root))
            if company_wiki_root is not None
            else catalog.load_company_wiki_root(config_path=config_path)
        )
        request_context = RequestContext(
            config_path or DEFAULT_COMPANY_WIKI_CONFIG, root
        )
    if context_out is not None:
        context_out["context"] = request_context
    port = WikiCatalogAdapter(root)
    command_prefix = port.catalog_command()
    # Every request passes through verified/active identity before source
    # resolution; validate_request guarantees company_query is present.
    company_identity = identify_company(request=request, root=root, deadline=deadline, stats=stats)
    source_market = request.get("source_market") or company_identity["market"]
    source_identity = company_identity
    if source_market != company_identity["market"]:
        source_identity_request = {
            **request, "market": source_market, "exchange": None,
        }
        source_identity_payload = port.run_json_retry(
            command=[
                *command_prefix,
                "identify",
                *_identity_arguments(source_identity_request),
            ],
            action="identify",
            deadline=deadline,
            stats=stats,
        )
        try:
            source_identity = _resolved_source_identity(
                source_identity_payload, market=source_market,
            )
        except FilingFetchError as exc:
            exc.stage = "source_identify"
            raise
        if source_identity["market"] != source_market:
            raise FilingFetchError(
                "company-wiki source identity did not resolve in source_market",
                code="upstream_error", stage="source_identify",
            )
        if not _same_issuer_identity(company_identity, source_identity):
            raise FilingFetchError(
                "company-wiki source identity is not linked to the selected issuer",
                code="identity_error", stage="source_identify",
            )
    normalized_request = {
        key: value
        for key, value in request.items()
        if key not in {
            "company_query", "exchange", "filing_intent", "companion_transcript",
            "source_market",
        }
    }
    normalized_request.update({
        "entity": source_identity["canonical_name"],
        "market": source_market,
    })
    if source_identity.get("security_id") is not None:
        normalized_request["security_id"] = source_identity["security_id"]
    else:
        normalized_request.pop("security_id", None)
    # Recompute the cross-market scope only from company-wiki's verified identity
    # result; request-supplied values cannot widen a listing to an issuer.
    normalized_request.pop("identity_scope", None)
    normalized_request.pop("issuer_link_id", None)
    if source_identity.get("issuer_link_id") is not None:
        normalized_request["issuer_link_id"] = source_identity["issuer_link_id"]
        normalized_request["identity_scope"] = (
            "listing" if source_identity.get("security_id") is not None else "issuer"
        )
    # All explicit v2 requests are handled by one pathless dispatcher.
    mode = str(request.get("mode") or "").strip().lower()
    is_latest = mode == "latest_as_of"
    if source_ref_v2:
        return _resolve_source_ref_v2(
            source_query_route=source_query_route,
            catalog_only=catalog_only,
            port=port,
            normalized_request=normalized_request,
            request=request,
            company_identity=company_identity,
            source_identity=source_identity,
            deadline=deadline,
            allow_download=allow_download,
            stats=stats,
        )

    action = "ensure" if (allow_download or is_latest) else "resolve"
    payload = port.legacy_operation(
        action=action,
        normalized_request=normalized_request,
        deadline=deadline,
        stats=stats,
        allow_download=allow_download,
    )
    if action == "ensure":
        # FC-802: the ensure payload carries the top-level status; GAP is a
        # STRUCTURED result (metadata-only plan), never a not_found error.
        if payload.get("status") == "gap":
            gap_plan = (payload.get("acquisition") or {}).get("gap_plan")
            gap = {
                "status": "gap",
                "gap_plan": gap_plan,
                "resolution": payload.get("resolution"),
            }
            upstream_cause = diagnose_acquisition_failure(
                action, payload.get("acquisition_failure")
            )
            if upstream_cause is not None:
                gap["upstream_cause"] = upstream_cause
            receipt = validated_acquisition_failure(payload.get("acquisition_failure"))
            if receipt is not None:
                gap["acquisition_failure"] = receipt
            return gap
        resolution = payload.get("resolution")
    else:
        resolution = payload
    if not isinstance(resolution, dict):
        raise FilingFetchError(
            "company-wiki resolution is missing", code="upstream_error",
            upstream_cause=diagnose_acquisition_failure(
                action, payload.get("acquisition_failure")
            ),
            acquisition_failure=validated_acquisition_failure(payload.get("acquisition_failure")),
        )
    expected_schema = (
        SUPPORTED_COMPANY_WIKI_CONTRACTS["ensure_schema_version"]
        if allow_download
        else SUPPORTED_COMPANY_WIKI_CONTRACTS["resolve_schema_version"]
    )
    if resolution.get("schema_version") != expected_schema:
        raise FilingFetchError(
            "company-wiki resolution schema_version is unsupported",
            code="upstream_error",
            upstream_cause=source_condition(action, "invalid_producer_schema"),
            acquisition_failure=validated_acquisition_failure(payload.get("acquisition_failure")),
        )
    if resolution.get("status") not in {"reused_exact", "reused_equivalent"}:
        raise FilingFetchError(
            f"source is not reusable: {resolution.get('status')} / {resolution.get('reason')}",
            code="not_found",
            debug_trace=resolution.get("debug_trace"),
            resolution_trace=_resolution_trace(resolution),
            upstream_cause=diagnose_acquisition_failure(
                action, payload.get("acquisition_failure")
            ) or source_condition(action, resolution.get("reason") if resolution.get("reason") == "local_metadata_gap" else "source_not_found"),
            acquisition_failure=validated_acquisition_failure(payload.get("acquisition_failure")),
        )
    handle = _handle_from_resolution(
        resolution,
        request,
        root,
        source_ref_v2=source_ref_v2,
    )
    handle["company_identity"] = (
        _candidate_company_identity(company_identity) if source_ref_v2 else company_identity
    )
    # ZR-205: record the download event count from the final resolution
    # envelope (0 = pure reuse, 1 = committed download) so the final
    # envelope preserves the zero-download / call-count evidence (READ-10).
    _record_download_events(stats, handle)
    return handle
