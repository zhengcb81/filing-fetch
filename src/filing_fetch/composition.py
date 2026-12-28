"""Wire the stable Python filing entry points to a configured catalog."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from filing_fetch.transport.ff_company_wiki_connection import WikiConnection, WikiEndpoint
from filing_fetch.transport.ff_configuration import expand_config_path, validate_company_wiki_root
from filing_fetch.transport.ff_owner_paths import OWNER_ROOT
from filing_fetch.transport.ff_request_context import RequestContext
from filing_fetch.transcripts.transcript_tool_transport import EarningsTranscriptsTransport
from filing_fetch.host import DEFAULT_COMPANY_WIKI_CONFIG
from filing_fetch.adapters import catalog
from filing_fetch.adapters.catalog import WikiCatalogAdapter
from filing_fetch.domain.settings import COMPANY_WIKI_ROOT_ENV, FFSettings
from filing_fetch.domain.stats import normalize_stats
from filing_fetch.usecases.complete import (
    complete_with_transcript,
    resolve_companion_reuse_for_identity,
)
from filing_fetch.usecases.resolve import (
    FilingExecution,
    identify_with_catalog,
    prepare_filing_execution,
    resolve_filing_with_catalog,
)


def _resolve_settings_wiki_root(root_path: Path) -> Path:
    raw_root = str(root_path)
    if "${" in raw_root:
        return expand_config_path(
            raw_root,
            field=COMPANY_WIKI_ROOT_ENV,
            skill_root=OWNER_ROOT,
            absolute=True,
        )
    return root_path


def _open_transcript_transport(
    *,
    config_path: Path | None,
    deadline: float,
    request_context: RequestContext | None = None,
    settings: FFSettings | None = None,
) -> EarningsTranscriptsTransport:
    if request_context is not None:
        root = request_context.connection
        launch_config = request_context.config_path
    elif config_path is None and settings is not None and settings.company_wiki_root is not None:
        root = validate_company_wiki_root(_resolve_settings_wiki_root(settings.company_wiki_root))
        launch_config = DEFAULT_COMPANY_WIKI_CONFIG
    else:
        root = catalog.load_company_wiki_root(config_path=config_path)
        launch_config = config_path or DEFAULT_COMPANY_WIKI_CONFIG
    if settings is not None and settings.transcript_tool is not None:
        return EarningsTranscriptsTransport(
            wiki_root=root,
            transcript_tool=settings.transcript_tool,
            config_path=launch_config,
            deadline=deadline,
        )
    return EarningsTranscriptsTransport(
        wiki_root=root,
        config_path=launch_config,
        deadline=deadline,
    )


def complete_filing_v2(
    *,
    request: dict[str, Any],
    handle: dict[str, Any],
    config_path: Path | None,
    deadline: float,
    stats: dict[str, int],
    request_context: RequestContext | None = None,
    settings: FFSettings | None = None,
) -> dict[str, Any]:
    """Keep the published v2 entry on the filing's selected owner and deadline."""
    def open_transcript() -> EarningsTranscriptsTransport:
        return _open_transcript_transport(
            config_path=config_path,
            deadline=deadline,
            request_context=request_context,
            settings=settings,
        )

    return complete_with_transcript(
        request=request, handle=handle, stats=stats, open_transcript=open_transcript,
    )


def complete_companion_reuse_v2(
    *,
    request: dict[str, Any],
    company_identity: dict[str, Any],
    config_path: Path | None,
    deadline: float,
    stats: dict[str, int],
    request_context: RequestContext | None = None,
    settings: FFSettings | None = None,
) -> dict[str, Any]:
    """Resolve a requested reuse_only companion on a non-fatal filing outcome."""
    def open_transcript() -> EarningsTranscriptsTransport:
        return _open_transcript_transport(
            config_path=config_path,
            deadline=deadline,
            request_context=request_context,
            settings=settings,
        )

    return resolve_companion_reuse_for_identity(
        request=request,
        company_identity=company_identity,
        stats=stats,
        open_transcript=open_transcript,
    )


def identify_company(
    *, request: dict[str, Any], root: WikiEndpoint, deadline: float,
    stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Resolve the requested listing against the supplied catalog deployment."""
    return identify_with_catalog(request=request, port=WikiCatalogAdapter(root), deadline=deadline, stats=stats)


def resolve_filing(
    *,
    request: dict[str, Any],
    company_wiki_root: WikiEndpoint | None = None,
    config_path: Path | None = None,
    allow_download: bool | None = None,
    timeout_seconds: float | None = None,
    stats: dict[str, int] | None = None,
    source_ref_v2: bool = False,
    deadline: float | None = None,
    request_context: RequestContext | None = None,
    context_out: dict[str, RequestContext] | None = None,
    catalog_only: bool = False,
    settings: FFSettings | None = None,
) -> dict[str, Any]:
    """Identify an optional company query, then resolve or explicitly ensure a filing.

    The default path calls the read-only ``resolve`` command and reuses an
    existing company-wiki filing. An explicit download intent calls
    ``ensure --allow-download``; company-wiki then routes the download by market
    through its configured adapters/storage layer (CN uses StockInfoDLSimple;
    HK/US use the configured Dayu integration). A ``company_query`` is resolved to one
    verified active security before either source command is constructed.

    The download intent is derived once, in :func:`download_intent`: a v2
    request declares it as ``filing_intent`` and ``allow_download`` may only
    confirm it, never contradict it; a v1 request keeps the caller's flag.
    The deadline every subprocess shares is :func:`filing_operation_deadline`, the
    smallest of the remaining global deadline, the configured
    ``timeout_seconds`` and the request's own ``acquisition_limits``.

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
    stats = normalize_stats(stats)

    if company_wiki_root is not None and config_path is not None:
        raise ValueError("company_wiki_root cannot be combined with config_path")
    if request_context is not None and (company_wiki_root is not None or config_path is not None):
        raise ValueError("request_context cannot be combined with company_wiki_root/config_path")
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    effective_wiki_root: WikiEndpoint | None = company_wiki_root
    if (
        effective_wiki_root is None
        and config_path is None
        and request_context is None
        and effective_settings.company_wiki_root is not None
    ):
        effective_wiki_root = _resolve_settings_wiki_root(effective_settings.company_wiki_root)
    effective_timeout = (
        effective_settings.filing_timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    execution = prepare_filing_execution(
        request, allow_download=allow_download, timeout_seconds=effective_timeout,
        source_ref_v2=source_ref_v2, deadline=deadline, catalog_only=catalog_only,
        settings=effective_settings,
    )
    return resolve_prepared_filing(
        request=request, execution=execution, stats=stats, company_wiki_root=effective_wiki_root,
        config_path=config_path, request_context=request_context, context_out=context_out,
    )


def resolve_prepared_filing(
    *,
    request: dict[str, Any],
    execution: FilingExecution,
    stats: dict[str, int],
    company_wiki_root: WikiEndpoint | None = None,
    config_path: Path | None = None,
    request_context: RequestContext | None = None,
    context_out: dict[str, RequestContext] | None = None,
) -> dict[str, Any]:
    """Compose the catalog around the request and its already prepared execution."""
    if request_context is not None:
        root = request_context.connection
    else:
        root = (
            (company_wiki_root if isinstance(company_wiki_root, WikiConnection)
             else validate_company_wiki_root(company_wiki_root))
            if company_wiki_root is not None
            else catalog.load_company_wiki_root(config_path=config_path)
        )
        request_context = RequestContext(
            config_path or DEFAULT_COMPANY_WIKI_CONFIG, root
        )
    if context_out is not None:
        context_out["context"] = request_context
    return resolve_filing_with_catalog(
        request=request, port=WikiCatalogAdapter(root), execution=execution, stats=stats,
    )
