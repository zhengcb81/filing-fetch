"""filing-fetch: the layered filing lookup and missing-handling use case.

Public API (unchanged by the layering):
    resolve_filing, complete_filing_v2, identify_company,
    filing_operation_deadline, load_company_wiki_root, main,
    FilingFetchError, DEFAULT_COMPANY_WIKI_CONFIG.

Layer map: ``domain`` = pure request and state interpretation (zero I/O);
``adapters`` = the typed CWP CatalogPort and its bounded process transport;
``usecases`` = reuse-first orchestration with explicit miss handling;
``cli`` = the published short-filing composition. The compatibility names
keep every consumer of the pre-layering ``scripts/fetch_filing.py`` module
importing the same objects; an internal seam is patched in the module that
defines it (``filing_fetch.adapters.transport``, ``filing_fetch._clock``).
"""

from filing_fetch import _clock  # noqa: F401  (the clock seam)
from filing_fetch._host import DEFAULT_COMPANY_WIKI_CONFIG, SKILL_ROOT  # noqa: F401

import ff_process_transport  # noqa: F401
from ff_configuration import load_connection_root  # noqa: F401
from ff_errors import FilingFetchError  # noqa: F401
from ff_request_context import RequestContext  # noqa: F401
from filing_contracts import (  # noqa: F401  re-export
    COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
    COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    SUPPORTED_COMPANY_WIKI_CONTRACTS,
    validate_handle,
    validate_handle_metadata,
    validate_request,
    validate_resolution_envelope,
    require_text,
)

from filing_fetch.adapters.catalog import (  # noqa: F401
    CatalogPort,
    WikiCatalogAdapter,
    _run_legacy_filing_command,
    _run_source_query,
    _validate_company_wiki_root,
    load_company_wiki_root,
)
from filing_fetch.adapters.transport import (  # noqa: F401
    CATALOG_LOCKED_BACKOFF_JITTER,
    CATALOG_LOCKED_BACKOFF_MAX_SECONDS,
    CATALOG_LOCKED_BACKOFF_MULTIPLIER,
    CATALOG_LOCKED_BACKOFF_SECONDS,
    _CATALOG_RETRY_CODES,
    _ProcessChildFailed,
    _ProcessChildStartFailed,
    _ProcessChildTimeout,
    _ProcessOutputLimitExceeded,
    _raise_operation_business_failure,
    _run_bounded_json,
    _classify_wiki_error,
    _run_company_wiki_json,
    _run_company_wiki_json_retry,
)
from filing_fetch.cli.short_filing import main  # noqa: F401
from filing_fetch.domain.deadlines import filing_operation_deadline  # noqa: F401
from filing_fetch.domain.identity import (  # noqa: F401
    _candidate_company_identity,
    _resolved_company_identity,
    _resolved_source_identity,
    _same_issuer_identity,
)
from filing_fetch.domain.operations import (  # noqa: F401
    _OPERATION_CANDIDATE_EXCLUSION_REASONS,
    _OPERATION_CANDIDATE_PUBLICATION_STATUSES,
    _OPERATION_CANDIDATE_STATUSES,
    _OPERATION_REASON_RE,
    _SOURCE_OPERATION_FIELDS,
    _SOURCE_OPERATION_STATUSES,
    _SOURCE_OPERATION_VERSION,
    _URN_RE,
    _local_preparation_observation_from_operation,
    _pathless_operation_gap,
    _pathless_operation_handle,
    _validated_operation,
    _validated_operation_candidates,
)
from filing_fetch.domain.requests import (  # noqa: F401
    _QUERY_REQUEST_FIELDS,
    _command_arguments,
    _download_intent,
    _has_acquisition_identity,
    _identity_arguments,
    _limit_arguments,
    _source_query_request,
    _use_source_query,
)
from filing_fetch.adapters.legacy_resolution import _handle_from_resolution  # noqa: F401
from filing_fetch.domain.resolutions import (  # noqa: F401
    _resolution_trace,
    _source_candidate,
)
from filing_fetch.domain.stats import (  # noqa: F401
    _normalize_stats,
    _record_download_events,
)
from filing_fetch.usecases.complete import (  # noqa: F401
    _resolve_v2_companion,
    complete_filing_v2,
)
from filing_fetch.usecases.resolve import (  # noqa: F401
    _resolve_source_ref_v2,
    _source_query_candidate,
)
from filing_fetch.composition import identify_company, resolve_filing  # noqa: F401

__all__ = [
    "CATALOG_LOCKED_BACKOFF_JITTER",
    "CATALOG_LOCKED_BACKOFF_MAX_SECONDS",
    "CATALOG_LOCKED_BACKOFF_MULTIPLIER",
    "CATALOG_LOCKED_BACKOFF_SECONDS",
    "COMPANY_WIKI_CONFIG_SCHEMA_VERSION",
    "COMPANY_WIKI_IDENTITY_SCHEMA_VERSION",
    "DEFAULT_COMPANY_WIKI_CONFIG",
    "FILING_RESPONSE_SCHEMA_VERSION",
    "FILING_V2_REQUEST_SCHEMA_VERSION",
    "SUPPORTED_COMPANY_WIKI_CONTRACTS",
    "SKILL_ROOT",
    "CatalogPort",
    "FilingFetchError",
    "RequestContext",
    "WikiCatalogAdapter",
    "_CATALOG_RETRY_CODES",
    "_OPERATION_CANDIDATE_EXCLUSION_REASONS",
    "_OPERATION_CANDIDATE_PUBLICATION_STATUSES",
    "_OPERATION_CANDIDATE_STATUSES",
    "_OPERATION_REASON_RE",
    "_ProcessChildFailed",
    "_ProcessChildStartFailed",
    "_ProcessChildTimeout",
    "_ProcessOutputLimitExceeded",
    "_QUERY_REQUEST_FIELDS",
    "_SOURCE_OPERATION_FIELDS",
    "_SOURCE_OPERATION_STATUSES",
    "_SOURCE_OPERATION_VERSION",
    "_URN_RE",
    "_candidate_company_identity",
    "_classify_wiki_error",
    "_clock",
    "_command_arguments",
    "_download_intent",
    "_handle_from_resolution",
    "_has_acquisition_identity",
    "_identity_arguments",
    "_limit_arguments",
    "_local_preparation_observation_from_operation",
    "_normalize_stats",
    "_pathless_operation_gap",
    "_pathless_operation_handle",
    "_raise_operation_business_failure",
    "_record_download_events",
    "_resolve_source_ref_v2",
    "_resolve_v2_companion",
    "_resolution_trace",
    "_resolved_company_identity",
    "_resolved_source_identity",
    "_run_bounded_json",
    "_run_company_wiki_json",
    "_run_company_wiki_json_retry",
    "_run_legacy_filing_command",
    "_run_source_query",
    "_same_issuer_identity",
    "_source_candidate",
    "_source_query_candidate",
    "_source_query_request",
    "_use_source_query",
    "_validate_company_wiki_root",
    "_validated_operation",
    "_validated_operation_candidates",
    "complete_filing_v2",
    "filing_operation_deadline",
    "identify_company",
    "load_company_wiki_root",
    "load_connection_root",
    "main",
    "resolve_filing",
    "validate_handle",
    "validate_handle_metadata",
    "validate_request",
    "validate_resolution_envelope",
    "require_text",
]
