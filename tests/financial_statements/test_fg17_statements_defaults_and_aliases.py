"""FG-17 regressions: quarterly report_types alias and safe reuse_only default intent."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

import filing_fetch.statements.fetch_statements as fetch_statements_cli
import filing_fetch.statements.ff_financial_statements as ff_financial_statements
import filing_fetch.statements.ff_statement_usecase as ff_statement_usecase
from filing_fetch.jobs.ff_job_contracts import FFJobError, validate_submit_body
from filing_fetch.jobs.ff_job_runner import run_job
from filing_fetch.jobs.ff_job_spend_contract import (
    declared_free_source,
    job_intent,
    job_spend_intent,
)
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.public_read import FilingFetchReadClient
from filing_fetch.transport.ff_errors import FilingFetchError


ENVELOPE: dict[str, Any] = {
    "schema_version": "financial-statements-response/1",
    "status": "complete",
    "company_identity": {
        "canonical_name": "中微公司",
        "market": "CN",
        "exchange": "SSE",
        "security_id": "688012",
    },
    "statements": [
        {
            "statement_type": "income_statement",
            "status": "complete",
            "provider": "sina_finance",
            "knowledge_mode": "current_snapshot",
            "point_in_time_quality": "current_snapshot",
            "coverage": {"observed_periods": 4, "pages": 1},
            "usage": {"http_requests": 0, "response_bytes": 0, "cost_usd": "0.00"},
            "reports": [],
        }
    ],
    "usage": {"http_requests": 0, "response_bytes": 0, "cost_usd": "0.00"},
    "retrieved_at": "2026-12-29T00:00:00Z",
}

MINIMAL_REQUEST: dict[str, Any] = {
    "schema_version": "financial-statements-request/1",
    "company_query": "688012",
    "market": "CN",
    "statements": ["income_statement"],
    "report_types": ["annual", "semi_annual", "quarterly"],
    "as_of_date": "2026-12-29",
}


def _wiki_checkout(tmp_path: Path) -> tuple[Path, Path]:
    wiki_root = tmp_path / "wiki"
    (wiki_root / "config").mkdir(parents=True)
    (wiki_root / "config" / "source_catalog.yaml").write_text(
        "schema_version: '1.0'\ncatalog_dir: '${PROJECT_ROOT}/.source_catalog'\n"
        "roots:\n  - root_id: company_raw\n    kind: company_raw\n    path: companies\n",
        encoding="utf-8",
    )
    (wiki_root / "companies").mkdir(exist_ok=True)
    module_path = wiki_root / "src" / "company_wiki" / "public_read.py"
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text("# fixture checkout marker\n", encoding="utf-8")
    launcher = tmp_path / "company_wiki.json"
    launcher.write_text(
        json.dumps(
            {"schema_version": "1.0", "company_wiki_root": str(wiki_root)},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return wiki_root, launcher


def test_fg17_constants_are_exported() -> None:
    assert ff_statement_usecase.REPORT_TYPES == ("annual", "semi_annual", "q1", "q3")
    assert ff_statement_usecase.REPORT_TYPE_ALIASES == {"quarterly": ("q1", "q3")}
    assert ff_statement_usecase.DEFAULT_INTENT == "reuse_only"
    assert ff_financial_statements.REPORT_TYPE_ALIASES == {"quarterly": ("q1", "q3")}
    assert ff_financial_statements.DEFAULT_INTENT == "reuse_only"
    assert "REPORT_TYPE_ALIASES" in ff_financial_statements.__all__
    assert "DEFAULT_INTENT" in ff_financial_statements.__all__


@pytest.mark.parametrize(
    "report_types",
    [
        ["annual", "semi_annual", "quarterly"],
        ["quarterly"],
        ["annual", "quarterly", "q1", "q3"],
    ],
)
def test_fg17_validate_request_accepts_quarterly_alias(
    report_types: list[str],
) -> None:
    request = {**MINIMAL_REQUEST, "report_types": list(report_types)}
    validated = ff_statement_usecase.validate_request(request)
    assert validated is request
    assert validated["report_types"] == report_types


@pytest.mark.parametrize(
    "bad_report_types",
    [
        ["annual", "oops"],
        ["quarterly", "bogus"],
        ["q2"],
        ["q4"],
        [{}],
    ],
)
def test_fg17_validate_request_rejects_unknown_report_types(
    bad_report_types: list[Any],
) -> None:
    with pytest.raises(FilingFetchError, match="unsupported report_types") as caught:
        ff_statement_usecase.validate_request(
            {**MINIMAL_REQUEST, "report_types": bad_report_types}
        )
    assert caught.value.code == "request_error"


@pytest.mark.parametrize("bad_value", [[], None, "quarterly", ()])
def test_fg17_validate_request_rejects_empty_or_non_list_report_types(
    bad_value: Any,
) -> None:
    with pytest.raises(FilingFetchError, match="report_types must be a non-empty list") as caught:
        ff_statement_usecase.validate_request(
            {**MINIMAL_REQUEST, "report_types": bad_value}
        )
    assert caught.value.code == "request_error"


def test_fg17_fetch_statements_and_cli_accept_omitted_intent_and_quarterly(
    tmp_path: Path,
) -> None:
    _, config = _wiki_checkout(tmp_path)
    seen: list[dict[str, Any]] = []

    def fake_transport(
        command: list[str], *, input_bytes: bytes, **kwargs: Any,
    ) -> tuple[bytes, bytes, int]:
        seen.append(json.loads(input_bytes.decode("utf-8")))
        return json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"), b"", 0

    with patch.object(ff_financial_statements, "_run_bounded_json", side_effect=fake_transport):
        envelope = ff_financial_statements.fetch_statements(
            config_path=config, request=dict(MINIMAL_REQUEST), timeout_seconds=30
        )
    assert envelope["status"] == "complete"
    assert seen[-1] == MINIMAL_REQUEST
    assert "intent" not in seen[-1]
    assert "acquisition_limits" not in seen[-1]

    stdout = io.StringIO()
    with (
        patch.object(ff_financial_statements, "_run_bounded_json", side_effect=fake_transport),
        patch("sys.stdin", io.StringIO(json.dumps(MINIMAL_REQUEST, ensure_ascii=False))),
        patch("sys.stdout", stdout),
    ):
        exit_code = fetch_statements_cli.main(["--config", str(config)])
    assert exit_code == 0
    assert json.loads(stdout.getvalue())["status"] == "complete"
    assert seen[-1]["report_types"] == ["annual", "semi_annual", "quarterly"]


def test_fg17_job_classification_and_execution_default_omitted_intent_to_reuse_only(
    tmp_path: Path,
) -> None:
    assert job_intent("statements.acquire", MINIMAL_REQUEST) == "reuse_only"
    assert job_spend_intent("statements.acquire", MINIMAL_REQUEST) == "reuse_only"
    assert declared_free_source({"kind": "statements.acquire", "request": MINIMAL_REQUEST}) is False

    submission = {
        "schema_version": "ff-job/1",
        "command_id": "cmd-fg17-reuse",
        "kind": "statements.acquire",
        "idempotency_key": "fg17-omitted-intent",
        "request": dict(MINIMAL_REQUEST),
    }
    validated = validate_submit_body(submission)
    assert validated["request"]["report_types"] == ["annual", "semi_annual", "quarterly"]

    store = JobStore(tmp_path / "jobs")
    record, replayed = store.create_job(validated, command_id="cmd-fg17-reuse")
    assert not replayed
    assert record["intent"] == "reuse_only"

    with patch.object(
        ff_financial_statements, "fetch_statements", return_value=dict(ENVELOPE)
    ):
        landed, executed = run_job(
            store, record["owner_job_id"], config_path=None, timeout_seconds=30
        )
    assert executed is True
    assert landed["status"] == "succeeded"
    assert landed["intent"] == "reuse_only"
    assert landed["cost"] is None
    assert landed["cost_state"] == "not_applicable"


@pytest.mark.parametrize("intent", ["fetch_if_missing", "refresh"])
def test_fg17_explicit_fetching_intents_keep_spend_and_fee_checks(intent: str) -> None:
    limits = {"max_bytes": 1000, "timeout_seconds": 15, "max_cost_usd": "0.00"}
    request = {**MINIMAL_REQUEST, "intent": intent, "acquisition_limits": limits}
    assert job_intent("statements.acquire", request) == intent
    assert job_spend_intent("statements.acquire", request) == intent
    assert declared_free_source({"kind": "statements.acquire", "request": request}) is True

    valid_body = {
        "schema_version": "ff-job/1",
        "command_id": f"cmd-{intent}",
        "kind": "statements.acquire",
        "idempotency_key": f"fg17-{intent}",
        "request": request,
    }
    assert validate_submit_body(valid_body)["request"]["intent"] == intent

    bad_fee_body = {
        **valid_body,
        "request": {
            **request,
            "acquisition_limits": {**limits, "max_cost_usd": "not-a-fee"},
        },
    }
    with pytest.raises(FFJobError) as caught:
        validate_submit_body(bad_fee_body)
    assert caught.value.code == "request_error"


def test_fg17_public_read_omitted_intent_is_reuse_only_and_rejects_fetching_intents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wiki_root, _ = _wiki_checkout(tmp_path)
    owner_root = tmp_path / "owner"
    observed: list[dict[str, Any]] = []

    class SpyCatalogReadClient:
        def __init__(self, config_path: Path) -> None:
            self._config_path = config_path

        def query_statements(self, request: dict[str, Any]) -> dict[str, Any]:
            observed.append(dict(request))
            return dict(ENVELOPE)

    fake_module = ModuleType("company_wiki.public_read")
    fake_module.__file__ = str(wiki_root / "src" / "company_wiki" / "public_read.py")
    fake_module.CatalogReadClient = SpyCatalogReadClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "company_wiki.public_read", fake_module)

    client = FilingFetchReadClient(owner_root, wiki_root=wiki_root)
    result = client.query_statements(MINIMAL_REQUEST)
    assert result["status"] == "complete"
    assert observed == [{**MINIMAL_REQUEST, "intent": "reuse_only"}]

    # Fallback path (when company_wiki.public_read is absent) also normalizes to reuse_only.
    monkeypatch.setitem(sys.modules, "company_wiki.public_read", None)
    captured_fallback: list[dict[str, Any]] = []

    def fake_bounded(
        command: list[str], *, input_bytes: bytes, **kwargs: Any,
    ) -> tuple[bytes, bytes, int]:
        captured_fallback.append(json.loads(input_bytes.decode("utf-8")))
        return json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"), b"", 0

    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", fake_bounded)
    fallback_result = client.query_statements(MINIMAL_REQUEST)
    assert fallback_result["status"] == "complete"
    assert captured_fallback == [{**MINIMAL_REQUEST, "intent": "reuse_only"}]

    for disallowed in ("fetch_if_missing", "refresh", None, ""):
        with pytest.raises(ValueError, match="reuse_only"):
            client.query_statements({**MINIMAL_REQUEST, "intent": disallowed})
