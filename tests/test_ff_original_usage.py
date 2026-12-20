"""Original filing usage agrees across a short receipt and a cold durable job."""

from __future__ import annotations

import json

import pytest

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.jobs.ff_job_runner import run_job
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.transport.ff_short_feedback import USAGE_CHECK, observation_rows
from test_ff_job_facade import _FETCH_REQUEST, _observation, _submit
from test_ff_runtime_lifecycle import Case, _feedback_request


def failure_receipt(*, complete):
    return {
        "schema_version": "acquisition-failure/1", "usage_scope": "operation",
        "code": "acquisition_validation_failed", "retryable": False,
        "provider_started": True, "usage_complete": complete,
        "acquisition_usage": {"schema_version": "1.0", "response_bytes": 92, "cost_usd": "0.35"},
    }


@pytest.mark.parametrize("shape, expected, expected_status", [
    ("legacy-final", "0.35", "done"),
    ("legacy-lower-bound", None, "unknown"),
    ("modern-final", "0.40", "done"),
    ("modern-unknown", None, "done"),
])
def test_original_job_and_short_receipts_preserve_same_verified_usage(
    tmp_path, monkeypatch, shape, expected, expected_status,
):
    case = Case(tmp_path, "ok")
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(case.inbox))
    monkeypatch.setenv("RESEARCH_FEEDBACK_RUN_ID", "original-job-run")
    monkeypatch.setenv("RESEARCH_FEEDBACK_ATTEMPT_ID", "original-job-attempt")
    monkeypatch.delenv("RESEARCH_FEEDBACK_OUT", raising=False)
    store = JobStore(case.jobs)
    request = dict(_FETCH_REQUEST)
    submitted, _ = _submit(store, kind="filing.acquire", request=request)
    modern = None if shape.startswith("legacy") else _observation(
        provider_started=True, usage_complete=True, cost_usd="0.40" if expected else None,
    )
    error = FilingFetchError(
        "CWP completed original provider invocation before projection failed", code="fatal", stage="ensure",
        acquisition_failure=failure_receipt(complete=(shape != "legacy-lower-bound")),
        acquisition_observation=modern,
    )
    dispatch = []

    def owner(**kwargs):
        dispatch.append("same-synthetic-original")
        kwargs["stats"]["calls"] += 1
        raise error

    monkeypatch.setattr("filing_fetch.composition.resolve_filing", owner)
    final, executed = run_job(store, submitted["owner_job_id"], config_path=None, timeout_seconds=20)
    assert executed is True
    expected_state = "known" if expected is not None else "unknown"
    short = observation_rows(output=None, error=error, request=request, stats={"calls": 1}, identity={
        "schema_version": "feedback-observation/1", "owner": "filing-fetch",
        "run_id": "short-original", "attempt_id": "short-attempt", "step_id": "short-step",
        "evidence_ref": "ff-short/1/synthetic", "version": "test-version",
    })
    short_usage = next(row for row in short if row["check_id"] == USAGE_CHECK)
    assert short_usage["actual"] == expected_state
    assert final["cost_state"] == expected_state
    assert (final["cost"]["value"] if final["cost"] else None) == expected

    observations = [json.loads(line) for marker in case.inbox.glob("*.ready")
                    for line in marker.with_suffix(".jsonl").read_bytes().splitlines()]
    original = next(row for row in observations if row["check_id"] == "job-outcome")
    receipt_file = case.jobs / "jobs" / (submitted["owner_job_id"] + ".json")
    before = receipt_file.read_bytes()
    cold = case.invoke("ff_job_feedback.py", "reconcile", "--jobs-dir", str(case.jobs),
                       body=_feedback_request(original))
    assert cold.returncode == 0, cold.stderr
    reply = json.loads(cold.stdout)
    assert reply["state"] == expected_status
    if expected_status == "done":
        retained = reply["result"]
        assert retained["evidence_ref"] == original["evidence_ref"]
        assert retained["cost_state"] == expected_state
        assert (retained["cost"]["value"] if retained["cost"] else None) == expected
        assert retained["execution_count"] == 1
        assert retained["new_provider_requests"] == retained["new_downloads"] == 0
        assert retained["new_cost_usd"] == "0.00"
    assert receipt_file.read_bytes() == before
    assert dispatch == ["same-synthetic-original"] and case.count() == 0
