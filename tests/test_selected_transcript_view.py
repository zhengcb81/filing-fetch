"""G08 tests at the FF owner request and cold locator boundary."""

from __future__ import annotations

from pathlib import Path
import time
from unittest.mock import Mock

from filing_fetch.transport.ff_company_wiki_connection import WikiConnection
from filing_fetch.jobs.ff_job_contracts import build_result_view
from filing_fetch.transcripts.ff_run_input import replay_input
from filing_fetch.domain.filing_request import validate_companion_request
from filing_fetch.transcripts.transcript_companion import resolve_standalone_transcript, validate_standalone_transcript_request
from filing_fetch.transcripts.transcript_tool_transport import EarningsTranscriptsTransport


RECORD_KEY = "fmp-record/1:" + "a" * 64
PROJECTION_ID = "urn:company-wiki:transcript-view:sha256:" + "b" * 64
SOURCE_REF = {
    "schema_version": "2.0",
    "document_id": "urn:company-wiki:document:sha256:" + "c" * 64,
    "source_id": "urn:company-wiki:source:sha256:" + "c" * 64,
    "content_sha256": "c" * 64,
    "byte_size": 600,
    "mime_type": "application/json",
}


def request(view=None, *, acquire=False):
    result = {
        "schema_version": "ff-transcript-request/1",
        "identity": {"ticker": "SAMPLE", "listing_id": "us:sample", "entity_id": "sample", "market": "US"},
        "fiscal_year": 2026,
        "fiscal_quarter": 2,
        "as_of_date": "2026-10-20",
        "provider": "fmp",
        "intent": "fetch_if_missing" if acquire else "reuse_only",
    }
    if view is not None:
        result["transcript_view"] = view
    if acquire:
        result["acquisition_limits"] = {"max_bytes": 900_000, "timeout_seconds": 20, "max_cost_usd": "0.00"}
    return result


IDENTITY = {"canonical_name": "Sample issuer", "market": "US", "security_id": "SAMPLE",
            "ticker": "SAMPLE", "exchange": "NASDAQ", "active": True, "verified": True}


def run(transport, value):
    validate_standalone_transcript_request(value)
    return resolve_standalone_transcript(value, IDENTITY, transport)


def test_additive_selection_is_valid_and_frozen_without_changing_legacy():
    legacy = request()
    validate_standalone_transcript_request(legacy)
    selected = request({"record_key": RECORD_KEY}, acquire=True)
    validate_standalone_transcript_request(selected)
    option = {key: value for key, value in selected.items()
              if key not in {"schema_version", "as_of_date", "identity"}}
    validate_companion_request(option)
    replay = replay_input({"companion_transcript": option}, request_file=None)
    assert replay["request"]["companion_transcript"]["transcript_view"] == selected["transcript_view"]


def test_pinned_view_precedes_provider_and_binds_existing_listing(tmp_path: Path):
    connection = WikiConnection(tmp_path, {"transcript_view_read": ("read-view",)})
    transport = EarningsTranscriptsTransport(wiki_root=connection, deadline=time.monotonic() + 90)
    transport._et_result = Mock(side_effect=AssertionError("cold read dispatched acquisition"))
    transport._query = Mock(side_effect=AssertionError("known view consulted the legacy catalog"))
    view = {
        "projection_id": PROJECTION_ID,
        "schema_version": "fmp-transcript-view/2",
        "listing": {"entity": "Sample issuer", "security_id": "SAMPLE", "market": "US",
                    "exchange": "NASDAQ", "provider": "fmp"},
        "source_ref": SOURCE_REF, "ticker": "SAMPLE", "fiscal_year": 2026, "fiscal_quarter": 2,
        "record": {"key": RECORD_KEY, "pointer": "/1/content", "call_date": "2026-08-10"},
        "publication_date": None, "as_of_cutoff_verified": False,
    }
    transport._run_json = Mock(return_value=({"schema_version": "company-wiki-transcript-view-read/1",
                                               "status": "read", "views": [{"view": view, "text_utf8": "NOT IN FF"}]}, 0))
    answer = run(transport, request({"projection_id": PROJECTION_ID, "record_key": RECORD_KEY}, acquire=True))
    assert answer["status"] == "reused"
    assert answer["selected_view"]["projection_id"] == PROJECTION_ID
    assert answer["selected_view"]["record_key"] == RECORD_KEY
    assert answer["as_of_cutoff_verified"] is False
    assert answer["provider_requests"] == 0
    assert "NOT IN FF" not in str(answer)
    assert build_result_view("transcript.acquire", answer, {"calls": 2})["selected_view"] == answer["selected_view"]
    transport._et_result.assert_not_called()

    view["listing"]["market"] = "HK"
    rejected = run(transport, request({"projection_id": PROJECTION_ID}, acquire=True))
    assert rejected["status"] == "upstream_error"
    assert rejected["provider_requests"] == 0
    view["listing"]["market"] = "US"
    view["schema_version"] = "fmp-transcript-view/1"
    old = run(transport, request({"projection_id": PROJECTION_ID}, acquire=True))
    assert old["status"] == "upstream_error"
    assert old["reason"] == "transcript_view_listing_unverified"
    assert old["provider_requests"] == 0
    transport._query.assert_not_called()
    transport._et_result.assert_not_called()


def test_missing_capability_fails_before_any_et_or_credentials(tmp_path):
    transport = EarningsTranscriptsTransport(wiki_root=tmp_path, deadline=time.monotonic() + 90)
    transport._et_result = Mock(side_effect=AssertionError("old host dispatched acquisition"))
    for selected in ({"projection_id": PROJECTION_ID}, {"record_key": RECORD_KEY}):
        result = run(transport, request(selected, acquire=True))
        assert result["status"] == "contract_pending"
        assert result["provider_requests"] == 0
    transport._et_result.assert_not_called()


def test_legacy_request_never_passes_selected_option(tmp_path: Path):
    transport = EarningsTranscriptsTransport(wiki_root=tmp_path, deadline=time.monotonic() + 90)
    transport.lookup_exact = Mock(return_value=SOURCE_REF)
    assert run(transport, request())["status"] == "reused"
    assert "transcript_view" not in transport.lookup_exact.call_args.kwargs
