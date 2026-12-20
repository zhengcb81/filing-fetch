"""An early producer exit cannot authorize a reply to an incomplete request."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

import pytest

from e2e_support.cwp_runtime import isolated_environment, run_quiet
from filing_fetch.transport.ff_company_wiki_connection import WikiConnection
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.statements.ff_financial_statements import fetch_statements
from filing_fetch.transport.ff_process_transport import ChildFailed
from filing_fetch.adapters.catalog import WikiCatalogAdapter
from test_local_source_prepare import _prepared
from test_source_ref_v2_db_query import _query


_REQUEST = {"entity": "synthetic-" + "x" * (2 * 1024 * 1024)}
_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _answer_after_one_byte(payload, exit_code):
    """The real child replies after consuming only one byte of the request."""
    return [
        sys.executable,
        "-B",
        "-S",
        "-c",
        "import sys\n"
        "sys.stdin.buffer.read(1)\n"
        f"print({json.dumps(payload)!r}, flush=True)\n"
        f"sys.exit({exit_code})\n",
    ]


def _source_response(operation, status):
    reason = "request_too_large" if status == "blocked" else None
    if operation == "query":
        payload = _query(status)
        # The protocol permits an unbound producer-level early refusal.
        payload.pop("request_id")
        if reason is not None:
            payload["reason"] = reason
        return payload
    return _prepared(status, **({"reason": reason} if reason is not None else {}))


def _run_local_source(tmp_path, operation, payload, exit_code, stats):
    owner = WikiCatalogAdapter(WikiConnection(
        tmp_path, {operation: _answer_after_one_byte(payload, exit_code)},
    ))
    call = owner.source_query if operation == "query" else owner.prepare_local_source
    return call(_REQUEST, deadline=time.monotonic() + 20, stats=stats)


@pytest.mark.parametrize(("operation", "status", "exit_code"), [
    ("query", "found", 0),
    ("query", "not_found", 2),
    ("local_prepare", "ready", 0),
    ("local_prepare", "not_found", 2),
])
def test_incomplete_stdin_does_not_authorize_local_result(tmp_path, operation, status, exit_code):
    stats = {"calls": 0, "downloads": 0}
    payload = _source_response(operation, status)
    with pytest.raises(FilingFetchError) as caught:
        _run_local_source(tmp_path, operation, payload, exit_code, stats)
    error = caught.value
    assert error.code == "upstream_error"
    assert error.producer_exit_code == exit_code
    assert error.upstream_cause["code"] == "producer_transport_failure"
    assert error.upstream_cause["provider_started"] is None
    assert error.upstream_cause["usage_complete"] is None
    assert isinstance(error.__cause__, ChildFailed) and error.__cause__.input_incomplete
    assert isinstance(error.__cause__.__cause__, OSError)
    assert stats == {"calls": 1, "downloads": 0}


@pytest.mark.parametrize("operation", ["query", "local_prepare"])
def test_incomplete_stdin_retains_an_explicit_producer_refusal(tmp_path, operation):
    stats = {"calls": 0, "downloads": 0}
    with pytest.raises(FilingFetchError) as caught:
        _run_local_source(tmp_path, operation, _source_response(operation, "blocked"), 2, stats)
    assert caught.value.code == "source_blocked"
    assert caught.value.producer_exit_code == 2
    assert caught.value.upstream_cause["code"] == "request_too_large"
    assert stats == {"calls": 1, "downloads": 0}


@pytest.mark.parametrize("missing_field", ["schema_version", "matches"])
def test_query_keeps_pipe_failure_after_an_invalid_early_refusal(tmp_path, missing_field):
    stats = {"calls": 0, "downloads": 0}
    payload = _source_response("query", "blocked")
    payload.pop(missing_field)
    with pytest.raises(FilingFetchError) as caught:
        _run_local_source(tmp_path, "query", payload, 2, stats)
    assert caught.value.code == "upstream_error"
    assert caught.value.producer_exit_code == 2
    transport_failure = caught.value.__cause__
    assert isinstance(transport_failure, ChildFailed) and transport_failure.input_incomplete
    assert isinstance(transport_failure.__cause__, OSError)
    assert stats == {"calls": 1, "downloads": 0}


def _statements_inputs(tmp_path, exit_code):
    refusal = {
        "schema_version": "financial-statements-response/1",
        "status": "request_error",
        "usage": {"http_requests": 0, "cost_usd": "0"},
    }
    config = tmp_path / "connection.json"
    config.write_text(json.dumps({
        "schema_version": "1.0",
        "connection": {
            "cwd": str(tmp_path),
            "commands": {"financial_statements": _answer_after_one_byte(refusal, exit_code)},
        },
    }), encoding="utf-8")
    request = {
        "schema_version": "financial-statements-request/1",
        "company_query": _REQUEST["entity"],
        "intent": "reuse_only",
    }
    return config, request, refusal


@pytest.mark.parametrize("exit_code", [0, 2])
def test_statements_child_exit_records_only_an_admissible_reply(tmp_path, exit_code):
    config, request, refusal = _statements_inputs(tmp_path, exit_code)
    observed = []

    def fetch():
        return fetch_statements(
            config_path=config, request=request, timeout_seconds=20,
            on_child_exit=lambda code, received: observed.append((code, received)),
        )

    if exit_code != 0:
        assert fetch() == refusal
        assert observed == [(2, True)]
    else:
        with pytest.raises(FilingFetchError) as caught:
            fetch()
        assert caught.value.code == "upstream_error"
        assert caught.value.producer_exit_code == 0
        assert isinstance(caught.value.__cause__, ChildFailed)
        assert caught.value.__cause__.input_incomplete
        assert observed == [(0, False)]


@pytest.mark.parametrize("exit_code", [0, 2])
def test_statement_cold_receipt_preserves_known_or_unknown_usage_after_early_exit(tmp_path, exit_code):
    config, request, refusal = _statements_inputs(tmp_path, exit_code)
    jobs = tmp_path / "jobs"
    env = isolated_environment(tmp_path, _SCRIPTS)
    run_id = "partial-input-audit"
    attempt_id = "physical-attempt"
    env.update(RESEARCH_FEEDBACK_RUN_ID=run_id, RESEARCH_FEEDBACK_ATTEMPT_ID=attempt_id)

    completed = run_quiet(
        [sys.executable, "-B", str(_SCRIPTS / "fetch_statements.py"),
         "--jobs-dir", str(jobs), "--config", str(config), "--timeout-seconds", "20"],
        cwd=tmp_path, env=env, input=json.dumps(request).encode("utf-8"), timeout=30,
    )
    payload = json.loads(completed.stdout)
    assert completed.returncode != 0
    cold = run_quiet(
        [sys.executable, "-B", str(_SCRIPTS / "ff_job_feedback.py"), "get-statement-run",
         "--jobs-dir", str(jobs), "--run-id", run_id, "--attempt-id", attempt_id],
        cwd=tmp_path, env=env, timeout=18,
    )
    assert cold.returncode == 0, cold.stderr
    receipt = json.loads(cold.stdout)["result"]
    outcome = receipt["outcome"]
    assert receipt["run_id"] == run_id and receipt["attempt_id"] == attempt_id
    assert outcome["producer_exit_code"] == exit_code

    if exit_code != 0:
        assert payload == refusal
        assert receipt["external_effect"] == "response_received"
        assert receipt["cost_state"] == "known"
        assert outcome["usage"] == refusal["usage"]
    else:
        assert payload["status"] == "upstream_error"
        assert receipt["external_effect"] == "possible"
        assert receipt["cost_state"] == "unknown"
        assert outcome["usage"] == {}
        causes = outcome["diagnostic"]["causes"]
        assert [cause["type"] for cause in causes[:2]] == ["FilingFetchError", "ChildFailed"]
        assert any(cause["type"] in ("OSError", "BrokenPipeError") and type(cause.get("errno")) is int
                   for cause in causes[2:])
