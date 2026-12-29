"""G8 sweep FF residual gates (FF-G03..FF-G08): positive + KEEP counter-examples.

Each test names the gate it proves. The KEEP cases (FF-G09..G11) are the
counter-examples that must keep failing closed after the relaxations: paid
re-dispatch protection, the required fields of a SourceRef, and a public HTTP
origin that is not a trusted network.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

_FF_JOB_CLI = SKILL_ROOT / "scripts" / "ff_job.py"

import filing_fetch.jobs.fetch_filing as fetch_filing  # noqa: E402
from filing_fetch.transcripts.ff_et_process import TranscriptProcess  # noqa: E402
from filing_fetch.jobs.ff_job_contracts import (  # noqa: E402
    FFJobError,
    build_job_view,
    declared_free_source,
    retry_eligible,
    validate_submit_body,
)
from filing_fetch.jobs.ff_job_runner import act  # noqa: E402
from filing_fetch.jobs.ff_job_store import JobStore  # noqa: E402
from filing_fetch.transport.ff_persistence import acquire_file_lock  # noqa: E402
from filing_fetch.transport.ff_process_transport import ChildTimeout, configured_cap  # noqa: E402
from filing_fetch.refresh.ff_refresh_deployment import load_deployment, trusted_origin  # noqa: E402
from filing_fetch.transport.ff_source_ref import validate_source_ref  # noqa: E402
from filing_fetch.transport.filing_contracts import FilingFetchError  # noqa: E402
from filing_fetch.domain.filing_request import (  # noqa: E402
    validate_acquisition_limits,
    validate_request,
)
from support import bounded_side_effect  # noqa: E402
from test_source_ref_v2_db_query import (  # noqa: E402
    _candidate,
    _completed,
    _identity,
    _query,
    _ref,
    _v2_request,
    _wiki,
)
from filing_fetch.transcripts.transcript_reuse_selection import select_local_outcome  # noqa: E402

_FILING_REQUEST = {
    "schema_version": "2.0",
    "company_query": "SoftBank Group Corp.",
    "document_kind": "annual_report",
    "fiscal_year": 2025,
    "as_of_date": "2026-07-18",
    "filing_intent": "reuse_only",
    "mode": "exact",
}
_LIMITS = {"max_bytes": 1_000_000, "timeout_seconds": 60, "max_cost_usd": "0"}
_ET_REQUEST = {
    "request_id": "urn:request:1",
    "security_id": "MSFT",
    "exchange": "NASDAQ",
    "fiscal_year": 2026,
    "fiscal_quarter": 3,
    "as_of_date": "2026-10-09",
}


def _store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "jobs")


def _submit(store: JobStore, request: dict, *, key: str = "k-1") -> dict:
    record, _ = store.create_job(
        {"kind": "filing.acquire", "idempotency_key": key, "request": request},
        command_id="cmd-1",
    )
    return record


def _historical_record(**overrides: object) -> dict:
    record = {
        "schema_version": "ff-job/1",
        "owner_job_id": "ffjob-0123456789ab",
        "command_id": "cmd-1",
        "kind": "filing.acquire",
        "idempotency_key": "k-1",
        "request": dict(_FILING_REQUEST),
        "intent": "reuse_only",
        "status": "succeeded",
        "status_known": True,
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:01Z",
        "started_at": "2026-12-01T00:00:00Z",
        "attempts": 0,
        "execution_count": 1,
        "cost": {
            "value": "0.00",
            "currency": "USD",
            "unit": "USD",
            "scale": None,
            "period_start": None,
            "period_end": None,
            "period_kind": None,
            "fiscal_year": None,
            "basis": "engine_zero_evidence",
            "scenario": None,
            "actual_or_forecast": "actual",
            "analysis_subject_id": None,
            "caller_extension": "kept",
        },
        "cost_state": "known",
        "error": {
            "code": "upstream_error",
            "message": "historical failure",
            "owner": "filing-fetch",
            "retryable": False,
            "next_actions": ["retry_then_reconcile"],
            "correlation_id": "ffjob-0123456789ab",
            "owner_extension": {"detail": "kept"},
        },
        "result": {"kind": "filing.acquire", "status": "reused_existing",
                   "source_ref": _extended_ref()},
    }
    record.update(overrides)
    return record


def _extended_ref() -> dict:
    return {
        "schema_version": "2.0",
        "document_id": "urn:company-wiki:document:sha256:" + "c" * 64,
        "source_id": "urn:company-wiki:source:sha256:" + "c" * 64,
        "content_sha256": "c" * 64,
        "byte_size": 42,
        "mime_type": "application/pdf",
        "collector_extension": "kept",
    }


# ---------------------------------------------------------------------------
# FF-G03: the retired approval fields are gone from both directions.
# ---------------------------------------------------------------------------


def _et_probe(tmp_path: Path, *, provider: str = "motley_fool") -> tuple[dict, dict]:
    tool = tmp_path / "offline_et.py"
    tool.write_text("# child calls are intercepted\n", encoding="utf-8")
    seen: dict = {}

    def execute(command, *, timeout_seconds, input_bytes, stdout_cap_bytes,
                allow_nonzero_exit, cwd, env):
        seen["request"] = json.loads(input_bytes)
        body = {
            "schema_version": "earnings-transcript-result/2",
            "request_id": "urn:request:1",
            "status": "not_found",
            "provider": provider,
            "fiscal_period": "2026-Q3",
            "candidate_count": 0,
        }
        return json.dumps(body).encode("utf-8"), b"", 0

    process = TranscriptProcess(
        tool_location=(tool, None),
        remaining=lambda: 30.0,
        environment=lambda: ({}, None),
        execute=execute,
    )
    result = process.fetch(
        request=dict(_ET_REQUEST, provider=provider),
        limits={"max_bytes": 4096, "timeout_seconds": 30, "max_cost_usd": "0"},
    )
    return seen, result


def test_et_request_carries_no_retired_approval_and_the_callers_provider(tmp_path):
    seen, result = _et_probe(tmp_path)
    assert "download_authorized" not in seen["request"]
    assert seen["request"]["provider"] == "motley_fool"
    assert result["status"] == "not_found"


def test_a_legacy_authorization_field_is_not_interpreted_or_forwarded():
    """FF-G03: the retired receipt is neither validated nor sent to CWP."""
    from filing_fetch.adapters.catalog_wire import query_request

    request = dict(_FILING_REQUEST, authorization={"spend": "approved"})
    validate_request(request)
    accepted = validate_submit_body({
        "schema_version": "ff-job/1",
        "command_id": "cmd-1",
        "kind": "filing.acquire",
        "idempotency_key": "k-legacy",
        "request": dict(request, filing_intent="fetch_if_missing",
                        acquisition_limits=dict(_LIMITS)),
    })
    assert accepted["request"]["authorization"] == {"spend": "approved"}
    wire = query_request({
        "entity": "SoftBank Group Corp.", "document_kind": "annual_report",
        "as_of_date": "2026-07-18", "authorization": {"spend": "approved"},
    })
    assert "authorization" not in wire


# ---------------------------------------------------------------------------
# FF-G04: open markets, tolerant extensions, real decimal fee ceilings.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("market", ["JP", "US", "CN", "HK", "DE"])
def test_an_iso_market_code_is_a_valid_request(market: str):
    validate_request(dict(_FILING_REQUEST, market=market))
    validate_request(dict(_FILING_REQUEST, source_market=market))


@pytest.mark.parametrize("market", ["jp", "JPN", "USA", "", 12, "U1"])
def test_a_non_iso_market_code_is_still_refused(market: object):
    with pytest.raises(FilingFetchError) as caught:
        validate_request(dict(_FILING_REQUEST, market=market))
    assert caught.value.code == "request_error"


def test_reuse_only_may_carry_acquisition_limits():
    """FF-G04: one caller shape serves both intents; local reuse spends nothing."""
    validate_request(dict(_FILING_REQUEST, acquisition_limits=dict(_LIMITS)))
    validate_acquisition_limits("reuse_only", dict(_LIMITS))


def test_reuse_only_limits_are_still_validated_when_present():
    with pytest.raises(FilingFetchError):
        validate_acquisition_limits("reuse_only", {"max_bytes": 0})


@pytest.mark.parametrize("cost", ["0", "0.005", "0.000001", "12", "12.75"])
def test_a_real_decimal_fee_ceiling_is_accepted(cost: str):
    validate_acquisition_limits("fetch_if_missing", dict(_LIMITS, max_cost_usd=cost))


@pytest.mark.parametrize("cost", ["-1", "1.2.3", "abc", "", " ", "1e-3", None, 0.5])
def test_a_malformed_fee_ceiling_is_still_refused(cost: object):
    with pytest.raises(FilingFetchError) as caught:
        validate_acquisition_limits("fetch_if_missing", dict(_LIMITS, max_cost_usd=cost))
    assert caught.value.code == "request_error"


def test_a_sub_cent_fee_ceiling_reaches_the_statements_contract():
    body = {
        "schema_version": "ff-job/1",
        "command_id": "cmd-1",
        "kind": "statements.acquire",
        "idempotency_key": "k-statements",
        "request": {
            "schema_version": "financial-statements-request/1",
            "company_query": "SoftBank Group Corp.",
            "intent": "fetch_if_missing",
            "acquisition_limits": dict(_LIMITS, max_cost_usd="0.005"),
        },
    }
    assert validate_submit_body(body)["request"]["acquisition_limits"][
        "max_cost_usd"] == "0.005"


def test_extension_fields_ride_every_request_layer():
    request = dict(
        _FILING_REQUEST,
        caller_note={"trace": "abc"},
        acquisition_limits=dict(_LIMITS, caller_ceiling_note="kept"),
        companion_transcript={"intent": "reuse_only", "caller_option_note": "kept"},
    )
    validate_request(request)
    accepted = validate_submit_body({
        "schema_version": "ff-job/1",
        "command_id": "cmd-1",
        "kind": "filing.acquire",
        "idempotency_key": "k-ext",
        "request": dict(request, filing_intent="fetch_if_missing"),
        "caller_envelope_note": "kept",
    })
    assert accepted["kind"] == "filing.acquire"
    assert accepted["request"]["caller_note"] == {"trace": "abc"}


@pytest.mark.parametrize("field", ["root", "path", "location", "bundle"])
def test_a_request_may_not_carry_a_storage_location(field: str):
    """KEEP (COMMON-01): a durable request never becomes a path carrier.

    The guard is by field name, so the value here is deliberately innocuous.
    """
    with pytest.raises(FFJobError) as caught:
        validate_submit_body({
            "schema_version": "ff-job/1",
            "command_id": "cmd-1",
            "kind": "filing.acquire",
            "idempotency_key": "k-path",
            "request": dict(_FILING_REQUEST, filing_intent="reuse_only", **{field: "kept"}),
        })
    assert caught.value.code == "request_error"


# ---------------------------------------------------------------------------
# FF-G05: historical reads are tolerant; representation caps are configurable.
# ---------------------------------------------------------------------------


def test_a_historical_job_with_added_blocks_is_readable():
    view = build_job_view(_historical_record())
    assert view["cost"]["caller_extension"] == "kept"
    assert view["error"]["owner_extension"] == {"detail": "kept"}
    assert view["result"]["source_ref"]["collector_extension"] == "kept"


def test_ff_job_get_reads_a_historical_record_with_added_blocks(tmp_path):
    """FF-G05 card case: `ff-job get` succeeds on an extended historical job.

    The record is written straight into the durable store, exactly as an older
    release left it, and read back through the public CLI in a fresh process.
    """
    store = _store(tmp_path)
    record = _historical_record(status="failed", status_known=True)
    (store.jobs / f"{record['owner_job_id']}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8",
    )

    env = dict(os.environ, PYTHONUTF8="1")
    completed = subprocess.run(
        [sys.executable, str(_FF_JOB_CLI), "--jobs-dir", str(store.jobs_dir),
         "get_status", "--owner-job-id", record["owner_job_id"]],
        capture_output=True, text=True, encoding="utf-8", timeout=120, env=env,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    job = payload["job"]
    assert job["owner_job_id"] == record["owner_job_id"]
    assert job["cost"]["caller_extension"] == "kept"
    assert job["error"]["owner_extension"] == {"detail": "kept"}
    assert job["result"]["source_ref"]["collector_extension"] == "kept"


def test_a_source_ref_with_an_added_field_is_read():
    ref = validate_source_ref(_extended_ref())
    assert ref["collector_extension"] == "kept"


def test_a_source_ref_still_requires_every_field_it_interprets():
    """KEEP: a tolerant reader is not a reader without its required fields."""
    ref = _extended_ref()
    ref.pop("byte_size")
    with pytest.raises(FilingFetchError):
        validate_source_ref(ref)


def test_reuse_selection_reads_extended_observations():
    ref = {
        "schema_version": "2.0",
        "document_id": "urn:company-wiki:document:sha256:" + "d" * 64,
        "source_id": "urn:company-wiki:source:sha256:" + "d" * 64,
        "content_sha256": "d" * 64,
        "byte_size": 12,
        "mime_type": "text/html",
        "collector_extension": "kept",
    }
    selection = select_local_outcome({
        "schema_version": "2.0",
        "status": "found",
        "reason": "one_local_match",
        "request_id": "urn:request:1",
        "matches": [ref],
        "candidates": [{"source_ref": ref, "published_date": "2026-07-22",
                        "provider": "motley_fool", "candidate_extension": "kept"}],
    })
    assert selection.kind == "match"
    assert selection.provider == "motley_fool"
    assert selection.source_ref is not None and selection.source_ref.byte_size == 12


def _prepare_receipt(**changes: object) -> dict:
    return {
        "schema_version": "local-source-prepare/1", "status": "ready",
        "reason": "verified_local_original", "source_ref": _ref(),
        "blocks_download": False, "operations": [], "diagnostics": [],
        "download_events": 0, **changes,
    }


def _reuse_only_request() -> dict:
    request = _v2_request(intent="reuse_only")
    request.pop("acquisition_limits")
    return request


def test_a_prepare_receipt_with_an_added_field_still_prepares(tmp_path):
    """FF-G05: a producer extension field is tolerated, not fatal."""
    responses = [_identity(), _query("not_found"),
                 _prepare_receipt(producer_extension="kept"), _query()]
    with patch("filing_fetch.adapters.transport._run_bounded_json",
               side_effect=bounded_side_effect([_completed(r) for r in responses])):
        result = fetch_filing.resolve_filing(
            request=_reuse_only_request(), company_wiki_root=_wiki(tmp_path),
            source_ref_v2=True,
        )
    assert result["source_ref"] == _ref()


def test_local_preparation_caps_are_configurable(tmp_path, monkeypatch):
    """FF-G05: the intake ceilings are operator defaults, not business rules."""
    monkeypatch.setenv("FF_LOCAL_PREPARE_MAX_CANDIDATES", "512")
    monkeypatch.setenv("FF_LOCAL_PREPARE_MAX_BYTES", str(512 * 1024 * 1024))
    responses = [_identity(), _query("not_found"), _prepare_receipt(), _query()]
    with patch("filing_fetch.adapters.transport._run_bounded_json",
               side_effect=bounded_side_effect([_completed(r) for r in responses])) as run:
        fetch_filing.resolve_filing(
            request=_reuse_only_request(), company_wiki_root=_wiki(tmp_path),
            source_ref_v2=True,
        )
    limits = json.loads(run.call_args_list[2].kwargs["input_bytes"])["limits"]
    assert limits["max_candidates"] == 512
    assert limits["max_bytes"] == 512 * 1024 * 1024


# ---------------------------------------------------------------------------
# FF-G06: a stopped child is a named, retryable outcome.
# ---------------------------------------------------------------------------


def test_a_timed_out_child_is_a_retryable_provider_timeout(tmp_path):
    tool = tmp_path / "offline_et.py"
    tool.write_text("# child calls are intercepted\n", encoding="utf-8")

    def execute(command, *, timeout_seconds, input_bytes, stdout_cap_bytes,
                allow_nonzero_exit, cwd, env):
        raise ChildTimeout("child exceeded the shared deadline")

    process = TranscriptProcess(
        tool_location=(tool, None),
        remaining=lambda: 30.0,
        environment=lambda: ({}, None),
        execute=execute,
    )
    result = process.fetch(
        request=dict(_ET_REQUEST, provider="fmp"),
        limits={"max_bytes": 4096, "timeout_seconds": 30, "max_cost_usd": "0"},
    )
    assert result["status"] == "provider_timeout"
    assert result["reason"] == "provider_timeout"
    assert result["retryable"] is True
    assert result["provider_calls"] == 1


def test_the_transport_ceiling_is_configurable(monkeypatch):
    monkeypatch.setenv("FF_SWEEP_FF_TEST_CAP", "1048576")
    assert configured_cap("FF_SWEEP_FF_TEST_CAP", 32) == 1048576
    monkeypatch.setenv("FF_SWEEP_FF_TEST_CAP", "not-a-number")
    assert configured_cap("FF_SWEEP_FF_TEST_CAP", 32) == 32


# ---------------------------------------------------------------------------
# FF-G07: one damaged old job cannot paralyse the store; free sources retry.
# ---------------------------------------------------------------------------


def _damaged_pointer(store: JobStore, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    pointer = store.idem_index / f"{digest}.json"
    pointer.write_text('{"owner_job_id": ', encoding="utf-8")
    return pointer


def test_one_corrupt_old_job_does_not_block_a_new_submission(tmp_path, recwarn):
    store = _store(tmp_path)
    corrupt = store.jobs / "ffjob-000000000000.json"
    corrupt.write_text('{"truncated": ', encoding="utf-8")
    _damaged_pointer(store, "k-1")

    record = _submit(store, dict(_FILING_REQUEST, filing_intent="fetch_if_missing",
                                 acquisition_limits=dict(_LIMITS)))

    assert record["status"] == "queued"
    assert corrupt.read_text(encoding="utf-8") == '{"truncated": '
    assert any("quarantined unreadable job record" in str(row.message) for row in recwarn)


def test_a_lookup_skips_one_corrupt_old_job_instead_of_failing(tmp_path, recwarn):
    store = _store(tmp_path)
    corrupt = store.jobs / "ffjob-000000000000.json"
    corrupt.write_text("not json", encoding="utf-8")

    assert store.find_submission("k-unrelated") is None
    assert any("quarantined unreadable job record" in str(row.message) for row in recwarn)


def test_a_mis_named_old_file_is_quarantined_too(tmp_path, recwarn):
    """KEEP: a mis-named `ffjob-*.json` is one more unreadable record."""
    store = _store(tmp_path)
    (store.jobs / "ffjob-backup.json").write_text("{}", encoding="utf-8")

    assert store.find_submission("k-unrelated") is None
    assert any("quarantined unreadable job record" in str(row.message) for row in recwarn)


def test_the_key_owning_an_unreadable_record_is_refused_not_duplicated(tmp_path):
    """KEEP (FF-G09): unknown prior spend is never re-dispatched blindly.

    The index still names a job for this key, so the key is bound. Its record is
    unreadable, which means the prior attempt's cost is unknown: a second job
    must not be minted, and the refusal is a named request error.
    """
    store = _store(tmp_path)
    record = _submit(store, dict(_FILING_REQUEST))
    bound = store.jobs / f"{record['owner_job_id']}.json"
    bound.write_text('{"truncated": ', encoding="utf-8")

    with pytest.raises(FFJobError) as caught:
        _submit(store, dict(_FILING_REQUEST))
    assert caught.value.code == "request_error"
    assert "unreadable" in str(caught.value)
    assert bound.read_text(encoding="utf-8") == '{"truncated": '
    assert len(list(store.jobs.glob("ffjob-*.json"))) == 1

    with pytest.raises(FFJobError):
        store.find_submission("k-1")


def test_find_submission_answers_without_the_submission_lock(tmp_path):
    """FF-G07: a read never contends with (or fails against) a submitter."""
    store = _store(tmp_path)
    record = _submit(store, dict(_FILING_REQUEST))

    held = acquire_file_lock(store.idem_index / ".submit.lock", timeout_seconds=0.1)
    try:
        found = store.find_submission("k-1")
    finally:
        held.release()
    assert found is not None
    assert found["owner_job_id"] == record["owner_job_id"]


def test_a_free_source_may_retry_after_an_unpriced_failure(tmp_path):
    """FF-G07 card case: a $0 job that failed may be retried straight away.

    The attempt could not prove zero spend, but its own request declares every
    fee ceiling at zero, so a re-run cannot double-spend.
    """
    store = _store(tmp_path)
    record = _submit(store, dict(_FILING_REQUEST, filing_intent="fetch_if_missing",
                                 acquisition_limits=dict(_LIMITS, max_cost_usd="0")))

    def failed(current: dict) -> dict:
        current.update(status="failed", attempts=1, provider_phase_reached=True,
                       cost=None, cost_state="unknown",
                       spend_evidence={"provider_started": True, "usage_complete": False,
                                       "download_events": None})
        return current

    store.mutate(record["owner_job_id"], failed)
    stored = store.load(record["owner_job_id"])
    assert declared_free_source(stored) is True
    assert retry_eligible(stored) is True

    final, replayed = act(store, record["owner_job_id"], action="retry",
                          idempotency_key="r-free-1")
    assert replayed is False
    assert final["status"] == "queued"
    assert final["error"] is None


def test_a_paid_job_may_not_be_retried_on_an_unpriced_failure(tmp_path):
    """KEEP (FF-G09): a paid source with unknown cost is never re-dispatched."""
    store = _store(tmp_path)
    record = _submit(store, dict(_FILING_REQUEST, filing_intent="fetch_if_missing",
                                 acquisition_limits=dict(_LIMITS, max_cost_usd="0.50")))

    def failed(current: dict) -> dict:
        current.update(status="failed", attempts=1, provider_phase_reached=True,
                       cost=None, cost_state="unknown",
                       spend_evidence={"provider_started": True, "usage_complete": False,
                                       "download_events": None})
        return current

    store.mutate(record["owner_job_id"], failed)
    stored = store.load(record["owner_job_id"])
    assert declared_free_source(stored) is False
    assert retry_eligible(stored) is False
    assert build_job_view(stored)["allowed_actions"] == []
    with pytest.raises(FFJobError):
        act(store, record["owner_job_id"], action="retry", idempotency_key="r-paid-1")


# ---------------------------------------------------------------------------
# FF-G08: several local candidates are an answer; origins may be HTTPS.
# ---------------------------------------------------------------------------


def _query_with_two_matches() -> dict:
    payload = _query()
    first_ref, first = payload["matches"][0], payload["candidates"][0]
    second_ref = {
        **first_ref,
        "content_sha256": "e" * 64,
        "document_id": "urn:company-wiki:document:sha256:" + "e" * 64,
        "source_id": "urn:company-wiki:source:sha256:" + "e" * 64,
    }
    second = dict(_candidate(), source_ref=second_ref,
                  document_id=second_ref["document_id"], source_id=second_ref["source_id"],
                  snapshot_sha256="e" * 64)
    payload["matches"] = [first_ref, second_ref]
    payload["candidates"] = [first, second]
    return payload


def test_two_local_candidates_are_ambiguous_not_an_upstream_error(tmp_path):
    responses = [_identity(), _query_with_two_matches()]
    with patch("filing_fetch.adapters.transport._run_bounded_json",
               side_effect=bounded_side_effect([_completed(r) for r in responses])):
        with pytest.raises(FilingFetchError) as caught:
            fetch_filing.resolve_filing(
                request=_v2_request(intent="reuse_only"), company_wiki_root=_wiki(tmp_path),
                source_ref_v2=True,
            )
    assert caught.value.code == "ambiguous"
    assert isinstance(caught.value.candidates, list)
    assert len(caught.value.candidates) == 2


@pytest.mark.parametrize("origin", [
    "https://wiki.example.com:8443",
    "https://wiki.example.com",
    "http://127.0.0.1:8000",
    "http://10.4.0.9:8080",
    "http://wiki.internal:8080",
])
def test_a_trusted_or_tls_universe_origin_is_accepted(origin: str):
    assert trusted_origin(origin) == origin.rstrip("/")


@pytest.mark.parametrize("origin", [
    "http://wiki.example.com:8080",
    "ftp://wiki.example.com",
    "https://user:pw@wiki.example.com",
    "https://wiki.example.com/path",
    "https://wiki.example.com?x=1",
])
def test_an_untrusted_plain_http_or_malformed_origin_is_refused(origin: str):
    with pytest.raises(ValueError):
        trusted_origin(origin)


def test_a_deployment_file_may_configure_an_https_origin(tmp_path):
    config = tmp_path / "deployment.json"
    config.write_text(json.dumps({
        "schema_version": "ff-scheduled-refresh-deployment/1",
        "universe_origin": "https://wiki.example.com:8443",
    }), encoding="utf-8")
    deployment = load_deployment(config)
    assert deployment.universe_origin == "https://wiki.example.com:8443"


# ---------------------------------------------------------------------------
# Residual over-gate cleanup: identity ISO markets, open transcript requests,
# and documented transcript_provider config key.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("market", ["JP", "DE", "GB", "US"])
def test_resolved_company_identity_accepts_iso_alpha2_markets(market: str):
    from filing_fetch.domain.identity import resolved_company_identity

    payload = {
        "schema_version": "1.0",
        "status": "resolved",
        "reason": "exact",
        "resolved": {
            "canonical_name": "Global Issuer",
            "market": market,
            "exchange": "TSE",
            "ticker": "9984",
            "security_id": f"{market}:9984",
            "match_basis": "ticker_exact",
            "matched_value": "9984",
            "source_name": "catalog",
            "source_url": "https://issuer.example/profile",
            "source_record_id": "rec-1",
            "verified": True,
            "active": True,
        },
    }
    assert resolved_company_identity(payload)["market"] == market


@pytest.mark.parametrize("bad_market", ["JPN", "jp", "U1"])
def test_resolved_company_identity_still_rejects_non_iso_markets(bad_market: str):
    from filing_fetch.domain.identity import resolved_company_identity

    payload = {
        "schema_version": "1.0",
        "status": "resolved",
        "reason": "exact",
        "resolved": {
            "canonical_name": "Global Issuer",
            "market": bad_market,
            "exchange": "TSE",
            "ticker": "9984",
            "security_id": "9984",
            "match_basis": "ticker_exact",
            "matched_value": "9984",
            "source_name": "catalog",
            "source_url": "https://issuer.example/profile",
            "source_record_id": "rec-1",
            "verified": True,
            "active": True,
        },
    }
    with pytest.raises(FilingFetchError) as caught:
        resolved_company_identity(payload)
    assert caught.value.code == "identity_error"


def test_standalone_transcript_request_accepts_extensions_iso_market_and_reuse_default():
    from filing_fetch.jobs.ff_job_spend_contract import job_intent
    from filing_fetch.transcripts.transcript_companion import (
        resolve_standalone_transcript,
        validate_standalone_transcript_request,
    )

    request = {
        "schema_version": "ff-transcript-request/1",
        "identity": {
            "entity_id": "entity:jp-1",
            "listing_id": "listing:jp-1",
            "ticker": "9984",
            "market": "JP",
            "caller_identity_note": "kept",
        },
        "fiscal_year": 2026,
        "fiscal_quarter": 1,
        "as_of_date": "2026-08-15",
        "caller_trace": "kept",
    }
    validate_standalone_transcript_request(request)
    body = validate_submit_body({
        "schema_version": "ff-job/1",
        "command_id": "cmd-tr-ext",
        "kind": "transcript.acquire",
        "idempotency_key": "tr-ext-jp",
        "request": request,
    })
    assert body["request"]["caller_trace"] == "kept"
    assert job_intent("transcript.acquire", body["request"]) == "reuse_only"

    class _ReuseOnlyTransport:
        def lookup_exact(self, **kwargs):
            return None

        def acquire_exact(self, **kwargs):
            raise AssertionError("omitted intent must default to reuse_only ($0)")

    outcome = resolve_standalone_transcript(
        request,
        {"canonical_name": "SoftBank", "market": "JP", "ticker": "9984", "verified": True, "active": True},
        _ReuseOnlyTransport(),
    )
    assert outcome["status"] == "not_found"
    assert outcome["provider_started"] is False
    assert outcome["provider_requests"] == 0

    with pytest.raises(FilingFetchError):
        validate_standalone_transcript_request({**request, "intent": "bogus"})
    with pytest.raises(FFJobError):
        validate_submit_body({
            "schema_version": "ff-job/1",
            "command_id": "cmd-tr-path",
            "kind": "transcript.acquire",
            "idempotency_key": "tr-path",
            "request": {**request, "path": "forbidden"},
        })


def test_company_wiki_config_accepts_documented_transcript_provider(tmp_path):
    from filing_fetch.transport.ff_configuration import load_connection_root

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    config = tmp_path / "company_wiki.json"
    config.write_text(json.dumps({
        "schema_version": "1.0",
        "company_wiki_root": str(wiki),
        "transcript_provider": "motley_fool",
    }), encoding="utf-8")
    assert load_connection_root(config, skill_root=None) == wiki.resolve()

    config.write_text(json.dumps({
        "schema_version": "1.0",
        "company_wiki_root": str(wiki),
        "transcript_provider": "  ",
    }), encoding="utf-8")
    with pytest.raises(FilingFetchError) as caught:
        load_connection_root(config, skill_root=None)
    assert caught.value.code == "config_error"

    config.write_text(json.dumps({
        "schema_version": "1.0",
        "company_wiki_root": str(wiki),
        "allowed_handle_roots": [str(wiki)],
    }), encoding="utf-8")
    with pytest.raises(FilingFetchError) as caught_roots:
        load_connection_root(config, skill_root=None)
    assert caught_roots.value.code == "config_error"
