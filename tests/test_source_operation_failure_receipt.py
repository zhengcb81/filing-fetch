"""Public nonzero CWP result uses the request and its usage, not diagnostic text."""

from __future__ import annotations

import sys
import time

import pytest

from ff_company_wiki_connection import WikiConnection
from ff_errors import FilingFetchError
from ff_source_failure import source_request_id
from filing_fetch.adapters.catalog import WikiCatalogAdapter


REQUEST = {
    "entity": "Fixture Foundry", "market": "US", "security_id": "FIXTURE",
    "document_kind": "annual_report", "fiscal_year": 2025, "as_of_date": "2026-10-09",
    "mode": "exact", "acquisition_limits": {
        "max_bytes": 1000, "timeout_seconds": 10, "max_cost_usd": "1",
    },
}


def failure(*, code="fatal", started=True, complete=True):
    usage = {"schema_version": "1.0", "response_bytes": 92 if started else 0,
             "cost_usd": "0.02" if started else "0"}
    return {
        "schema_version": "source-operation-failure/1", "operation": "ensure",
        "request_id": source_request_id(REQUEST), "error_type": code,
        "acquisition_failure": {
            "schema_version": "acquisition-failure/1", "usage_scope": "operation",
            "code": "acquisition_validation_failed", "retryable": False,
            "provider_started": started, "usage_complete": complete, "acquisition_usage": usage,
        },
        "acquisition_observation": None,
    }


def fake_owner(tmp_path, result, *, second_success=False, legacy=False):
    calls = tmp_path / "calls.log"
    script = tmp_path / "cwp-command.py"
    output = (
        f"sys.stderr.write(json.dumps({result!r}))\n" if legacy
        else f"print(json.dumps({result!r}))\n"
             "sys.stderr.write('api_key=synthetic-sentinel ' + 'x'*73000)\n"
    )
    script.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "calls = Path(__file__).with_name('calls.log')\n"
        "second = calls.exists()\n"
        "with calls.open('a', encoding='utf-8') as log: log.write('ensure\\n')\n"
        f"if second and {second_success!r}:\n"
        "    print('{\"native_retry\":true}')\n    raise SystemExit(0)\n"
        + output
        + "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    command = (sys.executable, "-B", str(script))
    if not legacy:
        command += ("--failure-result-v1",)
    port = WikiCatalogAdapter(WikiConnection(workdir=tmp_path, commands={"catalog": command}))
    return port, calls


@pytest.mark.parametrize("code", ["fatal", "catalog_busy"])
def test_paid_operation_failure_keeps_original_usage_and_never_auto_reissues(tmp_path, code):
    result = failure(code=code)
    port, calls = fake_owner(tmp_path, result, second_success=True)
    stats = {"calls": 0, "downloads": 0}
    with pytest.raises(FilingFetchError) as caught:
        port.ensure(REQUEST, deadline=time.monotonic() + 20, allow_download=True, stats=stats)
    err = caught.value
    assert err.upstream_cause["code"] == "acquisition_validation_failed"
    assert err.upstream_cause["provider_started"] is True
    assert err.upstream_cause["retry_scope"] == "none" and not err.retryable
    assert err.producer_exit_code == 1
    assert err.acquisition_failure == result["acquisition_failure"]
    assert stats["calls"] == 1 and calls.read_text().splitlines() == ["ensure"]
    assert "synthetic-sentinel" not in str(err)


@pytest.mark.parametrize("field,value", [("operation", "close-gap"), ("request_id", "other-request")])
def test_unbound_operation_failure_cannot_supply_usage_or_admit_repeat(tmp_path, field, value):
    result = {**failure(code="catalog_busy"), field: value}
    port, calls = fake_owner(tmp_path, result, second_success=True)
    with pytest.raises(FilingFetchError) as caught:
        port.ensure(REQUEST, deadline=time.monotonic() + 20, allow_download=True, stats={"calls": 0})
    assert caught.value.upstream_cause["code"] == "invalid_producer_schema"
    assert caught.value.acquisition_failure is None and not caught.value.retryable
    assert calls.read_text().splitlines() == ["ensure"]


def test_bound_no_start_contention_still_uses_existing_deadline_retry(tmp_path, monkeypatch):
    result = failure(code="catalog_busy", started=False)
    port, calls = fake_owner(tmp_path, result, second_success=True)
    # Skip wall-clock wait while exercising both real owner process invocations.
    monkeypatch.setattr("filing_fetch._clock.time.sleep", lambda seconds: None)
    outcome = port.ensure(REQUEST, deadline=time.monotonic() + 20, allow_download=True, stats={"calls": 0})
    assert outcome == {"native_retry": True}
    assert calls.read_text().splitlines() == ["ensure", "ensure"]


@pytest.mark.parametrize("unproved", ["absent", "contradictory"])
def test_unproved_no_start_never_reissues_bound_catalog_failure(tmp_path, unproved):
    result = failure(code="catalog_busy", started=False)
    if unproved == "absent":
        result["acquisition_failure"] = None
    else:
        result["acquisition_failure"]["acquisition_usage"]["cost_usd"] = "0.02"
    port, calls = fake_owner(tmp_path, result, second_success=True)
    with pytest.raises(FilingFetchError) as caught:
        port.ensure(REQUEST, deadline=time.monotonic() + 20, allow_download=True, stats={"calls": 0})
    assert not caught.value.retryable and caught.value.upstream_cause["retry_scope"] == "none"
    assert calls.read_text().splitlines() == ["ensure"]

def observation_with_http_response():
    return {
        "schema_version": "acquisition-observation/1",
        "usage_scope": "operation",
        "outcome": "failed",
        "provider_started": False,
        "usage_complete": True,
        "wire_usage_complete": True,
        "http_exchanges_complete": False,
        "wire_body_bytes": 0,
        "entity_body_bytes": 0,
        "http_exchanges": 0,
        "cost_usd": None,
        "http_observation": {
            "status_code": 200, "mime_type": "application/pdf",
            "content_encoding": "identity", "wire_content_length": None,
        },
    }


@pytest.mark.parametrize("legacy", [True, False])
def test_provider_http_response_without_byte_or_exchange_counts_disables_retry(
    tmp_path, monkeypatch, legacy,
):
    result = failure(code="catalog_busy", started=False)
    result["acquisition_observation"] = observation_with_http_response()
    port, calls = fake_owner(tmp_path, result, second_success=True, legacy=legacy)
    monkeypatch.setattr("filing_fetch._clock.time.sleep", lambda seconds: None)
    stats = {"calls": 0}
    with pytest.raises(FilingFetchError) as caught:
        port.ensure(REQUEST, deadline=time.monotonic() + 20, allow_download=True, stats=stats)
    assert not caught.value.retryable and caught.value.upstream_cause["retry_scope"] == "none"
    assert caught.value.acquisition_observation == result["acquisition_observation"]
    assert stats["calls"] == 1 and calls.read_text().splitlines() == ["ensure"]


@pytest.mark.parametrize("original_usage, retry", [(None, False), (True, False), (False, True)])
def test_legacy_provider_contention_only_retries_when_no_start_is_proved(
    tmp_path, monkeypatch, original_usage, retry,
):
    result = failure(code="CatalogOperationLockedError", started=original_usage)
    if original_usage is None:
        result["acquisition_failure"] = None
    port, calls = fake_owner(tmp_path, result, second_success=True, legacy=True)
    monkeypatch.setattr("filing_fetch._clock.time.sleep", lambda seconds: None)
    stats = {"calls": 0}

    def invoke():
        return port.ensure(REQUEST, deadline=time.monotonic() + 20, allow_download=True, stats=stats)

    if retry:
        assert invoke() == {"native_retry": True}
        assert stats["calls"] == 2 and calls.read_text().splitlines() == ["ensure", "ensure"]
    else:
        with pytest.raises(FilingFetchError) as caught:
            invoke()
        assert not caught.value.retryable
        assert caught.value.upstream_cause["retry_scope"] == "none"
        assert stats["calls"] == 1 and calls.read_text().splitlines() == ["ensure"]
