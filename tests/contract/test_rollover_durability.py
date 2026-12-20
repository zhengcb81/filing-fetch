"""Physical rollover durability suite R01..R05 and B-04 Win32 zero-window check (RC-06/RC-08)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from filing_fetch.transport.ff_runtime_log import RuntimeLogWriter
from tools.anti_trick_gate_spec.compliance_rollover import assert_rollover_durability
from tools.anti_trick_gate_spec.fixtures import assert_no_new_console_windows

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SRC = ROOT / "src"


def _writer_factory(log_path: Path, max_bytes: int):
    writer = RuntimeLogWriter(log_path, max_bytes=max_bytes, backup_count=30)
    return writer.write


def _worker_cmd_factory(worker_idx: int, log_dir: Path, events: int) -> list[str]:
    log_path = log_dir / "runtime.jsonl"
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from filing_fetch.transport.ff_runtime_log import RuntimeLogWriter\n"
        "writer = RuntimeLogWriter(Path(sys.argv[2]), max_bytes=2048, backup_count=30)\n"
        "pid = os.getpid()\n"
        "for seq in range(int(sys.argv[3])):\n"
        "    ok = writer.write({'event': 'r04_race', 'worker': int(sys.argv[4]), "
        "'pid': pid, 'seq': seq, 'pad': 'p' * 40})\n"
        "    if not ok:\n"
        "        raise SystemExit(2)\n"
    )
    return [
        sys.executable,
        "-B",
        "-c",
        code,
        str(SRC),
        str(log_path),
        str(events),
        str(worker_idx),
    ]


def test_rollover_durability_r01_through_r05(tmp_path: Path) -> None:
    jobs_dir = tmp_path / "r05_jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    bad_request = tmp_path / "bad_request.json"
    bad_request.write_text("{}", encoding="utf-8")

    base_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("RESEARCH_FEEDBACK_") and key != "FILING_FETCH_OWNER_ROOT"
    }
    base_env["PYTHONUTF8"] = "1"

    report = assert_rollover_durability(
        writer_factory=_writer_factory,
        worker_cmd_factory=_worker_cmd_factory,
        r05_success_cmd=[
            sys.executable,
            "-B",
            str(SCRIPTS / "ff_job.py"),
            "--jobs-dir",
            str(jobs_dir),
            "list_jobs",
        ],
        r05_failure_cmd=[
            sys.executable,
            "-B",
            str(SCRIPTS / "fetch_filing.py"),
            "--request-file",
            str(bad_request),
        ],
        r05_primary_env_var="RESEARCH_FEEDBACK_DIR",
        r05_fallback_env_var="FILING_FETCH_OWNER_ROOT",
        r05_base_env=base_env,
        r05_cwd=tmp_path,
        r05_stderr_mode="human",
        work_dir=tmp_path / "suite",
    )
    assert report["passed"] is True
    assert set(report["scenarios"]) == {"R01", "R02", "R03", "R04", "R05"}


def test_cli_subprocesses_spawn_zero_visible_console_windows(tmp_path: Path) -> None:
    jobs_dir = tmp_path / "b04_jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    bad_request = tmp_path / "b04_bad.json"
    bad_request.write_text("{}", encoding="utf-8")
    outbox = tmp_path / "b04_outbox"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("RESEARCH_FEEDBACK_") and key != "FILING_FETCH_OWNER_ROOT"
    }
    env["PYTHONUTF8"] = "1"
    env["RESEARCH_FEEDBACK_DIR"] = str(outbox)
    env["FILING_FETCH_OWNER_ROOT"] = str(tmp_path / "owner_root")
    windowless = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _run_children() -> tuple[int, int]:
        ok_proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "ff_job.py"), "--jobs-dir", str(jobs_dir), "list_jobs"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            stdin=subprocess.DEVNULL,
            creationflags=windowless,
        )
        fail_proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "fetch_filing.py"), "--request-file", str(bad_request)],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            stdin=subprocess.DEVNULL,
            creationflags=windowless,
        )
        assert json.loads(ok_proc.stdout)["status"] == "ok"
        assert json.loads(fail_proc.stdout)["status"] == "request_error"
        return ok_proc.returncode, fail_proc.returncode

    window_report = assert_no_new_console_windows(_run_children)
    assert window_report["new_visible_windows"] == 0
    assert window_report["result"] == (0, 2)
    if sys.platform == "win32":
        assert window_report["checked"] is True
