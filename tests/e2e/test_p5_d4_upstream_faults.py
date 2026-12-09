"""D4: truncated, corrupt and oversized upstream boundaries stay typed.

Each fault is injected at the real loopback transport (HTTP headers then a
closed socket, a ``Content-Length`` that overstates the body, malformed JSON)
or through the operator byte caps.  The invariant is always the same: the
broken result is refused, a previously stored original keeps its exact bytes,
and nothing partial is published into the catalog.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pymupdf
import pytest

from e2e_support.ff_e2e import (
    LoopbackAcquisition,
    candidate,
    original_files,
    run_ff_job,
    run_fetch_filing,
    stdout_is_one_json_object,
    v2_request,
)

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
SECURITY_ID = "300750"


def annual_pdf(year: int) -> bytes:
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text(
            (48, 65),
            f"{ENTITY}\n证券代码：{SECURITY_ID}\n{year}年年度报告",
            fontname="china-s",
            fontsize=13,
        )
        return document.tobytes(no_new_id=True)


def download(wiki, provider, year: int, content: bytes) -> dict:
    provider.state.candidates = [
        candidate(
            security_id=SECURITY_ID,
            entity=ENTITY,
            market="CN",
            fiscal_year=year,
        )
    ]
    provider.state.fetch_payload = content
    process = run_fetch_filing(
        wiki,
        v2_request(company_query=ENTITY, market="CN", fiscal_year=year),
        allow_download=True,
    )
    payload = stdout_is_one_json_object(process)
    assert process.returncode == 0, (payload, process.stderr)
    assert payload["status"] == "source_candidate"
    return payload


def test_d4_truncated_and_malformed_upstream_responses_are_rejected(tmp_path: Path) -> None:
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        content = annual_pdf(2025)
        wiki.scan()
        good = download(wiki, provider, 2025, content)
        good_digest = good["filing"]["source_ref"]["content_sha256"]
        stored = original_files(wiki)
        assert len(stored) == 1

        for offset, fault in enumerate(
            ("drop_after_headers", "truncated_content_length", "malformed_json"), start=1
        ):
            year = 2025 + offset
            provider.state.candidates = [
                candidate(
                    security_id=SECURITY_ID,
                    entity=ENTITY,
                    market="CN",
                    fiscal_year=year,
                )
            ]
            provider.state.fault = fault
            provider.state.fault_scope = "fetch"
            fetches_before = provider.state.count("fetch")
            process = run_fetch_filing(
                wiki,
                v2_request(company_query=ENTITY, market="CN", fiscal_year=year),
                allow_download=True,
            )
            payload = stdout_is_one_json_object(process)
            assert process.returncode == 2, (fault, payload, process.stderr)
            assert payload["status"] != "source_candidate", (fault, payload)
            assert payload["filing"]["status"] != "source_candidate", (fault, payload)
            assert payload["downloads"] == 0, (fault, payload)
            assert provider.state.count("fetch") >= fetches_before + 1, fault
            # The stored original is untouched by every rejected attempt.
            assert original_files(wiki) == stored, fault
            assert (wiki.root / "companies" / next(iter(stored))).read_bytes() == content
            assert hashlib.sha256(content).hexdigest() == good_digest
        provider.state.fault = None


def test_d4_stdout_cap_is_a_typed_producer_failure(tmp_path: Path) -> None:
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        provider.state.candidates = [
            candidate(
                security_id=SECURITY_ID,
                entity=ENTITY,
                market="CN",
                fiscal_year=2025,
            )
        ]
        provider.state.fetch_payload = annual_pdf(2025)
        wiki.scan()
        process = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            allow_download=True,
            extra_env={"FF_MAX_STDOUT_BYTES": "64"},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 2, (payload, process.stderr)
        assert payload["status"] == "upstream_error", payload
        assert payload["downloads"] == 0
        assert "output byte cap" in payload["filing"]["reason"]
        assert payload["filing"]["upstream_cause"]["code"] == "producer_output_exceeded"
        assert original_files(wiki) == {}


def test_d4_stderr_cap_never_changes_the_business_result(tmp_path: Path) -> None:
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        content = annual_pdf(2025)
        provider.state.candidates = [
            candidate(
                security_id=SECURITY_ID,
                entity=ENTITY,
                market="CN",
                fiscal_year=2025,
            )
        ]
        provider.state.fetch_payload = content
        wiki.scan()
        process = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            allow_download=True,
            extra_env={"FF_MAX_STDERR_BYTES": "8"},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 0, (payload, process.stderr)
        assert payload["status"] == "source_candidate"
        assert payload["downloads"] == 1
        assert payload["filing"]["source_ref"]["content_sha256"] == hashlib.sha256(
            content
        ).hexdigest()
        stored = original_files(wiki)
        assert list(stored.values()) == [hashlib.sha256(content).hexdigest()]


def test_d4_corrupt_job_record_and_torn_jsonl_stay_isolated(tmp_path: Path) -> None:
    jobs_dir = tmp_path / "jobs"
    records = jobs_dir / "jobs"
    records.mkdir(parents=True)
    corrupt = records / "ffjob-deadbeef0001.json"
    corrupt.write_bytes(b'{"owner_job_id": "ffjob-deadbeef0001", "status": ')
    corrupt_bytes = corrupt.read_bytes()

    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        listed = run_ff_job(wiki, ["list_jobs"], jobs_dir=jobs_dir)
        view = json.loads(listed.stdout)
        assert listed.returncode == 0, view
        assert view["items"] == []
        # The unreadable record is counted by id but never projected.
        assert view["page"]["total"] == 1
        assert view["page"]["total_status"] == "exact"

        submission = {
            "schema_version": "ff-job/1",
            "command_id": "d4-command",
            "kind": "filing.acquire",
            "idempotency_key": "d4-key",
            "request": v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
        }
        submitted = run_ff_job(
            wiki, ["submit"], jobs_dir=jobs_dir, stdin=json.dumps(submission).encode()
        )
        assert submitted.returncode == 0, submitted.stderr
        created = json.loads(submitted.stdout)
        assert created["status"] == "ok"
        assert corrupt.read_bytes() == corrupt_bytes

        # A torn final JSONL line must never be joined to the next record.
        logs = jobs_dir / "logs"
        logs.mkdir(parents=True)
        runtime_log = logs / "runtime-errors.jsonl"
        torn = b'{"event": "torn_prior_record", "truncated": true'
        runtime_log.write_bytes(torn)
        fails = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            allow_download=True,
            jobs_dir=jobs_dir,
            extra_env={"RESEARCH_FEEDBACK_DIR": str(jobs_dir), "FF_MAX_STDOUT_BYTES": "abc"},
        )
        assert fails.returncode == 2
        raw = runtime_log.read_bytes()
        assert raw.startswith(torn)
        remainder = raw[len(torn):]
        assert remainder.startswith(b"\n")
        lines = [line for line in remainder.split(b"\n") if line.strip()]
        assert lines
        record = json.loads(lines[-1])
        assert record["schema_version"] == "ff-runtime-log/1"
        assert corrupt.read_bytes() == corrupt_bytes
