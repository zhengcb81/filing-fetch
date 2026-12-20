from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import pytest

from filing_fetch.transcripts.transcript_companion import resolve_companion_transcript
import filing_fetch.transcripts.transcript_tool_transport as transcript_tool_transport
from filing_fetch.transcripts.transcript_tool_transport import EarningsTranscriptsTransport
from support import bounded_response

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "et_s0b" / "fmp_v2.fetched.json"
_FIL_REF = {
    "schema_version": "2.0",
    "document_id": "urn:company-wiki:document:sha256:" + "a" * 64,
    "source_id": "urn:company-wiki:source:sha256:" + "a" * 64,
    "content_sha256": "a" * 64,
    "byte_size": 100,
    "mime_type": "application/pdf",
}


@pytest.mark.parametrize("requests_used", [0, 1, 3])
def test_usage_receipt_measures_http_requests_not_tool_processes(requests_used):
    raw = json.dumps({"schema_version": "earnings-retrieval-usage/1", "request_id": "exact",
        "usage_complete": True, "usage": {"requests_used": requests_used,
        "response_bytes_used": 17, "exhausted": None}}).encode()
    assert transcript_tool_transport._provider_usage(raw, "exact") == {
        "provider_requests": requests_used, "provider_response_bytes": 17, "provider_usage_complete": True}


@pytest.mark.parametrize("raw", [b"", b"not-json", json.dumps({
    "schema_version": "earnings-retrieval-usage/1", "request_id": "wrong",
    "usage_complete": True, "usage": {"requests_used": 1, "response_bytes_used": 0}}).encode(),
    json.dumps({"schema_version": "earnings-retrieval-usage/1", "request_id": "exact",
    "usage_complete": True, "usage": {"requests_used": True, "response_bytes_used": 0}}).encode()])
def test_absent_or_invalid_usage_is_unknown_not_an_invented_http_count(raw):
    assert transcript_tool_transport._provider_usage(raw, "exact") == {
        "provider_requests": None, "provider_response_bytes": None, "provider_usage_complete": False}


def test_public_v2_transcript_preserves_actual_usage_and_unknown_state():
    from filing_fetch.transport.ff_v2_envelope import _transcript_result
    usage = {"provider_requests": None, "provider_response_bytes": None, "provider_usage_complete": False}
    result = _transcript_result({"status": "provider_unavailable", "reason": "provider_deadline", **usage})
    assert all(result.get(key) == value for key, value in usage.items())
    assert "provider_requests" in result and "provider_response_bytes" in result


def _request() -> dict[str, Any]:
    return {
        "as_of_date": "2026-09-30",
        "companion_transcript": {
            "intent": "fetch_if_missing",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
            "provider": "fmp",
            "acquisition_limits": {
                "max_bytes": 1_000_000,
                "timeout_seconds": 10,
                "max_cost_usd": "0.00",
            },
        },
    }


def _filing() -> dict[str, Any]:
    return {
        "source_ref": _FIL_REF,
        "company_identity": {
            "canonical_name": "Microsoft Corporation",
            "market": "US",
            "security_id": "MSFT",
            "ticker": "MSFT",
            "exchange": "NASDAQ",
            "verified": True,
            "active": True,
        },
    }


def _completed(command: list[str], *, stdout: bytes = b"", stderr: bytes = b""):
    return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr=stderr)


def test_fmp_tool_result_is_imported_and_verified_through_cwp(tmp_path, monkeypatch) -> None:
    wiki_root = tmp_path / "company-wiki"
    (wiki_root / "config").mkdir(parents=True)
    (wiki_root / "config" / "source_catalog.yaml").write_text("fixture", encoding="utf-8")
    tool = tmp_path / "transcript_tool.py"
    tool.write_text("# fixture path; process is injected", encoding="utf-8")
    producer = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    original = base64.b64decode(producer["provider_payload_base64"], validate=True)
    digest = producer["provider_payload_sha256"]
    ref = {
        "schema_version": "2.0",
        "document_id": f"urn:company-wiki:document:sha256:{digest}",
        "source_id": f"urn:company-wiki:source:sha256:{digest}",
        "content_sha256": digest,
        "byte_size": len(original),
        "mime_type": "application/json",
    }
    request_id = "urn:company-wiki:source-request:sha256:" + "c" * 64
    calls: list[tuple[list[str], bytes]] = []
    et_timeouts: list[float] = []

    def fake_run(command, *, input_bytes=None, timeout_seconds=None, **kwargs):
        calls.append((list(command), input_bytes))
        joined = " ".join(command)
        if "source_query_cli" in joined:
            payload = {
                "schema_version": "2.0",
                "status": "not_found",
                "reason": "no_local_match",
                "request_id": request_id,
                "matches": [],
                "candidates": [],
                "source_read_policy_sha256": "d" * 64,
            }
            return bounded_response(_completed(list(command), stdout=json.dumps(payload).encode()))
        if str(tool) in command:
            et_timeouts.append(timeout_seconds)
            et_request = json.loads(input_bytes.decode("utf-8"))
            # FF-G03: the retired download approval is no longer on the wire.
            assert "download_authorized" not in et_request
            assert et_request["request_id"] == request_id
            assert et_request["provider"] == "fmp"
            assert et_request["exchange"] == "nasdaq"
            assert et_request["fiscal_year"] == 2026
            assert et_request["fiscal_quarter"] == 3
            assert et_request["max_cost_usd"] == "0.00"
            assert "api_key" not in et_request
            result = dict(producer, request_id=et_request["request_id"])
            return bounded_response(_completed(list(command), stdout=json.dumps(result).encode()))
        if "transcript_import_cli" in joined:
            envelope = json.loads(input_bytes.decode("utf-8"))
            assert envelope["schema_version"] == "company-wiki-transcript-import-request/2"
            assert "request_id" not in envelope["source_request"]
            assert envelope["source_request"]["allow_download"] is True
            assert envelope["candidate"]["filing_date"] is None
            assert envelope["candidate"]["language"] is None
            assert envelope["candidate"]["document_kind"] == "investor_call_transcript"
            result = {
                "schema_version": "company-wiki-transcript-import-response/3",
                "status": "imported",
                "canonical_status": "imported_new",
                "source_id": ref["source_id"],
                "content_sha256": digest,
                "provider_payload_sha256": digest,
                "source_ref": ref,
            }
            return bounded_response(_completed(list(command), stdout=json.dumps(result).encode()))
        if "source_reader_cli" in joined:
            receipt = {
                "schema_version": "2.1",
                "status": "ok",
                "document_id": ref["document_id"],
                "source_id": ref["source_id"],
                "content_sha256": digest,
                "byte_size": len(original),
            }
            return bounded_response(_completed(
                list(command),
                stdout=original,
                stderr=json.dumps(receipt).encode(),
            ))
        raise AssertionError(f"unexpected subprocess: {joined}")

    monkeypatch.setattr("filing_fetch.transcripts.transcript_tool_transport._run_bounded_json", fake_run)
    transport = EarningsTranscriptsTransport(
        wiki_root=wiki_root,
        transcript_tool=tool,
        deadline=time.monotonic() + 30,
    )

    result = resolve_companion_transcript(
        request=_request(),
        filing_handle=_filing(),
        transport=transport,
    )

    assert result["status"] == "downloaded", result
    assert result["source_ref"] == ref
    assert result["publication_date"] is None
    assert result["as_of_cutoff_verified"] is False
    assert result["provider_calls"] == 1
    assert [
        name
        for command, _ in calls
        for name in ("source_query_cli", "transcript_import_cli", "source_reader_cli")
        if name in " ".join(command)
    ] == [
        "source_query_cli",
        "transcript_import_cli",
        # FF-G01: the import is the last owner read; no second ``open``.
    ]
    et_command = next(command for command, _ in calls if str(tool) in command)
    assert "--include-source-payload" in et_command
    assert "--allow-download" not in et_command
    assert et_timeouts == [13.0]  # 10s provider cap plus bounded ET cleanup grace




def test_unknown_publication_lookup_suppresses_second_provider_call(tmp_path, monkeypatch) -> None:
    wiki_root = tmp_path / "company-wiki"
    (wiki_root / "config").mkdir(parents=True)
    (wiki_root / "config" / "source_catalog.yaml").write_text("fixture", encoding="utf-8")
    tool = tmp_path / "transcript_tool.py"
    tool.write_text("# fixture path; process is injected", encoding="utf-8")
    raw = b"unknown publication raw"
    digest = hashlib.sha256(raw).hexdigest()
    ref = {
        "schema_version": "2.0",
        "document_id": f"urn:company-wiki:document:sha256:{digest}",
        "source_id": f"urn:company-wiki:source:sha256:{digest}",
        "content_sha256": digest,
        "byte_size": len(raw),
        "mime_type": "application/json",
    }
    calls: list[list[str]] = []

    def fake_run(command, *, input_bytes=None, timeout_seconds=None, **kwargs):
        calls.append(list(command))
        joined = " ".join(command)
        if "source_reader_cli" in joined:
            receipt = {
                "status": "ok",
                "document_id": ref["document_id"],
                "source_id": ref["source_id"],
                "content_sha256": digest,
                "byte_size": len(raw),
                "manifest": {"provider": "fmp", "published_date": None},
            }
            return bounded_response(_completed(list(command), stdout=raw, stderr=json.dumps(receipt).encode()))
        payload = {
            "schema_version": "2.0",
            "status": "unknown_publication",
            "reason": "publication_date_unknown",
            "request_id": "urn:company-wiki:source-request:sha256:" + "c" * 64,
            "matches": [ref],
            "candidates": [
                {
                    "source_ref": ref,
                    "published_date": None,
                    "document_kind": "investor_call_transcript",
                    "fiscal_year": 2026,
                    "fiscal_period": "Q3",
                    "provider": "fmp",
                    "market": "US",
                    "security_id": "MSFT",
                }
            ],
            "source_read_policy_sha256": "d" * 64,
        }
        return bounded_response(_completed(list(command), stdout=json.dumps(payload).encode()))

    monkeypatch.setattr("filing_fetch.transcripts.transcript_tool_transport._run_bounded_json", fake_run)
    transport = EarningsTranscriptsTransport(
        wiki_root=wiki_root,
        transcript_tool=tool,
        deadline=time.monotonic() + 30,
    )

    result = resolve_companion_transcript(
        request=_request(),
        filing_handle=_filing(),
        transport=transport,
    )

    assert result["status"] == "unknown_publication", result
    assert result["source_ref"] == ref
    assert result["as_of_cutoff_verified"] is False
    assert result["provider_calls"] == 0
    # FF-G01: the local query is the whole reuse evidence; no second read.
    assert len(calls) == 1
    assert "source_query_cli" in " ".join(calls[0])


def test_et_request_timeout_keeps_the_explicit_owner_allocation(tmp_path, monkeypatch) -> None:
    tool = tmp_path / "transcript_tool.py"
    tool.write_text("# fixture path; process is injected", encoding="utf-8")
    seen: list[tuple[dict[str, Any], float]] = []

    def fake_run(command, *, input_bytes=None, timeout_seconds=None, **kwargs):
        seen.append((json.loads(input_bytes.decode("utf-8")), timeout_seconds))
        return bounded_response(_completed(
            list(command),
            stdout=json.dumps({
                "status": "deadline_exceeded",
                "error_code": "provider_deadline",
            }).encode(),
        ))

    monkeypatch.setattr("filing_fetch.transcripts.transcript_tool_transport._run_bounded_json", fake_run)
    transport = EarningsTranscriptsTransport(
        wiki_root=tmp_path,
        transcript_tool=tool,
        deadline=time.monotonic() + 120,
    )
    transport._et_result(
        request={
            "request_id": "test-request",
            "security_id": "MSFT",
            "exchange": "NASDAQ",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
            "as_of_date": "2026-09-30",
        },
        limits={"timeout_seconds": 90, "max_bytes": 1_000_000, "max_cost_usd": "1.00"},
    )

    assert seen[0][0]["timeout_seconds"] == 90
    assert seen[0][1] == 93.0

def test_creationflags_handles_a_missing_windows_constant(monkeypatch) -> None:
    monkeypatch.setattr(transcript_tool_transport, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(transcript_tool_transport, "subprocess", SimpleNamespace())

    assert EarningsTranscriptsTransport._creationflags() == 0



@pytest.mark.parametrize("diagnostic,reason", [
    ("call_after_as_of", "call_after_as_of"),
    ("publication_after_as_of", "publication_after_as_of"),
    (None, "exact_transcript_missing"),
])
@pytest.mark.parametrize("usage_complete", [True, False])
def test_not_found_transcript_stops_before_import_and_survives_public_envelope(
    tmp_path, monkeypatch, diagnostic, reason, usage_complete,
):
    from filing_fetch.transport.ff_v2_envelope import _transcript_result

    tool = tmp_path / "transcript_tool.py"
    tool.write_text("# synthetic supplier receipt only", encoding="utf-8")
    request_id = "urn:company-wiki:source-request:sha256:" + "c" * 64
    commands = []
    def run(command, *, input_bytes=None, **kwargs):
        commands.append(command)
        if "source_query_cli" in " ".join(command):
            payload = {"schema_version": "2.0", "status": "not_found", "reason": "no_local_match",
                       "request_id": request_id, "matches": [], "candidates": [],
                       "source_read_policy_sha256": "d" * 64}
            return json.dumps(payload).encode(), b"", 0
        assert str(tool) in command, "not_found must never import or open a source"
        request = json.loads(input_bytes)
        payload = {"schema_version": "earnings-transcript-result/2", "request_id": request["request_id"],
                   "provider": "fmp", "status": "not_found", "fiscal_period": "2026-Q3",
                   "candidate_count": 0}
        if diagnostic is not None:
            payload["error_code"] = diagnostic
        receipt = {"schema_version": "earnings-retrieval-usage/1", "request_id": request_id,
                   "usage_complete": True, "usage": {"requests_used": 1, "response_bytes_used": 512}}
        return json.dumps(payload).encode(), json.dumps(receipt).encode() if usage_complete else b"", 0
    monkeypatch.setattr(transcript_tool_transport, "_run_bounded_json", run)
    transport = EarningsTranscriptsTransport(wiki_root=tmp_path, transcript_tool=tool,
                                            deadline=time.monotonic() + 30)
    monkeypatch.setattr(transport, "_et_environment", lambda _provider: ({}, None))
    result = resolve_companion_transcript(request=_request(), filing_handle=_filing(), transport=transport)
    public = _transcript_result(result)
    assert public["status"] == "not_found"
    assert public["reason"] == reason
    assert public["retryable"] is False
    assert public["provider_calls"] == 1
    assert public["provider_usage_complete"] is usage_complete
    assert public["provider_requests"] == (1 if usage_complete else None)
    assert public["provider_response_bytes"] == (512 if usage_complete else None)
    assert public["provider_started"] is (True if usage_complete else None)
    assert "source_ref" not in public
    assert len(commands) == 2
    assert sum(str(tool) in command for command in commands) == 1
    assert transport.company_wiki_calls == 1
