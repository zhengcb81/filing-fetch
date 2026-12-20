"""D2: startup and bad-input failures land before the first external request.

Every case drives the published ``filing-fetch`` CLI as a real child process
with an isolated home, tmp and feedback root.  Each case asserts three
independent facts: the documented process status, exactly zero loopback
provider requests, and a parseable native runtime record.  A rotation boundary
is crossed on purpose so the fail-fast diagnostic is proven durable without
weakening the log.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

from e2e_support.cwp_runtime import run_quiet
from e2e_support.ff_e2e import (
    SCRIPTS,
    LoopbackAcquisition,
    cli_environment,
    home_entry_names,
    run_fetch_filing,
    run_process,
    stdout_is_one_json_object,
    v2_request,
)

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
RUNTIME_LOG = "runtime-errors.jsonl"
NUMERIC_FIELDS = (
    "FF_FILING_TIMEOUT_SECONDS",
    "FF_STATEMENTS_TIMEOUT_SECONDS",
    "FF_JOB_ACTION_TIMEOUT_SECONDS",
    "FF_JOB_ACTION_LOCK_TIMEOUT_SECONDS",
    "FF_JOB_RECONCILE_LOCK_TIMEOUT_SECONDS",
    "FF_JOB_RUN_LOCK_TIMEOUT_SECONDS",
    "FF_MAX_STDOUT_BYTES",
    "FF_MAX_STDERR_BYTES",
    "FF_CLEANUP_GRACE_SECONDS",
)
BAD_NUMERIC_VALUES = (
    ("FF_FILING_TIMEOUT_SECONDS", "abc"),
    ("FF_FILING_TIMEOUT_SECONDS", "1e400"),
    ("FF_FILING_TIMEOUT_SECONDS", "10**400"),
    ("FF_FILING_TIMEOUT_SECONDS", "9" * 4400),
    ("FF_FILING_TIMEOUT_SECONDS", "١٢٣"),
    ("FF_JOB_ACTION_TIMEOUT_SECONDS", "0"),
    ("FF_MAX_STDOUT_BYTES", "1_000"),
    ("FF_MAX_STDERR_BYTES", "١٢٣"),
    ("FF_CLEANUP_GRACE_SECONDS", "nan"),
)


def runtime_records(log_root: Path) -> list[dict[str, Any]]:
    path = log_root / "logs" / RUNTIME_LOG
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        assert isinstance(record, dict)
        records.append(record)
    return records


def assert_native_record(
    log_root: Path, surface: str, *, reason: str | None = None
) -> None:
    records = runtime_records(log_root)
    assert records, f"no native runtime record under {log_root}"
    assert all(record["schema_version"] == "ff-runtime-log/1" for record in records)
    checks = [
        row
        for record in records
        for row in record.get("checks", [])
        if row.get("check_id") in {"execution-outcome", "request-outcome"}
    ]
    assert checks, records
    assert all(row["disposition"] in {"deviation", "unknown"} for row in checks)
    assert any(surface in json.dumps(record) for record in records)
    if reason is not None:
        reasons = [
            record.get("diagnostic", {}).get("reason")
            for record in records
            if isinstance(record.get("diagnostic"), dict)
        ]
        assert reason in reasons, (reason, reasons)


@pytest.mark.parametrize(("name", "value"), BAD_NUMERIC_VALUES)
def test_d2_invalid_runtime_env_fails_before_the_first_external_request(
    tmp_path: Path, name: str, value: str
) -> None:
    log_root = tmp_path / "feedback"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        process = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            allow_download=True,
            jobs_dir=tmp_path / "jobs",
            extra_env={name: value, "RESEARCH_FEEDBACK_DIR": str(log_root)},
        )
        # A pre-request failure has no machine envelope to corrupt.
        assert process.stdout == b"", process.stdout
        assert process.returncode == 2, process.stderr
        assert process.stderr.startswith(b"error: "), process.stderr
        assert provider.state.count() == 0
        assert value.encode("utf-8") not in process.stderr
        assert_native_record(log_root, "short-filing")


def test_d2_empty_company_wiki_root_is_a_named_config_error(tmp_path: Path) -> None:
    log_root = tmp_path / "feedback"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        # No --config: the CLI must consult FF_COMPANY_WIKI_ROOT itself.
        process = run_process(
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "fetch_filing.py"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
            cwd=wiki.root,
            env=cli_environment(
                wiki, {"FF_COMPANY_WIKI_ROOT": "", "RESEARCH_FEEDBACK_DIR": str(log_root)}
            ),
            stdin=json.dumps(
                v2_request(company_query=ENTITY, market="CN", fiscal_year=2025)
            ).encode("utf-8"),
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 2, (payload, process.stderr)
        assert payload["status"] == "config_error", payload
        assert "non-empty trimmed text" in payload["filing"]["reason"]
        assert provider.state.count() == 0
        assert_native_record(log_root, "short-filing", reason="config_error")


@pytest.mark.parametrize(
    "body",
    [b"{", b"[]", b'"text"', b"\xff\xfe\x00"],
    ids=["truncated-json", "array", "scalar", "invalid-utf8"],
)
def test_d2_bad_request_bytes_fail_before_the_first_external_request(
    tmp_path: Path, body: bytes
) -> None:
    log_root = tmp_path / "feedback"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        process = run_fetch_filing(
            wiki,
            body,
            jobs_dir=tmp_path / "jobs",
            extra_env={"RESEARCH_FEEDBACK_DIR": str(log_root)},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 2, (payload, process.stderr)
        assert payload["status"] == "request_error", payload
        assert provider.state.count() == 0
        assert_native_record(log_root, "short-filing", reason="request_error")


@pytest.mark.parametrize(
    "config",
    [
        {"schema_version": "9.9", "company_wiki_root": "."},
        {"schema_version": "1.0"},
        {"schema_version": "1.0", "company_wiki_root": ".", "unexpected": True},
        {"schema_version": "1.0", "company_wiki_root": ".", "earnings_transcripts_tool": 123},
    ],
    ids=["bad-schema", "missing-root", "unknown-field", "non-text-tool"],
)
def test_d2_bad_configuration_is_rejected_before_dispatch(
    tmp_path: Path, config: dict[str, Any]
) -> None:
    log_root = tmp_path / "feedback"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        path = tmp_path / "bad-config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        process = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            config=path,
            jobs_dir=tmp_path / "jobs",
            extra_env={"RESEARCH_FEEDBACK_DIR": str(log_root)},
        )
        payload = stdout_is_one_json_object(process)
        assert process.returncode == 2, (payload, process.stderr)
        assert payload["status"] == "config_error", payload
        assert provider.state.count() == 0
        assert_native_record(log_root, "short-filing", reason="config_error")


def test_d2_non_text_environment_values_are_rejected_in_a_real_child(
    tmp_path: Path,
) -> None:
    """The public ``FFSettings.from_env(mapping)`` contract refuses non-``str`` values."""
    program = tmp_path / "env_probe.py"
    program.write_text(
        "import json, sys\n"
        "from filing_fetch.domain.settings import FFSettings\n"
        "fields = json.loads(sys.argv[1])\n"
        "results = {}\n"
        "for name in fields:\n"
        "    try:\n"
        "        FFSettings.from_env({name: 123})\n"
        "    except ValueError as error:\n"
        "        results[name] = str(error)\n"
        "    else:\n"
        "        results[name] = ''\n"
        "print(json.dumps(results, sort_keys=True))\n",
        encoding="utf-8",
    )
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        environment = cli_environment(wiki)
        environment["PYTHONPATH"] = str(SCRIPTS.parent / "src")
        process = run_quiet(
            [
                sys.executable,
                "-B",
                str(program),
                json.dumps([*NUMERIC_FIELDS, "FF_COMPANY_WIKI_ROOT", "FF_TRANSCRIPT_TOOL"]),
            ],
            cwd=tmp_path,
            env=environment,
            timeout=60,
        )
        assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
        results = json.loads(process.stdout.decode("utf-8"))
        assert set(results) == {*NUMERIC_FIELDS, "FF_COMPANY_WIKI_ROOT", "FF_TRANSCRIPT_TOOL"}
        for name, message in results.items():
            assert message, name
            assert name in message, (name, message)
        assert provider.state.count() == 0


def test_d2_rotation_log_stays_parseable_and_home_is_untouched(tmp_path: Path) -> None:
    log_root = tmp_path / "feedback"
    logs = log_root / "logs"
    logs.mkdir(parents=True)
    path = logs / RUNTIME_LOG
    # Cross the 2 MiB rotation boundary so the next append must roll over.
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for index in range(3600):
            stream.write(
                json.dumps({"event": "history", "seq": index, "pad": "x" * 560}) + "\n"
            )
    assert path.stat().st_size > 2 * 1024 * 1024

    home_before = home_entry_names()
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        process = run_fetch_filing(
            wiki,
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            allow_download=True,
            jobs_dir=tmp_path / "jobs",
            extra_env={
                "FF_MAX_STDOUT_BYTES": "abc",
                "RESEARCH_FEEDBACK_DIR": str(log_root),
            },
        )
        assert process.returncode == 2
        assert process.stdout == b""
        assert provider.state.count() == 0

        rotated = logs / (RUNTIME_LOG + ".1")
        assert rotated.is_file()
        rotated_records = [
            json.loads(line)
            for line in rotated.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert rotated_records[0]["event"] == "history"
        assert rotated_records[-1]["event"] == "history"
        assert path.stat().st_size < 2 * 1024 * 1024
        assert_native_record(log_root, "short-filing")
        # A real write would add a new entry under the user's home directory.
        assert home_entry_names() == home_before
        # The isolated child home stays empty: nothing wrote through it.
        assert not [
            item for item in (wiki.root / "test-home").rglob("*") if item.is_file()
        ]
