"""Filing contracts and application layers.

The package root exposes pure values only. Use the composition module for
configured operations or the published fetch_filing module for the historical
Python and file CLI entrypoints.
"""

from ff_errors import FilingFetchError
from filing_contracts import (
    COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
    COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    SUPPORTED_COMPANY_WIKI_CONTRACTS,
    require_text,
    validate_handle,
    validate_handle_metadata,
    validate_request,
    validate_resolution_envelope,
)
from filing_fetch.usecases.catalog_port import CatalogPort


__all__ = [
    "COMPANY_WIKI_CONFIG_SCHEMA_VERSION",
    "COMPANY_WIKI_IDENTITY_SCHEMA_VERSION",
    "FILING_RESPONSE_SCHEMA_VERSION",
    "FILING_V2_REQUEST_SCHEMA_VERSION",
    "SUPPORTED_COMPANY_WIKI_CONTRACTS",
    "CatalogPort",
    "FilingFetchError",
    "require_text",
    "validate_handle",
    "validate_handle_metadata",
    "validate_request",
    "validate_resolution_envelope",
]
