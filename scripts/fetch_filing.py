"""On-demand company filing fetcher (market-routed, reuse-first).

This is a thin client over company-wiki's acquisition engine. It identifies a
company, then resolves (reuses) an existing filing in company-wiki, or delegates
a missing-source download according to the task's acquisition intent and limits.
Existing company/session authorization carries forward without another
per-document permission receipt. company-wiki routes by market:
configured market providers (CN uses StockInfoDLSimple/cninfo; HK/US use the
configured Dayu integration). CWP stores originals and immutable provenance
through its storage layer; consuming calculation engines never locate a
provider output directory or import a downloader.

The use case lives in the ``filing_fetch`` package next to this file:
domain rules, the typed company-wiki CatalogPort and its bounded transport,
reuse-first orchestration, and the public CLI composition. This file keeps
the published file CLI and the historical Python API by static forwarding:
every name below is the package's own object, so behavior and contracts stay
single-sourced. Code that patches an internal seam addresses the module that
defines it (``filing_fetch.adapters.transport`` for the process transport,
``filing_fetch._clock`` for the clock).

Run directly:

    echo '{"schema_version":"2.0","company_query":"AMD","document_kind":"annual_report","fiscal_year":2025,"as_of_date":"2026-07-18","filing_intent":"reuse_only"}' \\
      | python scripts/fetch_filing.py [--allow-download] [--config PATH] [--request-file PATH]
"""

from __future__ import annotations

from filing_fetch._host import SKILL_ROOT as SKILL_ROOT

from filing_contracts import (  # noqa: F401
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
    COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
    SUPPORTED_COMPANY_WIKI_CONTRACTS,
    validate_handle,
    validate_handle_metadata,
    validate_request,
    validate_resolution_envelope,
    require_text,
)

# The shared bounded process layer both JSON runners call; stdout/stderr are
# bounded DURING read at MAX_JSON_OUTPUT_BYTES, all subprocesses share one
# request deadline, and each call reaps the process tree it created.
import ff_process_transport  # noqa: F401
from ff_company_wiki_connection import (  # noqa: F401
    WikiConnection,
    WikiEndpoint,
    acquisition_arguments,
    command_for,
    connection_cwd,
    connection_environment,
)
from ff_local_preparation_observation import (  # noqa: F401
    local_preparation_observation as _local_preparation_observation,
)
from ff_pathless_payload import contains_physical_field as _contains_physical_field  # noqa: F401
from ff_run_input import read_request_bytes  # noqa: F401
from ff_runtime_feedback import OwnerArgumentParser, cli_exit, cli_failure, observed_cli  # noqa: F401
from ff_runtime_log import redact_text  # noqa: F401
from ff_source_candidate import (  # noqa: F401
    CANDIDATE_DETAIL_FIELDS as _CANDIDATE_DETAIL_FIELDS,
    CANDIDATE_DETAIL_LIMIT as _CANDIDATE_DETAIL_LIMIT,
    COMPANY_IDENTITY_FIELDS as _COMPANY_IDENTITY_FIELDS,
    project_source_candidate_fields,
    validate_source_candidate,
)
from ff_source_failure import decode_failure, invalid_result, source_request_id, validate_query_failure  # noqa: F401

# R6-FF-CAUSE: the single stderr parse + closed-vocabulary diagnostics shared
# by classification and the optional upstream_cause envelope field.
import ff_provider_cause  # noqa: F401
import ff_short_feedback  # noqa: F401

from ff_configuration import load_connection_root  # noqa: F401
from ff_errors import FilingFetchError  # noqa: F401
from ff_request_context import RequestContext  # noqa: F401
from filing_fetch._host import DEFAULT_COMPANY_WIKI_CONFIG  # noqa: F401
from filing_fetch.adapters.catalog import (  # noqa: F401
    _run_legacy_filing_command,
    _run_source_query,
    _validate_company_wiki_root,
    load_company_wiki_root,
)
from filing_fetch.adapters.legacy_resolution import _handle_from_resolution  # noqa: F401
from filing_fetch.cli.short_filing import main  # noqa: F401
from filing_fetch.composition import identify_company, resolve_filing  # noqa: F401
from filing_fetch.domain.deadlines import filing_operation_deadline  # noqa: F401
from filing_fetch.domain.identity import (  # noqa: F401
    _candidate_company_identity,
    _resolved_company_identity,
    _resolved_source_identity,
    _same_issuer_identity,
)
from filing_fetch.domain.operations import (  # noqa: F401
    _SOURCE_OPERATION_VERSION,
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
from filing_fetch.domain.resolutions import _resolution_trace, _source_candidate  # noqa: F401
from filing_fetch.domain.stats import _normalize_stats, _record_download_events  # noqa: F401
from filing_fetch.usecases.catalog_port import CatalogPort  # noqa: F401
from filing_fetch.usecases.complete import _resolve_v2_companion, complete_filing_v2  # noqa: F401
from filing_fetch.usecases.resolve import _resolve_source_ref_v2, _source_query_candidate  # noqa: F401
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
    _classify_wiki_error,
    _run_bounded_json,
    _run_company_wiki_json,
    _run_company_wiki_json_retry,
)
from filing_fetch.domain.operations import (  # noqa: F401
    _OPERATION_CANDIDATE_EXCLUSION_REASONS,
    _OPERATION_CANDIDATE_PUBLICATION_STATUSES,
    _OPERATION_CANDIDATE_STATUSES,
    _OPERATION_REASON_RE,
    _SOURCE_OPERATION_FIELDS,
    _SOURCE_OPERATION_STATUSES,
    _URN_RE,
)



__all__ = [
    "COMPANY_WIKI_CONFIG_SCHEMA_VERSION",
    "COMPANY_WIKI_IDENTITY_SCHEMA_VERSION",
    "DEFAULT_COMPANY_WIKI_CONFIG",
    "FilingFetchError",
    "load_company_wiki_root",
    "main",
    "resolve_filing",
]


if __name__ == "__main__":
    raise SystemExit(cli_exit(main))
