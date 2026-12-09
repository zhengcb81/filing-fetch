"""D1: real main-chain wire protocol, immutable original, replay and companion views.

Every case drives the published CLI as its own process, loads configuration
through the product, and reaches a ``127.0.0.1:0`` provider double through the
declared adapter command.  The filing original written by company-wiki is read
back from disk so the SHA-256 claim is checked against bytes, not against a
JSON field the same call produced.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from e2e_support.ff_e2e import (
    LoopbackAcquisition,
    candidate,
    original_files,
    run_fetch_filing,
    run_fetch_statements,
    seed_document,
    stdout_is_one_json_object,
    v2_request,
    write_launcher_config,
    write_statements_connection_config,
)

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
SECURITY_ID = "300750"
MARKET = "CN"
TRANSCRIPT_BODY = b"CATL 2025 Q3 earnings call transcript, synthetic body.\n"
TRANSCRIPT_SIDECAR: dict[str, Any] = {
    "market": MARKET,
    "security_id": SECURITY_ID,
    "ticker": SECURITY_ID,
    "source_title": "宁德时代 2025年第三季度业绩说明会",
    "provider": "motley_fool",
    "provider_document_id": "mf:300750:2025:Q3",
    "source_url": "https://example.invalid/catl-q3-2025",
    "published_date": "2025-11-01",
    "fiscal_year": 2025,
    "fiscal_period": "Q3",
    "document_kind": "investor_call_transcript",
    "language": "zh",
}


def annual_pdf(year: int) -> bytes:
    """A real PDF with the issuer and period the catalog reads."""
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text(
            (48, 65),
            f"{ENTITY}\n证券代码：{SECURITY_ID}\n{year}年年度报告",
            fontname="china-s",
            fontsize=13,
        )
        return document.tobytes(no_new_id=True)


def downloaded_original(wiki: Any) -> tuple[str, bytes]:
    """The one stored filing original, as (relative path, bytes)."""
    originals = original_files(wiki)
    filing_only = {
        path: digest
        for path, digest in originals.items()
        if "financial_reports" in path
    }
    assert len(filing_only) == 1, filing_only
    path, digest = next(iter(filing_only.items()))
    content = (wiki.root / "companies" / path).read_bytes()
    assert hashlib.sha256(content).hexdigest() == digest
    return path, content


def statements_stub(tmp_path: Path) -> Path:
    """A statements provider double that honours the real child command contract."""
    stub = tmp_path / "statements_provider.py"
    stub.write_text(
        "import json, os, sys\n"
        "request = json.load(sys.stdin)\n"
        "log = os.environ.get('PROBE_STATEMENTS_LOG')\n"
        "root = sys.argv[sys.argv.index('--wiki-root') + 1]\n"
        "if log:\n"
        "    with open(log, 'w', encoding='utf-8') as stream:\n"
        "        stream.write(json.dumps(request, sort_keys=True))\n"
        "mode = os.environ.get('PROBE_STATEMENTS_MODE', 'complete')\n"
        "if mode == 'bad_schema':\n"
        "    envelope = {'schema_version': 'financial-statements-response/9',"
        " 'status': 'complete'}\n"
        "else:\n"
        "    envelope = {\n"
        "        'schema_version': 'financial-statements-response/1',\n"
        "        'request': request,\n"
        "        'retrieved_at': '2026-01-01T00:00:00Z',\n"
        "        'company_identity': {\n"
        "            'canonical_name': request['company_query'], 'market': 'CN',\n"
        "            'exchange': 'SZSE', 'security_id': '300750',\n"
        "        },\n"
        "        'status': 'complete',\n"
        "        'statements': [{\n"
        "            'statement': 'income_statement', 'report_type': 'annual',\n"
        "            'coverage': {'observed_periods': ['2024-12-31']},\n"
        "            'rows': [{'period_end': '2024-12-31', 'revenue': '1'}],\n"
        "        }],\n"
        "        'usage': {'http_requests': 0, 'response_bytes': 0, 'cost_usd': '0.00'},\n"
        "    }\n"
        "print(json.dumps(envelope))\n",
        encoding="utf-8",
    )
    return stub


def test_d1_download_records_immutable_sha256_and_replay_adds_zero_downloads(
    tmp_path: Path,
) -> None:
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        content = annual_pdf(2025)
        provider.state.candidates = [
            candidate(
                security_id=SECURITY_ID,
                entity=ENTITY,
                market=MARKET,
                fiscal_year=2025,
            )
        ]
        provider.state.fetch_payload = content
        wiki.scan()

        first_process = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market=MARKET, fiscal_year=2025),
            allow_download=True,
        )
        first = stdout_is_one_json_object(first_process)
        assert first_process.returncode == 0, (first, first_process.stderr)
        assert first["schema_version"] == "2.0"
        assert first["status"] == first["filing"]["status"] == "source_candidate"
        assert first["filing"]["resolution_outcome"] == "downloaded_new"
        assert first["filing"]["download_events"] == 1
        assert first["downloads"] == 1

        path, stored = downloaded_original(wiki)
        assert stored == content
        digest = hashlib.sha256(content).hexdigest()
        assert first["filing"]["source_ref"]["content_sha256"] == digest
        assert first["filing"]["source_ref"]["byte_size"] == len(content)
        assert provider.state.count("discover") == 1
        assert provider.state.count("fetch") == 1

        before = original_files(wiki)
        calls_before = provider.state.count()
        second_process = run_fetch_filing(
            wiki,
            v2_request(
                company_query=ENTITY,
                market=MARKET,
                fiscal_year=2025,
                intent="fetch_if_missing",
            ),
            allow_download=True,
        )
        second = stdout_is_one_json_object(second_process)
        assert second_process.returncode == 0, (second, second_process.stderr)
        assert second["status"] == "source_candidate"
        assert second["downloads"] == 0
        assert second["filing"]["download_events"] == 0
        assert second["filing"]["resolution_outcome"] in {
            "reused_existing", "reused_after_discovery"
        }
        assert second["filing"]["source_ref"] == first["filing"]["source_ref"]
        assert original_files(wiki) == before
        assert provider.state.count() == calls_before
        assert [name for name in before if "financial_reports" in name] == [path]


def test_d1_companion_transcript_view_is_reused_without_et_dispatch(
    tmp_path: Path,
) -> None:
    et_log = tmp_path / "et-calls.log"
    et_tool = tmp_path / "et_tool.py"
    et_tool.write_text(
        "import json, os, sys\n"
        "request = json.load(sys.stdin)\n"
        "with open(os.environ['PROBE_ET_LOG'], 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(request, sort_keys=True) + '\\n')\n"
        "raise SystemExit('the offline ET double must never run for a local call')\n",
        encoding="utf-8",
    )
    key_file = tmp_path / "fmp_key.txt"
    key_file.write_text("SYNTHETIC-OFFLINE-KEY", encoding="utf-8")

    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        provider.state.candidates = [
            candidate(
                security_id=SECURITY_ID,
                entity=ENTITY,
                market=MARKET,
                fiscal_year=2025,
            )
        ]
        provider.state.fetch_payload = annual_pdf(2025)
        wiki.scan()
        config = write_launcher_config(
            wiki,
            earnings_transcripts_tool=str(et_tool),
            fmp_api_key_file=str(key_file),
        )

        download = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market=MARKET, fiscal_year=2025),
            config=config,
            allow_download=True,
            extra_env={"PROBE_ET_LOG": str(et_log)},
        )
        assert download.returncode == 0, download.stdout
        assert json.loads(download.stdout)["downloads"] == 1
        # The call transcript enters the catalog only after the filing original
        # exists, so the companion reads a genuinely separate document class.
        transcript = seed_document(
            wiki,
            ("companies", ENTITY, "raw", "investor_relations", "transcripts"),
            "catl_2025_q3.txt",
            TRANSCRIPT_BODY,
            TRANSCRIPT_SIDECAR,
        )
        wiki.scan()

        process = run_fetch_filing(
            wiki,
            v2_request(
                company_query=ENTITY,
                market=MARKET,
                fiscal_year=2025,
                intent="reuse_only",
                companion={
                    "intent": "reuse_only",
                    "fiscal_year": 2025,
                    "fiscal_quarter": 3,
                },
            ),
            config=config,
            extra_env={"PROBE_ET_LOG": str(et_log)},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 0, (payload, process.stderr)
        filing_view = payload["filing"]
        transcript_view = payload["transcript"]
        assert filing_view["status"] == "source_candidate"
        assert payload["downloads"] == 0
        assert transcript_view["status"] == "reused", transcript_view
        assert transcript_view["provider_calls"] == 0
        assert transcript_view["provider"] == "motley_fool"
        assert transcript_view["fiscal_year"] == 2025
        assert transcript_view["fiscal_quarter"] == 3
        assert transcript_view["as_of_cutoff_verified"] is True
        assert transcript_view["publication_date"] == "2025-11-01"
        assert transcript_view["source_ref"]["content_sha256"] == hashlib.sha256(
            TRANSCRIPT_BODY
        ).hexdigest()
        # The offline ET double proves nothing was dispatched to a provider.
        assert not et_log.exists()
        assert transcript.exists()
        assert transcript.read_bytes() == TRANSCRIPT_BODY


def test_d1_statements_chain_emits_complete_envelope_and_forwards_the_request(
    tmp_path: Path,
) -> None:
    stub = statements_stub(tmp_path)
    log = tmp_path / "statements-request.json"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        config = write_statements_connection_config(wiki, stub=stub)
        before = original_files(wiki)
        request = {
            "schema_version": "financial-statements-request/1",
            "company_query": ENTITY,
            "market": "CN",
            "statements": ["income_statement", "balance_sheet", "cash_flow"],
            "report_types": ["annual"],
            "period_end_from": "2020-01-01",
            "intent": "reuse_only",
        }
        process = run_fetch_statements(
            wiki,
            request,
            config=config,
            extra_env={"PROBE_STATEMENTS_LOG": str(log)},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 0, (payload, process.stderr)
        assert payload["schema_version"] == "financial-statements-response/1"
        assert payload["status"] == "complete"
        assert payload["company_identity"]["canonical_name"] == ENTITY
        assert payload["company_identity"]["security_id"] == SECURITY_ID
        assert payload["statements"][0]["statement"] == "income_statement"
        assert payload["statements"][0]["coverage"]["observed_periods"] == ["2024-12-31"]
        assert payload["usage"]["http_requests"] == 0
        assert json.loads(log.read_text(encoding="utf-8")) == request
        # A read-only statement query never mutates stored filing originals.
        assert original_files(wiki) == before


def test_d1_statements_rejects_an_upstream_schema_violation(
    tmp_path: Path,
) -> None:
    stub = statements_stub(tmp_path)
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        config = write_statements_connection_config(wiki, stub=stub)
        process = run_fetch_statements(
            wiki,
            {
                "schema_version": "financial-statements-request/1",
                "company_query": ENTITY,
                "market": "CN",
                "intent": "reuse_only",
            },
            config=config,
            extra_env={"PROBE_STATEMENTS_MODE": "bad_schema"},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 2, (payload, process.stderr)
        assert payload["status"] == "upstream_error"
        assert "response schema_version" in payload["error"]
        assert "statements" not in payload


def test_d1_statements_request_error_precedes_child_dispatch(tmp_path: Path) -> None:
    stub = statements_stub(tmp_path)
    log = tmp_path / "not-dispatched.json"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        config = write_statements_connection_config(wiki, stub=stub)
        process = run_fetch_statements(
            wiki,
            {"schema_version": "financial-statements-request/9", "company_query": ENTITY},
            config=config,
            extra_env={"PROBE_STATEMENTS_LOG": str(log)},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 2, (payload, process.stderr)
        assert payload["status"] == "request_error"
        assert "schema_version" in payload["error"]
        assert not log.exists()
