"""D5: log/disk double failure and credential redaction on real CLI streams.

Two independent proofs are combined: the documented dual-readonly fault suite
drives the published CLIs as child processes and requires unchanged status and
a clean machine stream, and a real acquisition runs with *both* log sinks
blocked so the warning path is exercised by business traffic.  The redaction
sweep then runs one real CLI per adversarial vector and inspects stdout,
stderr and every persisted log byte.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

import pytest

from tools.anti_trick_gate_spec.compliance_redaction import REDACTION_VECTORS
from tools.anti_trick_gate_spec.compliance_rollover import check_r05_dual_readonly_fault
from tools.anti_trick_gate_spec.fixtures import (
    create_readonly_dir_blocker,
    remove_readonly_dir_blocker,
    run_dual_readonly_fault,
)
from e2e_support.isolated_wiki import IsolatedWiki
from e2e_support.ff_e2e import (
    SCRIPTS,
    LoopbackAcquisition,
    candidate,
    cli_environment,
    original_files,
    run_process,
    v2_request,
    write_launcher_config,
)

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
SECURITY_ID = "300750"


def base_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("RESEARCH_FEEDBACK_") and key != "FILING_FETCH_OWNER_ROOT"
    }
    environment["PYTHONUTF8"] = "1"
    return environment


def persisted_text(root: Path) -> str:
    chunks = []
    for path in root.rglob("*"):
        if path.is_file():
            chunks.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(chunks)


def test_d5_dual_readonly_logs_preserve_status_and_machine_stream(tmp_path: Path) -> None:
    # A file stands where the job/log directory would be, so both the feedback
    # root and the native job root are unusable for the failing invocation.
    jobs_dir = create_readonly_dir_blocker(tmp_path / "blocked-jobs")
    bad_request = tmp_path / "bad.json"
    bad_request.write_bytes(b"{}")
    try:
        def validator(stdout: str) -> None:
            payload = json.loads(stdout)
            assert isinstance(payload, dict)
            assert isinstance(payload.get("schema_version"), str)
            assert isinstance(payload.get("status"), str)

        report = check_r05_dual_readonly_fault(
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "ff_job.py"),
                "--jobs-dir",
                str(jobs_dir),
                "list_jobs",
            ],
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "fetch_filing.py"),
                "--jobs-dir",
                str(jobs_dir),
                "--request-file",
                str(bad_request),
            ],
            tmp_path,
            primary_env_var="RESEARCH_FEEDBACK_DIR",
            fallback_env_var="FILING_FETCH_OWNER_ROOT",
            base_env=base_environment(),
            cwd=tmp_path,
            stdout_validator=validator,
            stderr_mode="human",
        )
        assert report["passed"] is True
        assert report["success_exit_code"] == 0
        assert report["failure_exit_code"] == 2
    finally:
        remove_readonly_dir_blocker(jobs_dir)


def test_d5_real_acquisition_survives_both_log_roots_and_job_log_being_blocked(
    tmp_path: Path,
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(parents=True)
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
        provider.state.fetch_payload = b"%PDF-1.4 dual-readonly fixture"
        wiki.scan()
        config = write_launcher_config(wiki)
        request_file = tmp_path / "request.json"
        request_file.write_text(
            json.dumps(v2_request(company_query=ENTITY, market="CN", fiscal_year=2025)),
            encoding="utf-8",
        )
        blockers = [
            create_readonly_dir_blocker(jobs_dir / "logs"),
        ]

        def structured_warning(stderr: str) -> None:
            # The failed diagnostics stay one readable, structured warning line.
            assert stderr.strip()
            warnings = [
                line for line in stderr.splitlines() if line.startswith("warning: filing-fetch ")
            ]
            assert warnings, stderr
            component = warnings[0]
            assert re.search(r" unavailable( .*)? \([A-Za-z_]\w*\)$", component), component
            assert any(
                name in component
                for name in ("runtime log", "feedback publication", "feedback detail")
            ), component
            assert "Traceback" not in stderr

        def acquire(request_path: Path):
            return run_dual_readonly_fault(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "fetch_filing.py"),
                    "--config",
                    str(config),
                    "--request-file",
                    str(request_path),
                    "--jobs-dir",
                    str(jobs_dir),
                    "--allow-download",
                ],
                env=cli_environment(wiki),
                cwd=wiki.root,
                primary_env_var="RESEARCH_FEEDBACK_DIR",
                fallback_env_var="FILING_FETCH_OWNER_ROOT",
                timeout_s=180,
            )

        try:
            result = acquire(request_file)
            assert result.returncode == 0, (result.stdout, result.stderr)
            payload = json.loads(result.stdout)
            assert payload["status"] == "source_candidate"
            assert payload["downloads"] == 1
            assert len(original_files(wiki)) == 1
            structured_warning(result.stderr)

            # A business failure keeps its own exit code under the same faults.
            provider.state.candidates = [
                candidate(
                    security_id=SECURITY_ID,
                    entity=ENTITY,
                    market="CN",
                    fiscal_year=2026,
                )
            ]
            provider.state.unavailable = True
            failed_request = tmp_path / "request-2026.json"
            failed_request.write_text(
                json.dumps(v2_request(company_query=ENTITY, market="CN", fiscal_year=2026)),
                encoding="utf-8",
            )
            failed = acquire(failed_request)
            assert failed.returncode == 2, (failed.stdout, failed.stderr)
            refused = json.loads(failed.stdout)
            assert refused["status"] != "source_candidate", refused
            assert refused["downloads"] == 0
            assert len(original_files(wiki)) == 1
            structured_warning(failed.stderr)
        finally:
            for blocker in blockers:
                remove_readonly_dir_blocker(blocker)


def test_d5_no_credential_vector_leaks_through_any_real_cli_stream(tmp_path: Path) -> None:
    assert len(REDACTION_VECTORS) == 32
    (tmp_path / "wiki").mkdir()
    wiki = IsolatedWiki(tmp_path / "wiki")
    leaks: list[str] = []
    for vector in REDACTION_VECTORS:
        case_root = tmp_path / vector.vector_id
        case_root.mkdir()
        jobs_dir = case_root / "jobs"
        feedback = case_root / "feedback"
        process = run_process(
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "fetch_filing.py"),
                # argparse echoes an invalid value verbatim into one diagnostic
                # stream; the owner parser must redact it before writing.
                "--timeout-seconds",
                vector.sample,
                "--jobs-dir",
                str(jobs_dir),
            ],
            cwd=wiki.root,
            env=cli_environment(
                wiki, {"RESEARCH_FEEDBACK_DIR": str(feedback)}
            ),
            stdin=b"{}",
            timeout=60,
        )
        assert process.returncode == 2, (vector.vector_id, process.stderr)
        streams = {
            "stdout": process.stdout.decode("utf-8", "replace"),
            "stderr": process.stderr.decode("utf-8", "replace"),
            "logs": persisted_text(case_root),
        }
        assert "invalid float value" in streams["stderr"], vector.vector_id
        for label, text in streams.items():
            for forbidden in vector.forbidden_substrings:
                if forbidden in text:
                    leaks.append(f"{vector.vector_id}/{label}:{forbidden[:24]}")
    assert leaks == []
