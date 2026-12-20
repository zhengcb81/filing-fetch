"""Unified 32-vector adversarial redaction compliance + 4 benign controls (RC-06)."""

from __future__ import annotations

from filing_fetch.transport.ff_redaction import redact_diagnostic, redact_text as raw_redact_text
from filing_fetch.transport.ff_runtime_log import redact_text
from tools.anti_trick_gate_spec.compliance_redaction import (
    BENIGN_CASES,
    REDACTION_VECTORS,
    assert_redaction_compliance,
)


def test_runtime_log_redactor_passes_32_vector_compliance_suite() -> None:
    assert len(REDACTION_VECTORS) == 32
    assert len(BENIGN_CASES) == 4
    report = assert_redaction_compliance(redact_text)
    assert report.passed is True
    assert report.passed_vectors == 32
    assert report.passed_benign == 4
    assert redact_text is raw_redact_text


def test_redact_diagnostic_scrubs_nested_credentials_without_corrupting_counters() -> None:
    payload = {
        "headers": {
            "Authorization": "Bearer synth_nested_bearer_999",
            "Cookie": "sid=synth_nested_cookie_888",
            "X-API-Key": "synth_nested_xapi_777",
        },
        "error": "RuntimeError: https://u:synth_url_pwd_666@api.example.invalid failed token=synth_tok_555",
        "metrics": {
            "token_count": 4096,
            "max_tokens": 8192,
            "note": "Basic earnings per share rose 12% in Q3 2026.",
        },
    }
    redacted = redact_diagnostic(payload)
    serialized = repr(redacted)
    for forbidden in (
        "synth_nested_bearer_999",
        "synth_nested_cookie_888",
        "synth_nested_xapi_777",
        "synth_url_pwd_666",
        "synth_tok_555",
    ):
        assert forbidden not in serialized
    assert redacted["metrics"]["token_count"] == 4096
    assert redacted["metrics"]["max_tokens"] == 8192
    assert redacted["metrics"]["note"] == "Basic earnings per share rose 12% in Q3 2026."
