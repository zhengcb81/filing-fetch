"""Compatibility for the published filing-fetch 1.x and 2.x contracts."""

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.adapters.legacy_filing_handle import validate_handle
from filing_fetch.domain.filing_protocol import (
    COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
    COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
    CONFIG_TOKEN_RE,
    CWP_TRANSCRIPT_DOCUMENT_KIND,
    FILING_REQUEST_SCHEMA_VERSION,
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    FILING_V2_RESPONSE_SCHEMA_VERSION,
    LEGACY_REQUEST_SCHEMA_VERSIONS,
    REQUEST_MODES,
    SKILL_VERSION,
    SUPPORTED_COMPANY_WIKI_CONTRACTS,
    SUPPORTED_COMPANY_WIKI_IDENTITY_SCHEMA_VERSIONS,
    require_text,
    validate_iso_date,
)
from filing_fetch.domain.filing_request import (
    validate_acquisition_limits,
    validate_companion_request,
    validate_request,
)
from filing_fetch.domain.filing_resolution import (
    RESOLUTION_ENVELOPE_BUNDLE_STATUSES,
    RESOLUTION_ENVELOPE_OUTCOMES,
    RESOLUTION_ENVELOPE_PROMPT_INJECTION_STATUSES,
    RESOLUTION_ENVELOPE_SCHEMA_VERSION,
    validate_handle_metadata,
    validate_resolution_envelope,
)


__all__ = [
    "COMPANY_WIKI_CONFIG_SCHEMA_VERSION",
    "COMPANY_WIKI_IDENTITY_SCHEMA_VERSION",
    "CONFIG_TOKEN_RE",
    "CWP_TRANSCRIPT_DOCUMENT_KIND",
    "FILING_REQUEST_SCHEMA_VERSION",
    "FILING_RESPONSE_SCHEMA_VERSION",
    "FILING_V2_REQUEST_SCHEMA_VERSION",
    "FILING_V2_RESPONSE_SCHEMA_VERSION",
    "FilingFetchError",
    "LEGACY_REQUEST_SCHEMA_VERSIONS",
    "REQUEST_MODES",
    "RESOLUTION_ENVELOPE_BUNDLE_STATUSES",
    "RESOLUTION_ENVELOPE_OUTCOMES",
    "RESOLUTION_ENVELOPE_PROMPT_INJECTION_STATUSES",
    "RESOLUTION_ENVELOPE_SCHEMA_VERSION",
    "SKILL_VERSION",
    "SUPPORTED_COMPANY_WIKI_CONTRACTS",
    "SUPPORTED_COMPANY_WIKI_IDENTITY_SCHEMA_VERSIONS",
    "require_text",
    "validate_acquisition_limits",
    "validate_companion_request",
    "validate_handle",
    "validate_handle_metadata",
    "validate_iso_date",
    "validate_request",
    "validate_resolution_envelope",
]
