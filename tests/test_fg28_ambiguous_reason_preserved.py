"""FG-28 regression tests: ambiguous catalog/ensure refusals must preserve the
real machine reason (e.g. multiple_local_matches /
multiple_existing_sources_match_semantic_request) in upstream_cause.code
instead of collapsing it to 'unknown'."""

from __future__ import annotations

import pytest

from filing_fetch.domain.operations import _source_operation_refusal
from filing_fetch.transport.ff_provider_cause import source_condition


@pytest.mark.parametrize(
    "reason",
    [
        "multiple_local_matches",
        "multiple_existing_sources_match_semantic_request",
        "multiple_existing_sources_match_provider_identity",
        "latest_period_or_revision_unknown",
        "reported_fiscal_year_unconfirmed",
    ],
)
def test_fg28_source_condition_preserves_ambiguous_reasons(reason: str):
    cause = source_condition("ensure", reason)
    assert cause["code"] == reason
    assert cause["operation"] == "ensure"


def test_fg28_operation_refusal_propagates_ambiguous_machine_reason():
    err = _source_operation_refusal(
        {
            "status": "ambiguous",
            "reason": "multiple_existing_sources_match_semantic_request",
            "download_events": 0,
        },
        "ensure",
        producer_exit_code=2,
    )
    assert err.code == "ambiguous"
    assert err.upstream_cause is not None
    assert err.upstream_cause["code"] == "multiple_existing_sources_match_semantic_request"
