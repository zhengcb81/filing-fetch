"""FG-03 & FG-05 tests: latest_as_of reuse without limits, decoupled companion reuse,
provider_entitlement_required local-first hint, and standalone scripts/fetch_transcript.py.
"""

from __future__ import annotations

from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest

from filing_fetch.adapters import catalog_wire
from filing_fetch.cli import short_filing
from filing_fetch.domain.deadlines import filing_operation_deadline
from filing_fetch.domain.filing_request import validate_request
from filing_fetch.domain.operations import interpret_pathless_operation
from filing_fetch.jobs import ff_job_contracts, ff_job_spend_contract
from filing_fetch.transcripts import fetch_transcript as fetch_transcript_cli
from filing_fetch.transcripts import ff_transcript_entrypoint
from filing_fetch.transcripts.transcript_companion import (
    TRANSCRIPT_QUERY_SCHEMA_VERSION,
    provider_unavailable_hint,
    resolve_companion_transcript,
    validate_transcript_query_request,
)
from filing_fetch.transport import ff_request_diagnostic_contract, ff_short_feedback, ff_v2_envelope
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.usecases.complete import complete_with_transcript


SKILL_ROOT = Path(__file__).resolve().parents[1]

IDENTITY: dict[str, Any] = {
    "canonical_name": "Sample Corp.",
    "market": "US",
    "security_id": "SMPL",
    "ticker": "SMPL",
    "exchange": "NYSE",
    "verified": True,
    "active": True,
}

TXT_REF: dict[str, Any] = {
    "schema_version": "2.0",
    "document_id": "urn:company-wiki:document:sha256:" + "b" * 64,
    "source_id": "urn:company-wiki:source:sha256:" + "b" * 64,
    "content_sha256": "b" * 64,
    "byte_size": 512,
    "mime_type": "text/plain",
}


class _FakeTranscriptTransport:
    def __init__(
        self,
        *,
        existing: dict[str, Any] | None = None,
        acquired: dict[str, Any] | None = None,
        calls: int = 1,
    ) -> None:
        self.existing = existing
        self.acquired = acquired or {"status": "downloaded", "source_ref": TXT_REF}
        self.company_wiki_calls = calls
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def lookup_exact(self, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(("lookup", kwargs))
        return self.existing

    def acquire_exact(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("acquire", kwargs))
        return self.acquired


# ---------------------------------------------------------------------------
# FG-03: latest_as_of + reuse_only without acquisition_limits
# ---------------------------------------------------------------------------


def test_fg03_latest_reuse_without_limits_passes_all_downstream_consumers() -> None:
    req = {
        "schema_version": "2.0",
        "company_query": "SMPL",
        "market": "US",
        "document_kind": "annual_report",
        "mode": "latest_as_of",
        "as_of_date": "2026-12-28",
        "filing_intent": "reuse_only",
    }
    assert "latest_reuse_requires_acquisition_limits" not in (
        ff_request_diagnostic_contract.REQUEST_DIAGNOSTIC_PATHS
    )
    validate_request(req)
    assert filing_operation_deadline(req, timeout_seconds=30.0) > 0
    argv = catalog_wire.source_arguments(
        {
            "entity": "Sample Corp.",
            "market": "US",
            "security_id": "SMPL",
            "document_kind": "annual_report",
            "mode": "latest_as_of",
            "as_of_date": "2026-12-28",
        },
        include_limits=True,
    )
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "latest_as_of"
    assert "--max-download-bytes" not in argv
    assert "--max-download-seconds" not in argv
    assert "--max-download-cost-usd" not in argv

    # Spend contract and durable job submission accept latest_as_of + reuse_only without limits.
    body = ff_job_contracts.validate_submit_body({
        "schema_version": "ff-job/1",
        "command_id": "cmd-fg03",
        "kind": "filing.acquire",
        "idempotency_key": "fg03-latest-reuse",
        "request": req,
    })
    assert body["request"]["mode"] == "latest_as_of"
    assert ff_job_spend_contract.job_intent("filing.acquire", req) == "reuse_only"
    assert ff_job_spend_contract.declared_free_source({"kind": "filing.acquire", "request": req}) is False

    # Short feedback projection never crashes when acquisition_limits is absent.
    rows = ff_short_feedback.observation_rows(
        output={
            "schema_version": "2.0",
            "status": "gap",
            "filing": {"status": "gap", "reason": "metadata_only_gap_plan", "download_events": 0},
            "transcript": {"status": "not_applicable", "reason": "filing_not_capture_ready", "retryable": False},
            "calls": 2,
            "downloads": 0,
        },
        stats={"calls": 2, "downloads": 0},
        request=req,
        allow_download=False,
        identity={
            "schema_version": "feedback-observation/1",
            "owner": "filing-fetch",
            "run_id": "r1",
            "attempt_id": "1",
            "step_id": "short-filing/1",
            "evidence_ref": "ff-short/1/" + "a" * 32,
        },
    )
    assert rows and rows[0]["actual"] == "gap"


# ---------------------------------------------------------------------------
# FG-05: decoupled reuse_only companion on non-fatal filing outcomes
# ---------------------------------------------------------------------------


def test_fg05_gap_filing_preserves_verified_identity_and_resolves_reuse_only_companion() -> None:
    payload = {
        "operation_schema_version": "1.0",
        "operation": "ensure",
        "status": "gap",
        "request_id": "urn:req:fg05-gap",
        "outcome": "gap",
        "download_events": 0,
        "gap_plan": {
            "schema_version": "1.0",
            "request_id": "urn:req:fg05-gap",
            "gap_hash": "c" * 64,
        },
    }
    gap_handle = interpret_pathless_operation(
        payload,
        operation="ensure",
        request={"mode": "latest_as_of", "as_of_date": "2026-12-28"},
        company_identity=IDENTITY,
    )
    assert gap_handle["company_identity"] == IDENTITY

    req = {
        "schema_version": "2.0",
        "company_query": "SMPL",
        "market": "US",
        "document_kind": "annual_report",
        "mode": "latest_as_of",
        "as_of_date": "2026-12-28",
        "filing_intent": "reuse_only",
        "companion_transcript": {
            "intent": "reuse_only",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
        },
    }
    transport = _FakeTranscriptTransport(
        existing={"status": "found", "source_ref": TXT_REF, "provider": "fmp", "provider_calls": 0}
    )
    stats = {"calls": 2, "downloads": 0}
    envelope = complete_with_transcript(
        request=req,
        handle=gap_handle,
        stats=stats,
        open_transcript=lambda: transport,
    )
    assert envelope["status"] == "gap"
    assert envelope["filing"]["status"] == "gap"
    assert envelope["transcript"]["status"] == "reused"
    assert envelope["transcript"]["source_ref"] == TXT_REF
    assert envelope["transcript"]["provider_requests"] == 0
    assert [op for op, _ in transport.calls] == ["lookup"]
    assert stats["calls"] == 3


def test_fg05_gap_filing_with_fetch_companion_keeps_not_applicable() -> None:
    req = {
        "schema_version": "2.0",
        "company_query": "SMPL",
        "market": "US",
        "document_kind": "annual_report",
        "mode": "latest_as_of",
        "as_of_date": "2026-12-28",
        "filing_intent": "reuse_only",
        "companion_transcript": {
            "intent": "fetch_if_missing",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
            "acquisition_limits": {"max_bytes": 1_000_000, "timeout_seconds": 10, "max_cost_usd": "0.00"},
        },
    }
    gap_handle = {
        "status": "gap",
        "gap_plan": {"gap_hash": "c" * 64},
        "resolution": {"reason": "metadata_only_gap_plan"},
        "company_identity": IDENTITY,
    }
    envelope = complete_with_transcript(
        request=req,
        handle=gap_handle,
        stats={"calls": 2, "downloads": 0},
        open_transcript=lambda: pytest.fail("fetch_if_missing companion must not run on filing gap"),
    )
    assert envelope["transcript"] == {
        "status": "not_applicable",
        "reason": "filing_not_capture_ready",
        "retryable": False,
    }


def test_fg05_not_found_filing_still_resolves_reuse_only_companion_when_identity_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = {
        "schema_version": "2.0",
        "company_query": "SMPL",
        "market": "US",
        "document_kind": "annual_report",
        "mode": "exact",
        "fiscal_year": 2026,
        "as_of_date": "2026-12-28",
        "filing_intent": "reuse_only",
        "companion_transcript": {
            "intent": "reuse_only",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
        },
    }

    def fail_not_found(**kwargs: Any) -> dict[str, Any]:
        raise FilingFetchError(
            "no local filing",
            code="not_found",
            company_identity=IDENTITY,
        )

    def reuse_companion(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["company_identity"] == IDENTITY
        kwargs["stats"]["calls"] += 1
        return {
            "status": "reused",
            "retryable": False,
            "source_ref": TXT_REF,
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
            "provider": "fmp",
            "provider_started": False,
            "provider_requests": 0,
            "provider_response_bytes": 0,
            "provider_usage_complete": True,
        }

    monkeypatch.setattr(short_filing, "resolve_prepared_filing", fail_not_found)
    monkeypatch.setattr(short_filing, "complete_companion_reuse_v2", reuse_companion)
    stdin = StringIO(json.dumps(req))
    stdout = StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    rc = short_filing.main([])
    assert rc == 2
    payload = json.loads(stdout.getvalue())
    assert payload["status"] == "not_found"
    assert payload["transcript"]["status"] == "reused"
    assert payload["transcript"]["source_ref"] == TXT_REF
    assert payload["calls"] == 1


# ---------------------------------------------------------------------------
# FG-05: clear, non-leaky hint on provider_entitlement_required
# ---------------------------------------------------------------------------


def test_fg05_provider_entitlement_required_carries_local_first_non_leaky_hint() -> None:
    req = {
        "as_of_date": "2026-12-28",
        "companion_transcript": {
            "intent": "fetch_if_missing",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
            "provider": "fmp",
            "acquisition_limits": {"max_bytes": 1_000_000, "timeout_seconds": 10, "max_cost_usd": "0.00"},
        },
    }
    transport = _FakeTranscriptTransport(
        existing=None,
        acquired={
            "status": "provider_unavailable",
            "reason": "provider_entitlement_required",
            "retryable": False,
            "provider_calls": 1,
            "provider_requests": 1,
            "provider_response_bytes": 128,
            "provider_usage_complete": True,
            "provider_started": True,
        },
    )
    result = resolve_companion_transcript(
        request=req,
        filing_handle={"company_identity": IDENTITY, "source_ref": None},
        transport=transport,
    )
    assert result["status"] == "provider_unavailable"
    assert result["reason"] == "provider_entitlement_required"
    assert result["retryable"] is False
    assert "hint" in result
    assert result["hint"] == provider_unavailable_hint("provider_entitlement_required")
    assert "Local company-wiki catalog was checked first" in result["hint"]
    assert "entitlement" in result["hint"]
    assert "not_available" in result["hint"]
    assert "FMP_API_KEY" not in result["hint"]
    assert "\\" not in result["hint"] and "://" not in result["hint"]

    # Hint survives public v2 envelope serialization too.
    public = ff_v2_envelope._transcript_result(result)
    assert public["hint"] == result["hint"]


# ---------------------------------------------------------------------------
# FG-05: standalone fetch_company_transcript helper & scripts/fetch_transcript.py
# ---------------------------------------------------------------------------


def test_fg05_validate_transcript_query_defaults_to_reuse_only_without_limits() -> None:
    normalized = validate_transcript_query_request({
        "company_query": "SPGI",
        "market": "US",
        "fiscal_year": 2026,
        "fiscal_quarter": 3,
        "as_of_date": "2026-12-28",
    })
    assert normalized["schema_version"] == TRANSCRIPT_QUERY_SCHEMA_VERSION
    assert normalized["intent"] == "reuse_only"
    assert "acquisition_limits" not in normalized

    with pytest.raises(FilingFetchError) as err:
        validate_transcript_query_request({
            "company_query": "SPGI",
            "market": "US",
            "fiscal_year": 2026,
            "fiscal_quarter": 3,
            "as_of_date": "2026-12-28",
            "intent": "fetch_if_missing",
        })
    assert err.value.code == "request_error"


def test_fg05_fetch_company_transcript_local_reuse_hit_and_miss(tmp_path: Path) -> None:
    wiki_root = tmp_path / "company-wiki"
    (wiki_root / "config").mkdir(parents=True)
    (wiki_root / "config" / "source_catalog.yaml").write_text("fixture", encoding="utf-8")

    # 1. Local hit -> reused with $0 and zero external provider calls.
    hit_transport = _FakeTranscriptTransport(
        existing={"status": "found", "source_ref": TXT_REF, "provider": "fmp", "provider_calls": 0}
    )
    with (
        patch("filing_fetch.composition.identify_company", return_value=IDENTITY),
        patch(
            "filing_fetch.transcripts.transcript_tool_transport.EarningsTranscriptsTransport",
            return_value=hit_transport,
        ),
    ):
        envelope = ff_transcript_entrypoint.fetch_company_transcript(
            {
                "company_query": "SMPL",
                "market": "US",
                "fiscal_year": 2026,
                "fiscal_quarter": 3,
                "as_of_date": "2026-12-28",
            },
            company_wiki_root=wiki_root,
        )
    assert envelope["schema_version"] == "ff-transcript-response/1"
    assert envelope["status"] == "reused"
    assert envelope["intent"] == "reuse_only"
    assert envelope["source_ref"] == TXT_REF
    assert envelope["company_identity"]["security_id"] == "SMPL"
    assert envelope["transcript"]["provider_requests"] == 0
    assert envelope["downloads"] == 0
    assert [op for op, _ in hit_transport.calls] == ["lookup"]

    # 2. Local miss with reuse_only -> not_found, zero external calls.
    miss_transport = _FakeTranscriptTransport(existing=None)
    with (
        patch("filing_fetch.composition.identify_company", return_value=IDENTITY),
        patch(
            "filing_fetch.transcripts.transcript_tool_transport.EarningsTranscriptsTransport",
            return_value=miss_transport,
        ),
    ):
        miss = ff_transcript_entrypoint.fetch_company_transcript(
            {
                "company_query": "SMPL",
                "market": "US",
                "fiscal_year": 2026,
                "fiscal_quarter": 3,
                "as_of_date": "2026-12-28",
            },
            company_wiki_root=wiki_root,
        )
    assert miss["status"] == "not_found"
    assert miss["reason"] == "exact_transcript_missing"
    assert miss["transcript"]["provider_started"] is False
    assert miss["downloads"] == 0
    assert [op for op, _ in miss_transport.calls] == ["lookup"]

    # 3. Local miss with fetch_if_missing + provider_entitlement_required -> clear hint.
    ent_transport = _FakeTranscriptTransport(
        existing=None,
        acquired={
            "status": "provider_unavailable",
            "reason": "provider_entitlement_required",
            "retryable": False,
            "provider_calls": 1,
            "provider_requests": 1,
            "provider_response_bytes": 64,
            "provider_usage_complete": True,
            "provider_started": True,
        },
    )
    with (
        patch("filing_fetch.composition.identify_company", return_value=IDENTITY),
        patch(
            "filing_fetch.transcripts.transcript_tool_transport.EarningsTranscriptsTransport",
            return_value=ent_transport,
        ),
    ):
        unavail = ff_transcript_entrypoint.fetch_company_transcript(
            {
                "company_query": "SMPL",
                "market": "US",
                "fiscal_year": 2026,
                "fiscal_quarter": 3,
                "as_of_date": "2026-12-28",
                "intent": "fetch_if_missing",
                "provider": "fmp",
                "acquisition_limits": {
                    "max_bytes": 1_000_000,
                    "timeout_seconds": 10,
                    "max_cost_usd": "0.00",
                },
            },
            company_wiki_root=wiki_root,
        )
    assert unavail["status"] == "provider_unavailable"
    assert unavail["reason"] == "provider_entitlement_required"
    assert "Local company-wiki catalog was checked first" in unavail["hint"]
    assert "not_available" in unavail["hint"]
    assert [op for op, _ in ent_transport.calls] == ["lookup", "acquire"]


def test_fg05_cli_supports_flags_stdin_and_request_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def fake_fetch(req: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        seen.append(dict(req))
        return {
            "schema_version": "ff-transcript-response/1",
            "status": "not_found",
            "reason": "exact_transcript_missing",
            "company_identity": {"canonical_name": "Sample Corp.", "market": "US", "security_id": "SMPL"},
            "request_period": {
                "fiscal_year": req["fiscal_year"],
                "fiscal_quarter": req["fiscal_quarter"],
                "as_of_date": req["as_of_date"],
            },
            "intent": req.get("intent", "reuse_only"),
            "transcript": {
                "status": "not_found",
                "reason": "exact_transcript_missing",
                "retryable": False,
                "provider_started": False,
                "provider_requests": 0,
                "provider_response_bytes": 0,
                "provider_usage_complete": True,
            },
            "calls": 2,
            "downloads": 0,
        }

    monkeypatch.setattr(fetch_transcript_cli, "fetch_company_transcript", fake_fetch)

    # 1. CLI flags
    out1 = StringIO()
    monkeypatch.setattr(sys, "stdout", out1)
    rc1 = fetch_transcript_cli.main([
        "--company-query", "SMPL",
        "--market", "US",
        "--fiscal-year", "2026",
        "--fiscal-quarter", "3",
        "--as-of-date", "2026-12-28",
    ])
    assert rc1 == 0
    assert json.loads(out1.getvalue())["status"] == "not_found"
    assert seen[-1]["intent"] == "reuse_only"

    # 2. JSON stdin
    out2 = StringIO()
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps({
        "company_query": "SMPL",
        "market": "US",
        "fiscal_year": 2026,
        "fiscal_quarter": 3,
        "as_of_date": "2026-12-28",
    })))
    monkeypatch.setattr(sys, "stdout", out2)
    rc2 = fetch_transcript_cli.main([])
    assert rc2 == 0
    assert json.loads(out2.getvalue())["status"] == "not_found"

    # 3. --request-file
    req_file = tmp_path / "req.json"
    req_file.write_text(json.dumps({
        "company_query": "SMPL",
        "market": "US",
        "fiscal_year": 2026,
        "fiscal_quarter": 3,
        "as_of_date": "2026-12-28",
    }), encoding="utf-8")
    out3 = StringIO()
    monkeypatch.setattr(sys, "stdout", out3)
    rc3 = fetch_transcript_cli.main(["--request-file", str(req_file)])
    assert rc3 == 0
    assert json.loads(out3.getvalue())["status"] == "not_found"


def test_fg05_script_shim_help_and_invalid_json_exit_codes() -> None:
    script = SKILL_ROOT / "scripts" / "fetch_transcript.py"
    help_proc = subprocess.run(
        [sys.executable, "-B", str(script), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "usage:" in help_proc.stdout

    bad_proc = subprocess.run(
        [sys.executable, "-B", str(script)],
        input="{",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert bad_proc.returncode == 2
    payload = json.loads(bad_proc.stdout)
    assert payload["schema_version"] == "ff-transcript-response/1"
    assert payload["status"] == "request_error"
