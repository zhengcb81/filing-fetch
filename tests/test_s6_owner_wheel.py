"""Exercise published owner commands from a genuinely installed wheel."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv


def _invoke(command, *, cwd, env, data=b""):
    return subprocess.run(
        [str(item) for item in command], input=data, capture_output=True, check=False,
        cwd=cwd, env=env, timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _checked(command, *, cwd, env):
    ret = _invoke(command, cwd=cwd, env=env)
    assert ret.returncode == 0, (ret.stdout, ret.stderr)


def test_clean_wheel_exposes_existing_owner_commands(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source, dist, installed, empty = (tmp_path / name for name in ("src", "dist", "venv", "run"))
    source.mkdir()
    empty.mkdir()
    shutil.copy2(root / "pyproject.toml", source)
    shutil.copytree(root / "scripts", source / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    env = dict(os.environ)
    for key in tuple(env):
        if key.upper().startswith(("PYTHON", "RESEARCH_FEEDBACK_")):
            env.pop(key)
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    _checked([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-index",
              "--no-build-isolation", "--wheel-dir", dist, "."], cwd=source, env=env)
    wheel, = dist.glob("filing_fetch-*.whl")
    venv.EnvBuilder(with_pip=True).create(installed)
    bin_dir = installed / ("Scripts" if os.name == "nt" else "bin")
    suffix = ".exe" if os.name == "nt" else ""
    python = bin_dir / ("python" + suffix)
    _checked([python, "-m", "pip", "install", "--no-deps", "--no-index", wheel],
             cwd=empty, env=env)
    shutil.rmtree(source)

    commands = {
        "filing-fetch": "fetch_filing",
        "ff-statements": "fetch_statements",
        "ff-job": "ff_job",
        "ff-job-feedback": "ff_job_feedback",
        "ff-scheduled-refresh": "ff_scheduled_refresh",
        "ff-scheduled-windows": "ff_scheduled_windows",
        "ff-t3-receipt": "ff_t3_receipt",
    }
    for command, module in commands.items():
        executable = bin_dir / (command + suffix)
        assert executable.is_file(), command
        legacy = _invoke([python, "-I", "-m", module, "--help"], cwd=empty, env=env)
        console = _invoke([executable, "--help"], cwd=empty, env=env)
        assert console.returncode == legacy.returncode == 0 and b"usage:" in console.stdout

    jobs, receipts = empty / "state", empty / "receipts"
    cases = (
        ("filing-fetch", ["--jobs-dir", str(jobs)], b"{", 2),
        ("ff-statements", [], b"{", 2),
        ("ff-job", ["--jobs-dir", str(jobs), "list_jobs"], b"", 0),
        ("ff-scheduled-refresh", ["--jobs-dir", str(jobs), "status"], b"", 0),
        ("ff-t3-receipt", ["--receipts-dir", str(receipts), "get", "--run-id", "missing"], b"", 2),
    )
    env["RESEARCH_FEEDBACK_DIR"] = str(empty / "feedback")
    for command, args, data, expected in cases:
        scoped_env = {**env, "RESEARCH_FEEDBACK_RUN_ID": command, "RESEARCH_FEEDBACK_ATTEMPT_ID": "first"}
        actual = _invoke([bin_dir / (command + suffix), *args], cwd=empty, env=scoped_env, data=data)
        assert actual.returncode == expected, (command, actual.stdout, actual.stderr)
        assert isinstance(json.loads(actual.stdout), dict)
    assert not receipts.exists()

    feedback = _invoke(
        [bin_dir / ("ff-job-feedback" + suffix), "get-direct-run", "--jobs-dir", jobs,
         "--run-id", "filing-fetch", "--attempt-id", "first"], cwd=empty, env=env,
    )
    assert feedback.returncode == 0, feedback.stderr
    frozen = json.loads(feedback.stdout)["result"]
    assert frozen["outcome"]["status"] == "request_error"
    assert frozen["implementation_version"].startswith("sha256-")

    if os.name == "nt":
        # The real watchdog launches the installed sibling module. This uses a disabled
        # isolated schedule and never creates or changes any host scheduler task.
        watchdog = _invoke(
            [bin_dir / ("ff-scheduled-windows" + suffix), "run", "--python", python,
             "--config", empty / "not-configured.json", "--jobs-dir", jobs,
             "--tick-timeout-seconds", "20"], cwd=empty, env=env,
        )
        assert watchdog.returncode == 0, (watchdog.stdout, watchdog.stderr)
