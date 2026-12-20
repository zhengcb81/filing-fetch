"""The thin client forwards owner canonical annotations without stripping keys.

company-wiki statement rows carry ``canonical_metric_id`` / ``canonical_unit``
/ ``canonical_preference`` / ``canonical_period_kind`` /
``canonical_fiscal_year`` / ``mapping_version`` (Card 3B). The FF statements
thin client is byte-honest transport: new owner row keys must reach the
caller untouched, and the request gate must not reject the fields consumers
stop sending (``fields`` is now optional on the reuse path).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import filing_fetch.statements.ff_financial_statements as ff_financial_statements  # noqa: E402
from filing_fetch.transport.filing_contracts import FilingFetchError  # noqa: E402

ENVELOPE = {
    "schema_version": "financial-statements-response/1",
    "status": "complete",
    "company_identity": {"canonical_name": "中国平安", "market": "CN",
                         "exchange": "SSE", "security_id": "601318"},
    "statements": [
        {
            "statement_type": "income_statement",
            "status": "complete",
            "provider": "sina_finance",
            "reports": [
                {
                    "statement_version_id": "fsv-x",
                    "period_end": "2025-12-31",
                    "period_kind": "annual",
                    "rows": [
                        {
                            "row_ordinal": 1,
                            "provider_field": "BIZINCO",
                            "value_decimal": "1050506000000",
                            "value_kind": "numeric",
                            "json_pointer": "/result/data/report_list/20251231/data/1/item_value",
                            "canonical_metric_id": "revenue_total",
                            "canonical_unit": "currency",
                            "canonical_preference": 1,
                            "canonical_period_kind": "FY",
                            "canonical_fiscal_year": 2025,
                            "mapping_version": "cwp-canonical-statements/1",
                        },
                        {
                            "row_ordinal": 2,
                            "provider_field": "UNMAPPED_FIELD",
                            "value_decimal": "7",
                            "value_kind": "numeric",
                            "json_pointer": "/result/data/report_list/20251231/data/2/item_value",
                            "canonical_metric_id": None,
                            "canonical_unit": None,
                            "canonical_preference": None,
                            "canonical_period_kind": "FY",
                            "canonical_fiscal_year": 2025,
                            "mapping_version": "cwp-canonical-statements/1",
                        },
                    ],
                }
            ],
        }
    ],
    "usage": {"http_requests": 0, "response_bytes": 0, "cost_usd": "0.00"},
    "retrieved_at": "2026-12-20T00:00:00Z",
}

REQUEST = {
    "schema_version": "financial-statements-request/1",
    "company_query": "601318",
    "market": "CN",
    "statements": ["income_statement"],
    "as_of_date": "2026-12-20",
    "intent": "reuse_only",
}


def _wiki_root(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    (root / "config").mkdir(parents=True)
    (root / "config" / "source_catalog.yaml").write_text(
        "schema_version: '1.0'\ncatalog_dir: '${PROJECT_ROOT}/.source_catalog'\n"
        "roots:\n  - root_id: company_raw\n    kind: company_raw\n    path: companies\n",
        encoding="utf-8",
    )
    (root / "companies").mkdir(exist_ok=True)
    launcher = tmp_path / "company_wiki.json"
    launcher.write_text(
        json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}, ensure_ascii=False),
        encoding="utf-8",
    )
    return launcher


def test_canonical_row_keys_survive_the_thin_client(tmp_path):
    config = _wiki_root(tmp_path)
    with patch.object(
        ff_financial_statements, "_run_bounded_json",
        return_value=(json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"), b"", 0),
    ):
        envelope = ff_financial_statements.fetch_statements(
            config_path=config, request=REQUEST, timeout_seconds=60
        )
    rows = envelope["statements"][0]["reports"][0]["rows"]
    assert rows[0]["canonical_metric_id"] == "revenue_total"
    assert rows[0]["canonical_unit"] == "currency"
    assert rows[0]["canonical_preference"] == 1
    assert rows[0]["canonical_period_kind"] == "FY"
    assert rows[0]["canonical_fiscal_year"] == 2025
    assert rows[0]["mapping_version"] == "cwp-canonical-statements/1"
    # The unmapped row is forwarded verbatim with its null canonical slot.
    assert rows[1]["canonical_metric_id"] is None
    assert rows[1]["provider_field"] == "UNMAPPED_FIELD"


def test_request_without_fields_is_forwarded_untouched(tmp_path):
    config = _wiki_root(tmp_path)
    with patch.object(
        ff_financial_statements, "_run_bounded_json",
        return_value=(json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"), b"", 0),
    ) as transport:
        ff_financial_statements.fetch_statements(
            config_path=config, request=dict(REQUEST), timeout_seconds=60
        )
    sent = json.loads(transport.call_args.kwargs["input_bytes"])
    assert "fields" not in sent
    assert sent["statements"] == ["income_statement"]


def test_domain_validation_stays_with_cwp_and_passes_through(tmp_path):
    """A CWP-owned refusal (unknown field) rides the request_error envelope."""
    config = _wiki_root(tmp_path)
    refusal = {
        "schema_version": "financial-statements-response/1",
        "status": "request_error",
        "error": "unknown request fields: ['bogus']",
    }
    from filing_fetch.transport.ff_process_transport import ChildFailed

    failure = ChildFailed(
        "child exited 2", returncode=2,
        stdout=json.dumps(refusal, ensure_ascii=False).encode("utf-8"),
        stderr=b"",
    )
    with patch.object(ff_financial_statements, "_run_bounded_json", side_effect=failure):
        envelope = ff_financial_statements.fetch_statements(
            config_path=config,
            request={**REQUEST, "bogus": "rejected by the owner, not the thin client"},
            timeout_seconds=60,
        )
    assert envelope["status"] == "request_error"
    assert "unknown request fields" in envelope["error"]


def test_transport_gate_still_refuses_bad_markets_and_lists():
    for bad in (
        {**REQUEST, "market": "JP"},
        {**REQUEST, "statements": "income_statement"},
        {**REQUEST, "report_types": ["annual", "oops"]},
    ):
        try:
            ff_financial_statements.validate_request(bad)
        except FilingFetchError as error:
            assert error.code == "request_error"
        else:  # pragma: no cover - guards the guard
            raise AssertionError(f"expected refusal: {bad}")
    ff_financial_statements.validate_request(dict(REQUEST))
