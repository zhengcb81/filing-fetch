"""The optional FF request for an owner-verified FMP transcript view."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_source_ref import validate_source_ref

_PROJECTION_ID = re.compile(r"urn:company-wiki:transcript-view:sha256:[0-9a-f]{64}")
_RECORD_KEY = re.compile(r"fmp-record/1:[0-9a-f]{64}")
_VIEW_FIELDS = {"projection_id": _PROJECTION_ID, "record_key": _RECORD_KEY}


def valid_view_coordinate(name: str, value: object) -> bool:
    return isinstance(value, str) and _VIEW_FIELDS[name].fullmatch(value) is not None


@dataclass(frozen=True)
class TranscriptViewRequest:
    projection_id: str | None
    record_key: str | None

    @classmethod
    def from_option(cls, option: dict[str, Any]) -> TranscriptViewRequest | None:
        if "transcript_view" not in option:
            return None
        value = option["transcript_view"]
        if (
            option.get("provider") != "fmp"
            or not isinstance(value, dict) or not value
            or any(key not in _VIEW_FIELDS or not valid_view_coordinate(key, item)
                   for key, item in value.items())
        ):
            raise FilingFetchError(
                "transcript_view requires provider=fmp and a projection_id or record_key",
                code="request_error",
            )
        return cls(value.get("projection_id"), value.get("record_key"))


def verified_view(
    value: Any, *, wanted: TranscriptViewRequest, listing: dict[str, Any], year: int,
    quarter: int, as_of_date: str, expected_parent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Project the owned result into a compact path-free handle without opening raw bytes."""
    if (
        not isinstance(value, dict) or value.get("schema_version") != "fmp-transcript-view/2"
        or value.get("listing") != listing or value.get("fiscal_year") != year
        or value.get("fiscal_quarter") != quarter
        or value.get("publication_date") is not None or value.get("as_of_cutoff_verified") is not False
    ):
        raise ValueError("transcript view scope differs")
    projection_id = value.get("projection_id")
    record = value.get("record")
    if (
        not valid_view_coordinate("projection_id", projection_id)
        or wanted.projection_id is not None and wanted.projection_id != projection_id
        or not isinstance(record, dict)
        or not valid_view_coordinate("record_key", record.get("key"))
        or wanted.record_key is not None and wanted.record_key != record["key"]
    ):
        raise ValueError("transcript view selection differs")
    pointer = record.get("pointer")
    call_date = record.get("call_date")
    if (
        not isinstance(pointer, str) or re.fullmatch(r"/(?:0|[1-9][0-9]*)/content", pointer) is None
        or not isinstance(call_date, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", call_date) is None
        or call_date > as_of_date
    ):
        raise ValueError("transcript view locator or date differs")
    ref = validate_source_ref(value.get("source_ref"))
    if (expected_parent is not None and ref != expected_parent) or ref["mime_type"] != "application/json":
        raise ValueError("transcript view parent is outside the requested listing and period")
    return {
        "status": "found", "provider": "fmp", "source_ref": ref,
        "selected_view": {
            "schema_version": "ff-transcript-view-ref/1", "projection_id": projection_id,
            "record_key": record["key"], "record_pointer": pointer,
        },
        "call_date": call_date, "publication_date": None, "as_of_cutoff_verified": False,
    }
