"""Shared filing wire versions, field vocabulary and primitive validation."""

from __future__ import annotations

from datetime import date
import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError


SKILL_VERSION = "1.2.0"
FILING_REQUEST_SCHEMA_VERSION = "1.2"
FILING_RESPONSE_SCHEMA_VERSION = "1.1"
FILING_V2_REQUEST_SCHEMA_VERSION = "2.0"
FILING_V2_RESPONSE_SCHEMA_VERSION = "2.0"
COMPANY_WIKI_CONFIG_SCHEMA_VERSION = "1.0"
COMPANY_WIKI_IDENTITY_SCHEMA_VERSION = "1.1"
SUPPORTED_COMPANY_WIKI_IDENTITY_SCHEMA_VERSIONS = frozenset({"1.0", "1.1"})
# WU-4.1: explicit request mode. "exact" requires fiscal_year (a null year
# used to silently mean "latest", producing AMBIGUOUS instead of a gap);
# "latest_as_of" derives the latest period from as_of_date + document_kind
# and forbids an explicit fiscal_year.
REQUEST_MODES = frozenset({"exact", "latest_as_of"})
LEGACY_REQUEST_SCHEMA_VERSIONS = frozenset({"1.1"})

CONFIG_TOKEN_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")

SUPPORTED_COMPANY_WIKI_CONTRACTS = {
    "resolve_schema_version": "1.0",
    "ensure_schema_version": "1.0",
    "identity_schema_version": COMPANY_WIKI_IDENTITY_SCHEMA_VERSION,
    "supported_identity_schema_versions": SUPPORTED_COMPANY_WIKI_IDENTITY_SCHEMA_VERSIONS,
    "config_schema_version": COMPANY_WIKI_CONFIG_SCHEMA_VERSION,
}

CWP_TRANSCRIPT_DOCUMENT_KIND = "investor_call_transcript"


def require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise FilingFetchError(f"{field_name} must be non-empty trimmed text", code="request_error")
    return value


def validate_iso_date(value: object, field: str, *, code: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise FilingFetchError(f"{field} must use YYYY-MM-DD format", code=code)
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise FilingFetchError(f"{field} must be a valid YYYY-MM-DD date", code=code) from exc
    return value
