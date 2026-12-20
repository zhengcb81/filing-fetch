"""Neutral RED: FF fetch_statements thin client contract (stubbed transport)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import filing_fetch.statements.ff_financial_statements as ff_financial_statements  # noqa: E402
import filing_fetch.statements.ff_statement_usecase as ff_statement_usecase  # noqa: E402
from filing_fetch.transport.filing_contracts import FilingFetchError  # noqa: E402

ENVELOPE = {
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
            "coverage": {"observed_periods": 36, "pages": 4},
            "usage": {"http_requests": 5, "response_bytes": 196351, "cost_usd": "0.00"},
            "reports": [],
        }
    ],
    "usage": {"http_requests": 5, "response_bytes": 196351, "cost_usd": "0.00"},
    "retrieved_at": "2026-10-25T13:00:00Z",
}

REQUEST = {
    "schema_version": "financial-statements-request/1",
    "company_query": "中微公司",
    "market": "CN",
    "statements": ["income_statement"],
    "report_types": ["annual", "semi_annual", "q1", "q3"],
    "period_end_from": "2016-01-01",
    "period_end_to": "2026-06-30",
    "knowledge_mode": "current_snapshot",
    "as_of_date": "2026-10-25",
    "intent": "fetch_if_missing",
    "acquisition_limits": {
        "max_bytes": 8000000,
        "timeout_seconds": 60,
        "max_cost_usd": "0.00",
    },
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
        json.dumps(
            {"schema_version": "1.0", "company_wiki_root": str(root)}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    return launcher


def _completed(stdout: dict, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=json.dumps(stdout, ensure_ascii=False).encode("utf-8"),
        stderr=b"",
    )


class TestThinClientContract:
    @pytest.mark.parametrize("omitted", [("statements",), ("report_types",), ("statements", "report_types")])
    def test_omitted_optional_lists_are_forwarded_without_inventing_defaults(self, tmp_path, omitted):
        config = _wiki_root(tmp_path)
        request = {key: value for key, value in REQUEST.items() if key not in omitted}
        with patch.object(ff_financial_statements, "_run_bounded_json",
            return_value=(json.dumps(ENVELOPE).encode(), b"", 0)) as transport:
            ff_financial_statements.fetch_statements(config_path=config, request=request)
        assert json.loads(transport.call_args.kwargs["input_bytes"]) == request

    @pytest.mark.parametrize("field", ["statements", "report_types"])
    @pytest.mark.parametrize("bad", [None, "annual", (), []])
    def test_explicit_invalid_list_is_not_treated_as_omitted(self, field, bad):
        with pytest.raises(FilingFetchError, match="non-empty list"):
            ff_financial_statements.validate_request({**REQUEST, field: bad})

    def test_command_targets_cwp_financial_statements_cli(self, tmp_path):
        config = _wiki_root(tmp_path)
        captured: dict = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            captured["kwargs"] = kwargs
            return (
                json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"),
                b"",
                0,
            )

        with patch.object(ff_financial_statements, "_run_bounded_json", side_effect=fake_run):
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=REQUEST, timeout_seconds=60
            )
        assert envelope["status"] == "complete"
        command = captured["command"]
        assert command[0] == sys.executable
        assert command[command.index("-m") + 1] == (
            "company_wiki.source_catalog.financial_statements.cli"
        )
        assert "--wiki-root" in command
        wiki = Path(command[command.index("--wiki-root") + 1])
        assert (wiki / "config" / "source_catalog.yaml").is_file()

    def test_request_travels_on_stdin_and_response_passthrough(self, tmp_path):
        config = _wiki_root(tmp_path)
        with patch.object(
            ff_financial_statements,
            "_run_bounded_json",
            return_value=(
                json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"),
                b"",
                0,
            ),
        ) as mock_run:
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=REQUEST, timeout_seconds=60
            )
        sent = mock_run.call_args.kwargs.get("input_bytes")
        assert json.loads(sent.decode("utf-8")) == REQUEST
        assert envelope["schema_version"] == "financial-statements-response/1"

    def test_invalid_request_raises_request_error(self, tmp_path):
        config = _wiki_root(tmp_path)
        with pytest.raises(FilingFetchError) as excinfo:
            ff_financial_statements.fetch_statements(
                config_path=config,
                request=dict(REQUEST, statements=["bogus"]),
                timeout_seconds=60,
            )
        assert excinfo.value.code == "request_error"

    def test_reuse_only_without_limits_is_valid_locally(self, tmp_path):
        config = _wiki_root(tmp_path)
        request = dict(REQUEST, intent="reuse_only")
        request.pop("acquisition_limits")
        with patch.object(
            ff_financial_statements,
            "_run_bounded_json",
            return_value=(
                json.dumps(dict(ENVELOPE, status="not_found"), ensure_ascii=False).encode("utf-8"),
                b"",
                0,
            ),
        ):
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=request, timeout_seconds=60
            )
        assert envelope["status"] == "not_found"

    def test_cwp_child_failure_maps_to_upstream_error(self, tmp_path):
        config = _wiki_root(tmp_path)
        with patch.object(
            ff_financial_statements,
            "_run_bounded_json",
            side_effect=FilingFetchError("child failed", code="upstream_error"),
        ):
            with pytest.raises(FilingFetchError) as excinfo:
                ff_financial_statements.fetch_statements(
                    config_path=config, request=REQUEST, timeout_seconds=60
                )
        assert excinfo.value.code == "upstream_error"

    def test_unknown_response_schema_is_rejected(self, tmp_path):
        config = _wiki_root(tmp_path)
        bogus = dict(ENVELOPE, schema_version="financial-statements-response/9")
        with patch.object(
            ff_financial_statements,
            "_run_bounded_json",
            return_value=(
                json.dumps(bogus, ensure_ascii=False).encode("utf-8"), b"", 0
            ),
        ):
            with pytest.raises(FilingFetchError):
                ff_financial_statements.fetch_statements(
                    config_path=config, request=REQUEST, timeout_seconds=60
                )


class TestCliMain:
    def _run_main(self, tmp_path, request, extra=(), stdin=True):
        argv = ["--config", str(_wiki_root(tmp_path)), *extra]
        if stdin:
            stdin_text = json.dumps(request, ensure_ascii=False)
        else:
            request_file = tmp_path / "request.json"
            request_file.write_text(
                json.dumps(request, ensure_ascii=False), encoding="utf-8"
            )
            argv += ["--request-file", str(request_file)]
            stdin_text = None
        from filing_fetch.statements.fetch_statements import main

        buffer = io.StringIO()
        with patch.object(
            ff_financial_statements,
            "_run_bounded_json",
            return_value=(
                json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"), b"", 0
            ),
        ):
            if stdin_text is not None:
                with patch("sys.stdin", io.StringIO(stdin_text)):
                    with patch("sys.stdout", buffer):
                        code = main(argv)
            else:
                with patch("sys.stdout", buffer):
                    code = main(argv)
        return code, json.loads(buffer.getvalue())

    def test_main_success_envelope_exit_zero(self, tmp_path):
        code, payload = self._run_main(tmp_path, REQUEST)
        assert code == 0
        assert payload["schema_version"] == "financial-statements-response/1"

    def test_main_request_file_mode(self, tmp_path):
        code, payload = self._run_main(tmp_path, REQUEST, stdin=False)
        assert code == 0
        assert payload["status"] == "complete"

    def test_main_invalid_request_exits_two(self, tmp_path):
        code, payload = self._run_main(tmp_path, dict(REQUEST, market="XX"))
        assert code == 2
        assert payload["status"] == "request_error"


class TestReviewFixRegressions:
    def test_cwp_request_error_envelope_passes_through(self, tmp_path):
        # W19-R3: a CWP-side request_error keeps its status and exit 2 rather
        # than being relabeled upstream_error/retryable.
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
        with patch.object(
            ff_financial_statements, "_run_bounded_json", side_effect=failure
        ):
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=REQUEST, timeout_seconds=60
            )
        assert envelope["status"] == "request_error"

    def test_main_exit_two_for_pass_through_request_error(self, tmp_path):
        import io

        from filing_fetch.transport.ff_process_transport import ChildFailed

        from filing_fetch.statements.fetch_statements import main

        refusal = {
            "schema_version": "financial-statements-response/1",
            "status": "request_error",
            "error": "nope",
        }
        failure = ChildFailed(
            "child exited 2", returncode=2,
            stdout=json.dumps(refusal, ensure_ascii=False).encode("utf-8"),
            stderr=b"",
        )
        buffer = io.StringIO()
        with patch.object(
            ff_financial_statements, "_run_bounded_json", side_effect=failure
        ):
            with patch("sys.stdin", io.StringIO(json.dumps(REQUEST))):
                with patch("sys.stdout", buffer):
                    code = main(["--config", str(_wiki_root(tmp_path))])
        assert code == 2
        assert json.loads(buffer.getvalue())["status"] == "request_error"

    def test_fields_and_continuation_are_accepted(self, tmp_path):
        config = _wiki_root(tmp_path)
        request = dict(REQUEST, fields=["BASICEPS"], continuation="fsv-abc:77")
        with patch.object(
            ff_financial_statements,
            "_run_bounded_json",
            return_value=(
                json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"), b"", 0
            ),
        ):
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=request, timeout_seconds=60
            )
        assert envelope["status"] == "complete"


class TestMarketAcceptance:
    """market=CN/US/HK ride the same wire contract; unknown markets stay refused."""

    def test_supported_markets_constant_is_reexported(self):
        assert ff_statement_usecase.SUPPORTED_MARKETS == ("CN", "US", "HK")
        assert ff_financial_statements.SUPPORTED_MARKETS == ("CN", "US", "HK")
        assert "SUPPORTED_MARKETS" in ff_financial_statements.__all__

    def test_validate_request_accepts_cn(self):
        ff_financial_statements.validate_request(dict(REQUEST, market="CN"))
        without_market = {k: v for k, v in REQUEST.items() if k != "market"}
        ff_financial_statements.validate_request(without_market)

    def test_validate_request_accepts_us(self):
        ff_financial_statements.validate_request(
            dict(REQUEST, market="US", company_query="MSFT")
        )

    @pytest.mark.parametrize("ticker", ["00700", "09988"])
    def test_validate_request_accepts_hk(self, ticker):
        ff_financial_statements.validate_request(
            dict(REQUEST, market="HK", company_query=ticker)
        )

    @pytest.mark.parametrize("market", ["JP", "XX", "", "cn", "hk", "us", None])
    def test_validate_request_still_refuses_unknown_markets(self, market):
        with pytest.raises(FilingFetchError) as excinfo:
            ff_financial_statements.validate_request(dict(REQUEST, market=market))
        assert excinfo.value.code == "request_error"
        message = str(excinfo.value)
        for supported in ("CN", "US", "HK"):
            assert supported in message

    def test_us_request_is_forwarded_to_the_cwp_child(self, tmp_path):
        config = _wiki_root(tmp_path)
        seen: dict = {}

        def transport(command, *, timeout_seconds, input_bytes, **kwargs):
            seen["request"] = json.loads(input_bytes.decode("utf-8"))
            return (
                json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"),
                b"",
                0,
            )

        request = dict(REQUEST, market="US", company_query="MSFT")
        with patch.object(
            ff_financial_statements, "_run_bounded_json", side_effect=transport
        ):
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=request, timeout_seconds=60
            )
        assert seen["request"]["market"] == "US"
        assert seen["request"]["company_query"] == "MSFT"
        assert envelope["status"] == "complete"

    @pytest.mark.parametrize("ticker", ["00700", "09988"])
    def test_hk_request_is_forwarded_to_the_cwp_child(self, tmp_path, ticker):
        config = _wiki_root(tmp_path)
        seen: dict = {}

        def transport(command, *, timeout_seconds, input_bytes, **kwargs):
            seen["request"] = json.loads(input_bytes.decode("utf-8"))
            return (
                json.dumps(ENVELOPE, ensure_ascii=False).encode("utf-8"),
                b"",
                0,
            )

        request = dict(REQUEST, market="HK", company_query=ticker)
        with patch.object(
            ff_financial_statements, "_run_bounded_json", side_effect=transport
        ):
            envelope = ff_financial_statements.fetch_statements(
                config_path=config, request=request, timeout_seconds=60
            )
        assert seen["request"]["market"] == "HK"
        assert seen["request"]["company_query"] == ticker
        assert envelope["status"] == "complete"
