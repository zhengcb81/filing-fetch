"""Identity of verified source references and scheduled roster members."""

from __future__ import annotations

from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.refresh.ff_refresh_contracts import stable_key
from filing_fetch.transport.ff_source_ref import validate_source_ref


def source_reference(value: Any) -> dict | None:
    if value is None:
        return None
    try:
        return validate_source_ref(value)
    except FilingFetchError:
        return None


def source_reference_key(ref: dict) -> str:
    return stable_key([ref[name] for name in ("document_id", "source_id", "content_sha256")])


def member_scope(identity: dict) -> tuple[str, str]:
    return identity["entity_id"], identity["listing_id"]
