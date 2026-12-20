"""ET can act only on a current exact miss from the source owner."""

import time

import pytest

from filing_fetch.transcripts.transcript_tool_transport import EarningsTranscriptsTransport


@pytest.fixture
def arguments():
    return {
        "identity": {
            "canonical_name": "A Listed Issuer",
            "market": "US",
            "security_id": "ISSR",
            "exchange": "NASDAQ",
        },
        "fiscal_year": 2026,
        "fiscal_quarter": 3,
        "as_of_date": "2026-10-09",
    }


@pytest.fixture
def exact_query(tmp_path, monkeypatch):
    transport = EarningsTranscriptsTransport(wiki_root=tmp_path, deadline=time.monotonic() + 30)
    queries = []
    fetches = []

    def query(request):
        queries.append(request)
        return {
            "schema_version": "2.0",
            "status": "blocked" if request["security_id"] == "SECOND" else "not_found",
            "request_id": f"local-request-{len(queries)}",
            "excluded_candidates": [],
        }

    def fetch(*, request, limits):
        fetches.append((request, limits))
        return {"status": "not_found", "provider_calls": 1}

    monkeypatch.setattr(transport, "_query_local", query)
    monkeypatch.setattr(transport, "_et_result", fetch)
    return transport, queries, fetches


LIMITS = {"max_bytes": 2000, "timeout_seconds": 10, "max_cost_usd": "0.00"}


def test_prepared_miss_is_consumed_before_tool_attempt(exact_query, arguments):
    transport, queries, fetches = exact_query

    assert transport.lookup_exact(**arguments) is None
    assert transport.acquire_exact(**arguments, acquisition_limits=LIMITS)["status"] == "not_found"
    assert len(queries) == 1
    assert fetches[0][0]["request_id"] == "local-request-1"

    result = transport.acquire_exact(**arguments, acquisition_limits=LIMITS)
    assert result["status"] == "not_found"
    assert len(queries) == 2
    assert fetches[1][0]["request_id"] == "local-request-2"


def test_mutating_caller_identity_cannot_rebind_previous_miss(exact_query, arguments):
    transport, queries, fetches = exact_query

    assert transport.lookup_exact(**arguments) is None
    arguments["identity"]["security_id"] = "SECOND"
    result = transport.acquire_exact(**arguments, acquisition_limits=LIMITS)

    assert result["reason"] == "transcript_lookup_changed"
    assert [query["security_id"] for query in queries] == ["ISSR", "SECOND"]
    assert fetches == []


def test_refused_lookup_never_authorizes_et(exact_query, arguments):
    transport, queries, fetches = exact_query
    arguments["identity"]["security_id"] = "SECOND"

    assert transport.lookup_exact(**arguments)["status"] == "blocked"
    result = transport.acquire_exact(**arguments, acquisition_limits=LIMITS)

    assert result["reason"] == "transcript_lookup_changed"
    assert len(queries) == 2
    assert fetches == []
