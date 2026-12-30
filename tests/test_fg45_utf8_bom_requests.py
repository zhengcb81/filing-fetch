"""Regression tests for FG-45b: UTF-8 BOM tolerance on Windows PowerShell JSON files."""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

from filing_fetch.jobs import ff_job
from filing_fetch.statements import fetch_statements as stmt_cli
from filing_fetch.transcripts import fetch_transcript as tr_cli


def test_fg45b_fetch_statements_accepts_utf8_bom_request_file(
    tmp_path: Path, monkeypatch
) -> None:
    req_file = tmp_path / "req_bom.json"
    req_body = {
        "schema_version": "financial-statements-request/1",
        "company_query": "SNPS",
        "market": "US",
        "statements": ["income_statement"],
        "report_types": ["annual"],
        "knowledge_mode": "current_snapshot",
        "as_of_date": "2026-12-30",
        "intent": "reuse_only",
    }
    req_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(req_body).encode("utf-8"))

    seen: list[dict] = []

    def _fake_fetch(*, request: dict, **_kw):
        seen.append(request)
        return {
            "schema_version": "financial-statements-response/1",
            "status": "complete",
            "statements": [],
        }

    monkeypatch.setattr(stmt_cli, "fetch_statements", _fake_fetch)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = stmt_cli.main(
            [
                "--config",
                str(tmp_path / "cw.json"),
                "--request-file",
                str(req_file),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ]
        )
    assert rc == 0
    assert seen and seen[0]["company_query"] == "SNPS"
    assert json.loads(buf.getvalue())["status"] == "complete"


def test_fg45b_fetch_transcript_and_ff_job_accept_utf8_bom_request_file(
    tmp_path: Path, monkeypatch
) -> None:
    tr_file = tmp_path / "tr_bom.json"
    tr_file.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {
                "company_query": "SNPS",
                "market": "US",
                "fiscal_year": 2026,
                "fiscal_quarter": 4,
                "as_of_date": "2026-12-30",
            }
        ).encode("utf-8")
    )
    monkeypatch.setattr(
        tr_cli,
        "fetch_company_transcript",
        lambda *_a, **_kw: {
            "schema_version": "ff-transcript-response/1",
            "status": "not_found",
            "reason": "exact_transcript_missing",
        },
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = tr_cli.main(["--config", str(tmp_path / "cw.json"), "--request-file", str(tr_file)])
    assert rc == 0
    assert json.loads(buf.getvalue())["status"] == "not_found"

    job_file = tmp_path / "job_bom.json"
    job_file.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {
                "schema_version": "ff-job-request/1",
                "operation": "filing",
                "request": {
                    "schema_version": "2.0",
                    "company_query": "SNPS",
                    "market": "US",
                    "document_kind": "annual_report",
                    "mode": "exact",
                    "fiscal_year": 2026,
                    "as_of_date": "2026-12-30",
                    "filing_intent": "reuse_only",
                },
            }
        ).encode("utf-8")
    )
    monkeypatch.setattr(ff_job, "validate_submit_body", lambda p: p)
    parsed = ff_job._read_body(argparse.Namespace(request_file=str(job_file)))
    assert parsed["operation"] == "filing"
