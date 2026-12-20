"""Offline FF consumer tests from ET main@4924d570 frozen producer goldens."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from filing_fetch.transcripts.et_v2_contract import ETContractError, normalize_et_v2_result


GOLDEN = Path(__file__).parent / "fixtures" / "et_s0b"
MANIFEST_SHA = "2b098b1f53b5d347671ddeda9aa7f8eabb08ca97b539ccbdddf7b3699e7f5453"


def fixture(name: str) -> dict:
    path = GOLDEN / name
    manifest = json.loads((GOLDEN / "manifest.json").read_text(encoding="utf-8"))
    record = manifest["files"][name]
    payload = path.read_bytes()
    assert len(payload) == record["bytes"]
    assert hashlib.sha256(payload).hexdigest() == record["sha256"]
    return json.loads(payload)


def test_producer_manifest_is_exact_frozen_et_commit() -> None:
    assert hashlib.sha256((GOLDEN / "manifest.json").read_bytes()).hexdigest() == MANIFEST_SHA


def test_fmp_fetched_golden_keeps_unverified_as_of_diagnostic() -> None:
    request = fixture("fmp_v2.request.json")
    result = fixture("fmp_v2.fetched.json")
    assert len(result) == 26
    assert "published_date" not in result
    parsed = normalize_et_v2_result(result, request)
    assert parsed["status"] == "fetched"
    assert parsed["producer_result"] is result
    assert parsed["publication_date"] is None
    assert parsed["as_of_cutoff_verified"] is False
    assert parsed["fiscal_period"] == "2026-Q3"
    assert parsed["provider_payload_sha256"] == result["provider_payload_sha256"]
    assert parsed["canonical_content_sha256"] == result["canonical_content_sha256"]


@pytest.mark.parametrize(
    ("name", "status", "reason"),
    [
        ("fmp_v2.credentials_missing.json", "provider_unavailable", "provider_credentials_missing"),
        ("fmp_v2.entitlement_402.json", "provider_unavailable", "provider_entitlement_required"),
        ("fmp_v2.wrong_quarter.json", "provenance_rejected", "provider_identity_or_host"),
    ],
)
def test_fmp_negative_goldens_have_named_independent_result(
    name: str, status: str, reason: str,
) -> None:
    parsed = normalize_et_v2_result(fixture(name), fixture("fmp_v2.request.json"))
    assert parsed == {"status": status, "reason": reason}


def test_fy_only_et_negative_is_request_error_not_inferred_q4() -> None:
    parsed = normalize_et_v2_result(
        fixture("fmp_v2.fy_only_invalid.json"), fixture("fmp_v2.request.json"),
    )
    assert parsed == {"status": "request_error", "reason": "request_schema"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("request_id", "other-request"),
        ("ticker", "AAPL"),
        ("fiscal_period", "2026-Q4"),
        ("as_of_date", "2027-01-01"),
        ("as_of_cutoff_verified", True),
        ("source_url", "https://example.invalid/transcript"),
    ],
)
def test_mutated_fmp_fetched_provenance_is_rejected(field: str, value: object) -> None:
    result = copy.deepcopy(fixture("fmp_v2.fetched.json"))
    result[field] = value
    with pytest.raises(ETContractError):
        normalize_et_v2_result(result, fixture("fmp_v2.request.json"))


def test_producer_extension_fields_are_read_and_forwarded_untouched() -> None:
    """FF-G01: an added producer field is not a reason to reject the result."""
    request = fixture("fmp_v2.request.json")
    result = fixture("fmp_v2.fetched.json")
    result["producer_extension"] = {"anything": ["the", "owner", "adds"]}
    parsed = normalize_et_v2_result(result, request)
    assert parsed["status"] == "fetched"
    assert parsed["producer_result"] is result
    assert parsed["producer_result"]["producer_extension"] == {
        "anything": ["the", "owner", "adds"]
    }


def test_a_non_fmp_provider_result_is_accepted_without_the_fmp_label() -> None:
    """FF-G01: the provider is the request's value, never a hardcoded ``fmp``."""
    request = fixture("fmp_v2.request.json")
    request["provider"] = "motley_fool"
    result = fixture("fmp_v2.fetched.json")
    result["provider"] = "motley_fool"
    result["source_url"] = "https://www.fool.com/earnings/call-transcripts/2026/07/22/msft-q3-2026/"
    result["effective_url"] = result["source_url"]
    result["provider_extension"] = "kept"
    parsed = normalize_et_v2_result(result, request)
    assert parsed["status"] == "fetched"
    assert parsed["producer_result"]["provider"] == "motley_fool"


def test_a_provider_that_contradicts_the_request_is_still_rejected() -> None:
    request = fixture("fmp_v2.request.json")
    result = fixture("fmp_v2.fetched.json")
    result["provider"] = "motley_fool"
    with pytest.raises(ETContractError):
        normalize_et_v2_result(result, request)



def _not_found_receipt(diagnostic=None):
    request = fixture("fmp_v2.request.json")
    result = {"schema_version": "earnings-transcript-result/2", "request_id": request["request_id"],
              "status": "not_found", "provider": "fmp", "fiscal_period": "2026-Q3",
              "candidate_count": 0}
    if diagnostic is not None:
        result["error_code"] = diagnostic
    return request, result


@pytest.mark.parametrize("diagnostic,reason", [
    (None, "exact_transcript_missing"),
    ("call_after_as_of", "call_after_as_of"),
    ("publication_after_as_of", "publication_after_as_of"),
])
def test_not_found_consumer_contract_preserves_optional_date_diagnostic(diagnostic, reason):
    request, result = _not_found_receipt(diagnostic)
    original = copy.deepcopy(result)
    assert normalize_et_v2_result(result, request) == {"status": "not_found", "reason": reason}
    assert result == original


@pytest.mark.parametrize("field,value", [
    ("request_id", "unrelated-request"), ("provider", "unrelated-provider"),
    ("fiscal_period", "2026-Q4"), ("candidate_count", 1), ("candidate_count", True),
    ("error_code", "child_free_text_never_public"), ("error_code", ["call_after_as_of"]),
])
def test_not_found_consumer_contract_rejects_invalid_binding_or_unknown_diagnostic(field, value):
    request, result = _not_found_receipt("call_after_as_of")
    result[field] = value
    with pytest.raises(ETContractError):
        normalize_et_v2_result(result, request)


def test_not_found_consumer_contract_forwards_an_added_field() -> None:
    """FF-G01: the missing-result reader tolerates an owner-added field."""
    request, result = _not_found_receipt("call_after_as_of")
    result["producer_extension"] = "kept"
    result["reason"] = "not_a_diagnostic_boundary"
    assert normalize_et_v2_result(result, request) == {
        "status": "not_found", "reason": "call_after_as_of",
    }
