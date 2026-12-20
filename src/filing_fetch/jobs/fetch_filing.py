"""Published filing CLI and compatibility for the supported Python entrypoints.

The CLI uses the same entry point as the installed wheel. Python callers can
still use the named operations and wire types below. Their implementations
live with the owning application, protocol, or adapter.
"""

from __future__ import annotations


if __name__ == "__main__":
    from filing_fetch.transport.ff_runtime_feedback import cli_exit
    from filing_fetch.cli.short_filing import main as _cli_main

    raise SystemExit(cli_exit(_cli_main))
else:
    from filing_fetch.transport.ff_company_wiki_connection import (
        WikiConnection as WikiConnection,
        WikiEndpoint as WikiEndpoint,
        acquisition_arguments as acquisition_arguments,
        command_for as command_for,
        connection_cwd as connection_cwd,
        connection_environment as connection_environment,
    )
    from filing_fetch.transport.ff_configuration import load_connection_root as load_connection_root
    from filing_fetch.transport.ff_errors import FilingFetchError
    from filing_fetch.transport.ff_request_context import RequestContext as RequestContext
    from filing_fetch.jobs.ff_source_candidate import validate_source_candidate as validate_source_candidate
    from filing_fetch.transport.filing_contracts import (
        COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
        COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
        FILING_RESPONSE_SCHEMA_VERSION as FILING_RESPONSE_SCHEMA_VERSION,
        FILING_V2_REQUEST_SCHEMA_VERSION as FILING_V2_REQUEST_SCHEMA_VERSION,
        SUPPORTED_COMPANY_WIKI_CONTRACTS as SUPPORTED_COMPANY_WIKI_CONTRACTS,
        require_text as require_text,
        validate_handle as validate_handle,
        validate_handle_metadata as validate_handle_metadata,
        validate_request as validate_request,
        validate_resolution_envelope as validate_resolution_envelope,
    )
    from filing_fetch.host import DEFAULT_COMPANY_WIKI_CONFIG, SKILL_ROOT as SKILL_ROOT
    from filing_fetch.adapters.catalog import load_company_wiki_root
    from filing_fetch.adapters.transport import (
        CATALOG_LOCKED_BACKOFF_JITTER as CATALOG_LOCKED_BACKOFF_JITTER,
        CATALOG_LOCKED_BACKOFF_MAX_SECONDS as CATALOG_LOCKED_BACKOFF_MAX_SECONDS,
        CATALOG_LOCKED_BACKOFF_MULTIPLIER as CATALOG_LOCKED_BACKOFF_MULTIPLIER,
        CATALOG_LOCKED_BACKOFF_SECONDS as CATALOG_LOCKED_BACKOFF_SECONDS,
    )
    from filing_fetch.cli.short_filing import main
    from filing_fetch.composition import (
        complete_filing_v2 as complete_filing_v2,
        identify_company as identify_company,
        resolve_filing,
    )
    from filing_fetch.domain.deadlines import filing_operation_deadline as filing_operation_deadline
    from filing_fetch.usecases.catalog_port import CatalogPort as CatalogPort

    __all__ = [
        "COMPANY_WIKI_CONFIG_SCHEMA_VERSION",
        "COMPANY_WIKI_IDENTITY_SCHEMA_VERSION",
        "DEFAULT_COMPANY_WIKI_CONFIG",
        "FilingFetchError",
        "load_company_wiki_root",
        "main",
        "resolve_filing",
    ]
