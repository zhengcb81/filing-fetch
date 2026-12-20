"""Filing contracts and application layers.

Importing the package initializes contracts and protocols. The existing
runtime API names remain available through their own configured owners.
"""

from importlib import import_module
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import (
    COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
    COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    SUPPORTED_COMPANY_WIKI_CONTRACTS,
    require_text,
)
from filing_fetch.domain.catalog_retry import (
    CATALOG_LOCKED_BACKOFF_JITTER,
    CATALOG_LOCKED_BACKOFF_MAX_SECONDS,
    CATALOG_LOCKED_BACKOFF_MULTIPLIER,
    CATALOG_LOCKED_BACKOFF_SECONDS,
)
from filing_fetch.domain.filing_request import validate_request
from filing_fetch.domain.filing_resolution import validate_handle_metadata, validate_resolution_envelope
from filing_fetch.usecases.catalog_port import CatalogPort



_RUNTIME_API = {
    "DEFAULT_COMPANY_WIKI_CONFIG": "filing_fetch.host",
    "SKILL_ROOT": "filing_fetch.host",
    "FilingFetchReadClient": "filing_fetch.public_read",
    "RequestContext": "filing_fetch.transport.ff_request_context",
    "WikiCatalogAdapter": "filing_fetch.adapters.catalog",
    "complete_filing_v2": "filing_fetch.composition",
    "identify_company": "filing_fetch.composition",
    "load_company_wiki_root": "filing_fetch.adapters.catalog",
    "load_connection_root": "filing_fetch.transport.ff_configuration",
    "filing_operation_deadline": "filing_fetch.domain.deadlines",
    "main": "filing_fetch.cli.short_filing",
    "resolve_filing": "filing_fetch.composition",
    "validate_handle": "filing_fetch.adapters.legacy_filing_handle",
}


def __getattr__(name: str) -> Any:
    """Load the original owner only on an explicit request for its public API."""
    owner = _RUNTIME_API.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(owner), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | _RUNTIME_API.keys())

__all__ = [
    "CATALOG_LOCKED_BACKOFF_JITTER",
    "CATALOG_LOCKED_BACKOFF_MAX_SECONDS",
    "CATALOG_LOCKED_BACKOFF_MULTIPLIER",
    "CATALOG_LOCKED_BACKOFF_SECONDS",
    *_RUNTIME_API,
    "COMPANY_WIKI_CONFIG_SCHEMA_VERSION",
    "COMPANY_WIKI_IDENTITY_SCHEMA_VERSION",
    "FILING_RESPONSE_SCHEMA_VERSION",
    "FILING_V2_REQUEST_SCHEMA_VERSION",
    "SUPPORTED_COMPANY_WIKI_CONTRACTS",
    "CatalogPort",
    "FilingFetchError",
    "require_text",
    "validate_handle_metadata",
    "validate_request",
    "validate_resolution_envelope",
]
