"""Exercise published owner commands from a genuinely installed wheel."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv
from xml.etree import ElementTree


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
        if key.upper().startswith(("PYTHON", "RESEARCH_FEEDBACK_", "FILING_FETCH_OWNER_ROOT")):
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

    # A direct call has a CWP owner even if no separate durable FF job was requested.
    connector = empty / "statement_port.py"
    connector.write_text(
        "import json, sys\n"
        "query = json.load(sys.stdin)\n"
        "assert query['intent'] == 'fetch_if_missing'\n"
        "assert query['acquisition_limits']['max_bytes'] == 128\n"
        "print(json.dumps({'schema_version': 'financial-statements-response/1', "
        "'status': 'complete', 'statements': [], "
        "'usage': {'http_requests': 1, 'response_bytes': 0, 'cost_usd': '0'}}))\n",
        encoding="utf-8",
    )
    connection = empty / "connection.json"
    connection.write_text(
        json.dumps({"schema_version": "1.0", "connection": {
            "cwd": str(empty), "commands": {"financial_statements": [str(python), "-B", str(connector)]},
        }}),
        encoding="utf-8",
    )
    request = {
        "schema_version": "financial-statements-request/1",
        "company_query": "Synthetic issuer",
        "intent": "fetch_if_missing",
        "acquisition_limits": {"max_bytes": 128, "timeout_seconds": 5, "max_cost_usd": "0"},
    }
    direct = _invoke([bin_dir / ("ff-statements" + suffix), "--config", connection], cwd=empty,
                     env={**env, "RESEARCH_FEEDBACK_RUN_ID": "direct-acquire", "RESEARCH_FEEDBACK_ATTEMPT_ID": "one"},
                     data=json.dumps(request).encode("utf-8"))
    assert direct.returncode == 0 and json.loads(direct.stdout)["status"] == "complete"
    paid = _invoke([bin_dir / ("ff-job-feedback" + suffix), "get-statement-run",
                    "--run-id", "direct-acquire", "--attempt-id", "one"], cwd=empty, env=env)
    assert json.loads(paid.stdout)["result"]["outcome"]["usage"]["http_requests"] == 1

    unbound = _invoke([bin_dir / ("ff-job" + suffix), "list_jobs"], cwd=empty, env=env)
    assert unbound.returncode == 2 and b"FILING_FETCH_OWNER_ROOT" in unbound.stderr

    deployed_wheel = empty / "scripts"
    _checked([python, "-m", "pip", "install", "--no-deps", "--no-index", "--target",
              deployed_wheel, wheel], cwd=empty, env=env)
    probe = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from ff_job import console_main; raise SystemExit(console_main())"
    )
    renamed = _invoke([python, "-I", "-B", "-c", probe, deployed_wheel, "list_jobs"], cwd=empty, env=env)
    assert renamed.returncode == 2 and b"FILING_FETCH_OWNER_ROOT" in renamed.stderr

    deployment = empty / "schedule.json"
    deployment.write_text('{"schema_version": "ff-scheduled-refresh-deployment/1"}', encoding="utf-8")
    status = _invoke([bin_dir / ("ff-scheduled-refresh" + suffix), "--jobs-dir", jobs,
                      "--refresh-config", deployment, "status"], cwd=empty, env=env)
    assert status.returncode == 0 and json.loads(status.stdout)["effective_limits"]

    owner = empty / "owner"
    owner_env = {
        key: value for key, value in env.items() if key != "RESEARCH_FEEDBACK_DIR"
    }
    owner_env.update(FILING_FETCH_OWNER_ROOT=str(owner), RESEARCH_FEEDBACK_RUN_ID="shared-owner",
                     RESEARCH_FEEDBACK_ATTEMPT_ID="one")
    installed_filing = bin_dir / ("filing-fetch" + suffix)
    from test_ff_g02_candidate_diagnostics import _assert_public_candidate_cli

    candidates_root = empty / "candidate-diagnostics"
    candidates_root.mkdir()
    _assert_public_candidate_cli(candidates_root, [str(installed_filing)], env=env)

    rejected = _invoke([installed_filing], cwd=empty, env=owner_env, data=b"{")
    assert rejected.returncode == 2 and json.loads(rejected.stdout)["status"] == "request_error"
    expected = owner / ".ff_jobs" / "observations-direct-runs"
    receipt, = expected.glob("*.json")
    original = receipt.read_bytes()
    reader = bin_dir / ("ff-job-feedback" + suffix)
    restored = _invoke([reader, "get-direct-run", "--run-id", "shared-owner", "--attempt-id", "one"],
                       cwd=empty, env=owner_env)
    assert restored.returncode == 0 and json.loads(restored.stdout)["state"] == "done"
    assert receipt.read_bytes() == original
    outbox = empty / "detached-outbox"
    retained = outbox.with_name(outbox.name + "-direct-runs")
    retained.mkdir()
    retained_receipt = retained / receipt.name
    shutil.copy2(receipt, retained_receipt)
    offer = _invoke([reader, "flush-observations", "--observations-dir", outbox], cwd=empty, env=env)
    assert offer.returncode == 0 and json.loads(offer.stdout)["direct_offers"] == 1
    again = _invoke([reader, "flush-observations", "--observations-dir", outbox], cwd=empty, env=env)
    assert again.returncode == 0 and json.loads(again.stdout)["direct_offers"] == 0
    assert retained_receipt.read_bytes() == original

    bad_env = {**env, "FILING_FETCH_OWNER_ROOT": "~missing-ff-user/owner"}
    bad_help = _invoke([bin_dir / ("ff-job" + suffix), "--help"], cwd=empty, env=bad_env)
    assert bad_help.returncode == 0
    explicit_job = _invoke([bin_dir / ("ff-job" + suffix), "--jobs-dir", jobs, "list_jobs"],
                           cwd=empty, env=bad_env)
    assert explicit_job.returncode == 0

    if os.name == "nt":
        preview = _invoke([bin_dir / ("ff-scheduled-windows" + suffix), "preview", "--python", python,
                           "--tick-timeout-seconds", "20"], cwd=empty, env=owner_env)
        assert preview.returncode == 0, preview.stderr
        task = ElementTree.fromstring(json.loads(preview.stdout)["definition"])
        action = task.find(".//{*}Exec")
        assert action is not None and action.findtext("{*}WorkingDirectory") == str(owner)
        arguments = action.findtext("{*}Arguments")
        assert arguments and subprocess.list2cmdline(["--owner-root", str(owner)]) in arguments
        replay = subprocess.run(
            f'{subprocess.list2cmdline([str(python)])} {arguments}', stdin=subprocess.DEVNULL,
            cwd=empty, env=env, capture_output=True, check=False, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert replay.returncode == 0, (replay.stdout, replay.stderr)
    assert not list(installed.rglob(".ff_jobs")) and not list(installed.rglob(".ff_t3_assurance"))
