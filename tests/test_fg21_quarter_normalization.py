"""FG-21b regression tests: shorthand quarter / fiscal_quarter (1..4) must
normalize cleanly into canonical fiscal_period ('Q1'..'Q4') instead of being
silently ignored."""

from __future__ import annotations

import pytest

from filing_fetch.domain.filing_request import validate_request
from filing_fetch.transport.ff_errors import FilingFetchError


def _base_request(**overrides):
    req = {
        "schema_version": "2.0",
        "company_query": "MSFT",
        "market": "US",
        "document_kind": "quarterly_report",
        "fiscal_year": 2027,
        "as_of_date": "2026-12-29",
        "filing_intent": "reuse_only",
    }
    req.update(overrides)
    return req


@pytest.mark.parametrize("key", ["quarter", "fiscal_quarter"])
@pytest.mark.parametrize("q", [1, 2, 3, 4])
def test_shorthand_quarter_normalizes_to_fiscal_period(key: str, q: int):
    req = _base_request(**{key: q})
    validate_request(req)
    assert req["fiscal_period"] == f"Q{q}"


def test_matching_quarter_and_fiscal_period_succeeds():
    req = _base_request(quarter=1, fiscal_period="Q1")
    validate_request(req)
    assert req["fiscal_period"] == "Q1"


def test_conflicting_quarter_and_fiscal_period_raises():
    req = _base_request(quarter=2, fiscal_period="Q1")
    with pytest.raises(FilingFetchError, match="conflicts with fiscal_period"):
        validate_request(req)


@pytest.mark.parametrize("bad_q", [0, 5, -1, True, "Q1", 1.5])
def test_invalid_quarter_raises_request_error(bad_q):
    req = _base_request(quarter=bad_q)
    with pytest.raises(FilingFetchError, match="must be an integer in 1..4"):
        validate_request(req)
