"""S2 regression for the Windows launcher-owned scheduled tick diagnostics."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import filing_fetch.refresh.ff_scheduled_windows as launcher  # noqa: E402
from filing_fetch.transport.ff_runtime_log import child_failure_details  # noqa: E402


def test_unhandled_custom_exception_retains_last_frame_and_ignores_multiline_body(tmp_path):
    entry = tmp_path / "child.py"
    entry.write_text(
        "import sqlite3\n"
        "class FilingFetchError(Exception): pass\n"
        "try:\n"
        "    raise sqlite3.OperationalError('inner private data')\n"
        "except sqlite3.OperationalError as err:\n"
        "    raise FilingFetchError('detail private data\\nValueError: misleading') from err\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-B", str(entry)], stdin=subprocess.DEVNULL,
        capture_output=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    facts = child_failure_details(result.returncode, result.stderr)
    assert facts == {
        "exit_code": 1,
        "stderr_form": "python_traceback",
        "exception_type": "FilingFetchError",
        "last_frame": {"file": "child.py", "line": 6},
    }
    assert "private" not in json.dumps(facts) and str(tmp_path) not in json.dumps(facts)


def _isolate_feedback(monkeypatch):
    for key in os.environ:
        if key.startswith("RESEARCH_FEEDBACK_"):
            monkeypatch.delenv(key)


@pytest.mark.windows_only


@pytest.mark.skipif(sys.platform != "win32", reason="requires the native Windows process or scheduler")
def test_windows_failure_is_data_minimal_and_cold_readable(tmp_path, monkeypatch):
    _isolate_feedback(monkeypatch)
    jobs_dir = tmp_path / "ff-jobs"
    calls = tmp_path / "calls"
    monkeypatch.setenv("FF_S2_TEST_CALLS", str(calls))
    fake_entry = tmp_path / "broken_tick.py"
    fake_entry.write_text(
        "import os, pathlib, sys\n"
        "with pathlib.Path(os.environ['FF_S2_TEST_CALLS']).open('a') as calls:\n"
        "    calls.write('called\\n')\n"
        "sys.stdout.write('fake-business-document-marker\\n')\n"
        "sys.stderr.write('Authorization: Bearer fake-header-secret-marker\\n')\n"
        "import traceback\n"
        "try:\n"
        "    raise RuntimeError('fake-error-body-marker')\n"
        "except RuntimeError:\n"
        "    traceback.print_exc()\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "ENTRY", fake_entry)
    legacy = jobs_dir / "logs" / "scheduled_refresh_failures.log"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("existing historical log\n", encoding="utf-8")

    rc = launcher.run(["run", "--python", sys.executable, "--jobs-dir", str(jobs_dir)])

    assert rc == 7
    failure_log = jobs_dir / "logs" / "runtime-errors.jsonl"
    assert failure_log.is_file()
    text = failure_log.read_text(encoding="utf-8")
    assert all(marker not in text for marker in (
        "fake-business-document-marker", "fake-header-secret-marker", "fake-error-body-marker",
    ))
    logged = json.loads(text)
    assert logged["event"] == "windows-tick"
    assert logged["diagnostic"]["child_process"] == {
        "exit_code": 7, "stderr_form": "python_traceback", "builtin_exception": "RuntimeError",
        "exception_type": "RuntimeError", "last_frame": {"file": "broken_tick.py", "line": 8},
    }

    observations = jobs_dir / "observations"
    packet, = observations.glob("*.jsonl")
    observation = json.loads(packet.read_text(encoding="utf-8"))
    assert observation["actual"] == "tick_exit_7"
    assert observation["evidence_ref"].startswith("ff-cli/1/")
    assert logged["evidence_ref"] == observation["evidence_ref"]
    reference = observation["details_ref"]
    command = [
        sys.executable, "-B", str(SCRIPTS / "ff_job_feedback.py"), "get-diagnostic", reference,
        "--observations-dir", str(observations),
    ]
    for _ in range(2):
        cold = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        detail = json.loads(cold.stdout)
        assert detail["child_process"] == logged["diagnostic"]["child_process"]
        assert detail["run_id"] == observation["run_id"]
        cause, = detail["causes"]
        assert cause["type"] == "ChildFailed"
        assert any(frame["file"] == "ff_scheduled_windows.py" for frame in cause["frames"])
        assert detail["child_process"]["exception_type"] == "RuntimeError"
        assert b"fake-" not in cold.stdout + cold.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["called"]
    assert not (jobs_dir / "scheduled").exists()

    # An explicitly requested new tick gets its own occurrence. Both cold reads
    # above left the original attempt untouched.
    frozen = packet.read_bytes()
    assert launcher.run(["run", "--python", sys.executable, "--jobs-dir", str(jobs_dir)]) == 7
    two_rows = [json.loads(line) for line in failure_log.read_text(encoding="utf-8").splitlines()]
    assert two_rows[0] == logged and two_rows[1]["evidence_ref"] != logged["evidence_ref"]
    assert packet.read_bytes() == frozen and len(list(observations.glob("*.jsonl"))) == 2
    assert calls.read_text(encoding="utf-8").splitlines() == ["called", "called"]
    assert legacy.read_text(encoding="utf-8") == "existing historical log\n"


@pytest.mark.windows_only


@pytest.mark.skipif(sys.platform != "win32", reason="requires the native Windows process or scheduler")
def test_windows_failure_log_survives_unavailable_outbox(tmp_path, monkeypatch):
    _isolate_feedback(monkeypatch)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "observations").write_text("not a directory", encoding="utf-8")
    fake_entry = tmp_path / "broken_tick.py"
    fake_entry.write_text("raise SystemExit(9)\n", encoding="utf-8")
    monkeypatch.setattr(launcher, "ENTRY", fake_entry)

    assert launcher.run(["run", "--python", sys.executable, "--jobs-dir", str(jobs_dir)]) == 9
    log = jobs_dir / "logs" / "runtime-errors.jsonl"
    assert json.loads(log.read_bytes())["diagnostic"]["child_process"] == {"exit_code": 9, "stderr_form": "empty"}
    assert (jobs_dir / "observations").read_text(encoding="utf-8") == "not a directory"


@pytest.mark.windows_only


@pytest.mark.skipif(sys.platform != "win32", reason="requires the native Windows process or scheduler")
def test_windows_success_keeps_original_exit_and_no_failure_log(tmp_path, monkeypatch):
    _isolate_feedback(monkeypatch)
    jobs_dir = tmp_path / "jobs"
    rc = launcher.run([
        "run", "--python", sys.executable, "--jobs-dir", str(jobs_dir),
        "--config", str(tmp_path / "filings.json"),
        "--refresh-config", str(tmp_path / "refresh.json"),
    ])
    assert rc == 0
    assert not (jobs_dir / "logs").exists()
    assert not (jobs_dir / "observations").exists()


@pytest.mark.windows_only


@pytest.mark.skipif(sys.platform != "win32", reason="requires the native Windows process or scheduler")
def test_timeout_reaps_tick_and_does_not_redispatch(tmp_path, monkeypatch):
    from filing_fetch.transport.ff_process_tree import pid_is_alive

    _isolate_feedback(monkeypatch)
    jobs_dir = tmp_path / "jobs"
    calls = tmp_path / "calls"
    monkeypatch.setenv("FF_TIMEOUT_TEST_CALLS", str(calls))
    entry = tmp_path / "hanging_tick.py"
    entry.write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "with Path(os.environ['FF_TIMEOUT_TEST_CALLS']).open('a') as log:\n"
        "    log.write(str(os.getpid()) + '\\n')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "ENTRY", entry)
    assert launcher.run([
        "run", "--python", sys.executable, "--jobs-dir", str(jobs_dir),
        "--tick-timeout-seconds", "1.5",
    ]) == 124
    original_pid, = [int(value) for value in calls.read_text(encoding="utf-8").splitlines()]
    assert not pid_is_alive(original_pid)
    row, = [
        json.loads(line) for line in (jobs_dir / "logs/runtime-errors.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
    ]
    assert row["event"] == "windows-tick" and row["checks"][0]["actual"] == "tick_timeout"
    packet, = (jobs_dir / "observations").glob("*.jsonl")
    observed, = packet.read_text(encoding="utf-8").splitlines()
    assert json.loads(observed)["actual"] == "tick_timeout"


@pytest.mark.windows_only


@pytest.mark.skipif(sys.platform != "win32", reason="requires the native Windows process or scheduler")
def test_tick_ignores_unconsumed_stdout(tmp_path, monkeypatch):
    from filing_fetch.transport.ff_process_transport import MAX_JSON_OUTPUT_BYTES

    _isolate_feedback(monkeypatch)
    jobs_dir = tmp_path / "jobs"
    child = tmp_path / "verbose_tick.py"
    child.write_text(
        "import sys\n"
        f"remaining = {MAX_JSON_OUTPUT_BYTES + 1}\n"
        "while remaining:\n"
        "    size = min(remaining, 65536)\n"
        "    sys.stdout.buffer.write(b'x' * size)\n"
        "    remaining -= size\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "ENTRY", child)
    assert launcher.run(["run", "--python", sys.executable, "--jobs-dir", str(jobs_dir)]) == 0
    assert not (jobs_dir / "logs").exists()


def test_watchdog_timeout_defaults_to_1800_and_tracks_refresh_config_tick_seconds(tmp_path, monkeypatch):
    assert launcher.DEFAULT_TICK_TIMEOUT_SECONDS == 1800

    refresh_cfg = tmp_path / "scheduled_refresh.json"
    refresh_cfg.write_text(
        json.dumps({"schema_version": "ff-scheduled-refresh-deployment/1", "limits": {"tick_seconds": 2400}}),
        encoding="utf-8",
    )
    assert launcher._resolve_tick_timeout_seconds(refresh_cfg, None) == 2580
    assert launcher._resolve_tick_timeout_seconds(refresh_cfg, 45.0) == 45.0

    small_cfg = tmp_path / "small_refresh.json"
    small_cfg.write_text(
        json.dumps({"schema_version": "ff-scheduled-refresh-deployment/1", "limits": {"tick_seconds": 240}}),
        encoding="utf-8",
    )
    assert launcher._resolve_tick_timeout_seconds(small_cfg, None) == 1800
    assert launcher._resolve_tick_timeout_seconds(tmp_path / "missing.json", None) == 1800

    captured = []

    def fake_run_bounded(command, *, timeout_seconds, cwd, env, discard_stdout):
        captured.append(timeout_seconds)
        return {"returncode": 0, "stdout": b"", "stderr": b""}

    monkeypatch.setattr(launcher, "_is_windows", lambda: True)
    monkeypatch.setattr(launcher, "run_bounded", fake_run_bounded)
    jobs_dir = tmp_path / "jobs"
    config = tmp_path / "company_wiki.json"

    assert launcher.run([
        "run", "--python", sys.executable, "--config", str(config),
        "--refresh-config", str(refresh_cfg), "--jobs-dir", str(jobs_dir),
    ]) == 0
    assert launcher.run([
        "run", "--python", sys.executable, "--config", str(config),
        "--refresh-config", str(refresh_cfg), "--jobs-dir", str(jobs_dir),
        "--tick-timeout-seconds", "90",
    ]) == 0
    assert captured == [2580, 90.0]

    # is_file() OSError must be handled cleanly inside _configured_tick_seconds.
    class UnreadablePath:
        def is_file(self):
            raise OSError("permission denied")

    assert launcher._configured_tick_seconds(UnreadablePath()) is None

    # Task XML omits --tick-timeout-seconds when not explicitly overridden so live
    # tick_seconds edits take effect without reinstalling, and keeps explicit overrides.
    monkeypatch.setattr(launcher, "_identity", lambda: ("user", "S-1-5-21-123"))
    fake_pythonw = tmp_path / "pythonw.exe"
    fake_pythonw.write_bytes(b"")
    monkeypatch.setattr(launcher.shutil, "which", lambda name: str(fake_pythonw))

    from xml.etree import ElementTree as xml_et

    default_args = launcher._normalized(
        launcher.argparse.Namespace(
            action="preview", config=config, refresh_config=refresh_cfg,
            jobs_dir=jobs_dir, python=Path(sys.executable), task_name=None,
            owner_root=None, tick_timeout_seconds=None,
        )
    )
    default_xml = xml_et.fromstring(launcher._task_xml(None, default_args, "S-1-5-21-123", "TestTask"))
    default_exec_args = launcher._find(default_xml, "t:Actions/t:Exec/t:Arguments")
    assert default_exec_args is not None and "--tick-timeout-seconds" not in default_exec_args

    explicit_args = launcher._normalized(
        launcher.argparse.Namespace(
            action="preview", config=config, refresh_config=refresh_cfg,
            jobs_dir=jobs_dir, python=Path(sys.executable), task_name=None,
            owner_root=None, tick_timeout_seconds=90.0,
        )
    )
    explicit_xml = xml_et.fromstring(launcher._task_xml(None, explicit_args, "S-1-5-21-123", "TestTask"))
    explicit_exec_args = launcher._find(explicit_xml, "t:Actions/t:Exec/t:Arguments")
    assert explicit_exec_args is not None and "--tick-timeout-seconds 90.0" in explicit_exec_args
