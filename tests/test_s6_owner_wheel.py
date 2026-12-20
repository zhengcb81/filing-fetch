"""Exercise published owner commands from a genuinely installed wheel."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]


def _invoke(command, *, cwd, env, data=b"", timeout=90):
    return subprocess.run(
        [str(item) for item in command], input=data, capture_output=True, check=False,
        cwd=cwd, env=env, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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
    shutil.copytree(root / "src", source / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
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
        "filing-fetch": "filing_fetch.jobs.fetch_filing",
        "ff-statements": "filing_fetch.statements.fetch_statements",
        "ff-job": "filing_fetch.jobs.ff_job",
        "ff-job-feedback": "filing_fetch.jobs.ff_job_feedback",
        "ff-scheduled-refresh": "filing_fetch.refresh.ff_scheduled_refresh",
        "ff-scheduled-windows": "filing_fetch.refresh.ff_scheduled_windows",
        "ff-t3-receipt": "filing_fetch.transcripts.ff_t3_receipt",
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
        "from filing_fetch.jobs.ff_job import console_main; raise SystemExit(console_main())"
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


# ---------------------------------------------------------------------------
# B-03 close-out: the installed wheel must carry the whole acquisition and
# recovery loop, not just `--help`.  These tests reuse the same build recipe
# (real wheel, fresh venv, empty working directory, cleared PYTHONPATH, local
# fixture services) but drive the public CLI end to end and strictly offline.
# ---------------------------------------------------------------------------

FILING_SHA = "8373faed968684e6568203cc7a1c43b3819f840437eb3f2d770cbc32d35572f3"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ensure_timezone_data(python):
    """Give the isolated venv the IANA database its schedule vocabulary needs.

    The wheel declares ``tzdata; sys_platform == 'win32'`` because Windows has
    no system zone database, but this test installs the wheel with
    ``--no-deps`` to stay offline. Copying the already-installed copy into the
    venv reproduces exactly that declared dependency without a network fetch;
    on a host that already resolves zone names (Linux, or Windows with the
    package present) nothing is copied at all.
    """
    probe = subprocess.run(
        [str(python), "-c", "import zoneinfo; zoneinfo.ZoneInfo('Europe/London')"],
        capture_output=True, check=False,
    )
    if probe.returncode == 0:
        return
    try:
        import tzdata
    except ImportError:  # pragma: no cover - a host without the package
        return
    located = subprocess.run(
        [str(python), "-c", "import site; print(site.getsitepackages()[0])"],
        capture_output=True, check=True, text=True,
    )
    target = Path(located.stdout.strip().splitlines()[0]) / "tzdata"
    shutil.copytree(Path(tzdata.__file__).resolve().parent, target)


def _install_wheel(tmp_path):
    """Build the repo wheel and install it into a fresh venv; return the paths."""
    source, dist, installed = (tmp_path / name for name in ("src", "dist", "venv"))
    source.mkdir()
    shutil.copy2(ROOT / "pyproject.toml", source)
    shutil.copytree(ROOT / "scripts", source / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    build_env = dict(os.environ)
    for key in tuple(build_env):
        if key.upper().startswith(("PYTHON", "RESEARCH_FEEDBACK_", "FILING_FETCH_OWNER_ROOT")):
            build_env.pop(key)
    build_env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    _checked([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-index",
              "--no-build-isolation", "--wheel-dir", dist, "."], cwd=source, env=build_env)
    wheel, = dist.glob("filing_fetch-*.whl")
    venv.EnvBuilder(with_pip=True).create(installed)
    bin_dir = installed / ("Scripts" if os.name == "nt" else "bin")
    suffix = ".exe" if os.name == "nt" else ""
    python = bin_dir / ("python" + suffix)
    _checked([python, "-m", "pip", "install", "--no-deps",
              "--no-index", wheel], cwd=tmp_path, env=build_env)
    shutil.rmtree(source)
    _ensure_timezone_data(python)
    return bin_dir, python, suffix


def _filing_harness(tmp_path, *, scenario, operations=("catalog", "query", "local_prepare", "open",
                                                       "transcript_import", "financial_statements")):
    """One isolated owner deployment: empty cwd, fixture services, no PYTHONPATH."""
    base = tmp_path / "owner-deployment"
    empty, service_dir = base / "empty-cwd", base / "service"
    empty.mkdir(parents=True)
    service_dir.mkdir()
    service = service_dir / "independent_service.py"
    service.write_text(
        (ROOT / "tests/fixtures/public_operation_isolation/independent_service.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    log = base / "calls.jsonl"
    log.write_text("", encoding="utf-8")
    config = base / "company_wiki.json"
    config.write_text(json.dumps({
        "schema_version": "1.0",
        "connection": {"cwd": str(empty),
                       "commands": {name: [sys.executable, "-B", str(service), name]
                                    for name in operations}},
    }, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    for name in ("PYTHONPATH", "PYTHONSTARTUP", "RESEARCH_FEEDBACK_DIR",
                 "FILING_FETCH_OWNER_ROOT", "FMP_API_KEY", "FMP_API_KEY_FILE"):
        env.pop(name, None)
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               MBFF_CALL_LOG=str(log), MBFF_SCENARIO=scenario, MBFF_EMPTY_CWD=str(empty))
    return {"base": base, "empty": empty, "log": log, "config": config, "env": env}


def _acquire(bin_dir, suffix, harness, request_file, *, cwd_empty, run_id="wheel-acquire"):
    env = {**harness["env"],
           "RESEARCH_FEEDBACK_DIR": str(harness["base"] / "feedback"),
           "RESEARCH_FEEDBACK_RUN_ID": run_id,
           "RESEARCH_FEEDBACK_ATTEMPT_ID": "one"}
    env.pop("PYTHONPATH", None)
    return _invoke(
        [bin_dir / ("filing-fetch" + suffix), "--config", str(harness["config"]),
         "--request-file", str(request_file)],
        cwd=harness["empty"] if cwd_empty else harness["base"], env=env, timeout=120,
    )


def _operations(log_path):
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


_FILING_REQUEST = {
    "schema_version": "2.0",
    "company_query": "AMD",
    "market": "US",
    "document_kind": "annual_report",
    "mode": "exact",
    "fiscal_year": 2025,
    "as_of_date": "2026-07-18",
    "filing_intent": "fetch_if_missing",
    "acquisition_limits": {"max_bytes": 5_000_000, "timeout_seconds": 30, "max_cost_usd": "1.00"},
}


def test_installed_wheel_acquires_once_then_reuses_without_new_downloads(tmp_path):
    """discovery -> ensure --allow-download -> SHA-256 receipt -> second reuse."""
    bin_dir, _python, suffix = _install_wheel(tmp_path)
    harness = _filing_harness(tmp_path, scenario="ensure_download_once")
    request_file = harness["base"] / "request.json"
    request_file.write_text(json.dumps(_FILING_REQUEST), encoding="utf-8")

    first = _acquire(bin_dir, suffix, harness, request_file, cwd_empty=True)
    assert first.returncode == 0, (first.stdout, first.stderr)
    acquired = json.loads(first.stdout)
    filing = acquired["filing"]
    # One real acquisition, and the stored reference names the original bytes.
    assert filing["resolution_outcome"] == "downloaded_new"
    assert filing["download_events"] == 1 and acquired["downloads"] == 1
    assert filing["source_ref"]["content_sha256"] == FILING_SHA
    assert filing["source_ref"]["byte_size"] > 0

    ensure_calls = [call for call in _operations(harness["log"])
                    if call["operation"] == "catalog" and "ensure" in call["argv"]]
    assert len(ensure_calls) == 1
    argv = ensure_calls[0]["argv"]
    assert "--allow-download" in argv
    assert "--source-ref-v2" in argv
    # The acquisition is a configured owner call from the empty cwd; no
    # inherited PYTHONPATH can reach into a sibling checkout.
    assert ensure_calls[0]["cwd"] == str(harness["empty"])
    assert ensure_calls[0]["pythonpath"] is None

    second = _acquire(bin_dir, suffix, harness, request_file, cwd_empty=True,
                      run_id="wheel-acquire-2")
    assert second.returncode == 0, (second.stdout, second.stderr)
    reused = json.loads(second.stdout)
    assert reused["filing"]["resolution_outcome"] == "reused_existing"
    assert reused["filing"]["download_events"] == 0
    assert reused["downloads"] == 0
    # Same stored original, so the reference is byte-identical evidence.
    assert reused["filing"]["source_ref"] == filing["source_ref"]
    assert len([call for call in _operations(harness["log"])
                if call["operation"] == "catalog" and "ensure" in call["argv"]]) == 2

    feedback = _invoke(
        [bin_dir / ("ff-job-feedback" + suffix), "get-direct-run", "--run-id", "wheel-acquire",
         "--attempt-id", "one", "--jobs-dir", harness["base"] / "feedback-jobs"],
        cwd=harness["empty"], env={**harness["env"],
                                   "RESEARCH_FEEDBACK_DIR": str(harness["base"] / "feedback")},
    )
    assert feedback.returncode == 0, feedback.stderr
    frozen = json.loads(feedback.stdout)["result"]
    assert frozen["outcome"]["status"] == "source_candidate/downloaded_new"
    assert frozen["implementation_version"].startswith("sha256-")
    # The frozen receipt must show the acquisition, not a later reuse.
    assert "downloaded_new" in json.dumps(frozen["outcome"])


def _submit_job(bin_dir, suffix, harness, body, run_id="wheel-job-run"):
    env = {**harness["env"],
           "RESEARCH_FEEDBACK_DIR": str(harness["base"] / "feedback"),
           "RESEARCH_FEEDBACK_RUN_ID": run_id,
           "RESEARCH_FEEDBACK_ATTEMPT_ID": "original-attempt"}
    env.pop("PYTHONPATH", None)
    submit = _invoke(
        [bin_dir / ("ff-job" + suffix), "--jobs-dir", str(harness["jobs"]), "submit"],
        cwd=harness["empty"], env=env, data=json.dumps(body).encode("utf-8"),
    )
    assert submit.returncode == 0, (submit.stdout, submit.stderr)
    return json.loads(submit.stdout)["owner_job_id"]


def _job_env(harness, run_id):
    env = {**harness["env"],
           "RESEARCH_FEEDBACK_DIR": str(harness["base"] / "feedback"),
           "RESEARCH_FEEDBACK_RUN_ID": run_id,
           "RESEARCH_FEEDBACK_ATTEMPT_ID": "original-attempt"}
    env.pop("PYTHONPATH", None)
    return env


def test_installed_wheel_job_crash_recovery_reconciles_without_reacquiring(tmp_path):
    """submit -> run -> killed mid-flight -> unknown -> reconcile (0 downloads)."""
    bin_dir, _python, suffix = _install_wheel(tmp_path)
    harness = _filing_harness(tmp_path, scenario="ensure_download_once")
    harness["jobs"] = harness["base"] / "state"
    harness["jobs"].mkdir()
    # The parked catalog command makes the engine hold the owner call open, so
    # the kill lands after the durable "running" transition, not before it.
    park = harness["base"] / "park.py"
    park.write_text(
        "import time\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    connection = harness["base"] / "parked-config.json"
    connection.write_text(json.dumps({
        "schema_version": "1.0",
        "connection": {"cwd": str(harness["empty"]),
                       "commands": {"catalog": [sys.executable, "-B", str(park)]}},
    }, ensure_ascii=False), encoding="utf-8")

    body = {
        "schema_version": "ff-job/1",
        "command_id": "wheel-recovery-cmd",
        "kind": "filing.acquire",
        "idempotency_key": "wheel-recovery-idem",
        "request": {key: value for key, value in _FILING_REQUEST.items() if key != "mode"},
    }
    job_id = _submit_job(bin_dir, suffix, harness, body)
    assert job_id.startswith("ffjob-")
    assert len(_operations(harness["log"])) == 0, "a submission never launches the owner"

    record = harness["jobs"] / "jobs" / (job_id + ".json")
    env = _job_env(harness, "wheel-job-run")
    child = subprocess.Popen(
        [str(bin_dir / ("ff-job" + suffix)), "--jobs-dir", str(harness["jobs"]), "run",
         "--owner-job-id", job_id, "--config", str(connection), "--timeout-seconds", "20"],
        cwd=str(harness["empty"]), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                status = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                status = {}
            if status.get("status") == "running":
                break
            time.sleep(0.05)
        assert status.get("status") == "running", record.read_text(encoding="utf-8")[:400]
        assert child.poll() is None
        original = record.read_bytes()
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=15)
    assert child.returncode != 0

    # The dead runner flips the job to unknown and freezes the durable record.
    status = _invoke([bin_dir / ("ff-job" + suffix), "--jobs-dir", str(harness["jobs"]),
                      "get_status", "--owner-job-id", job_id],
                     cwd=harness["empty"], env=_job_env(harness, "wheel-job-status"))
    assert status.returncode == 0, status.stderr
    job = json.loads(status.stdout)["job"]
    assert job["status"] == "unknown" and job["status_known"] is False
    assert job["allowed_actions"] == ["reconcile"]
    assert job["cost_state"] == "unknown"
    assert record.read_bytes() == original

    # Reconcile is a read-only cold look at the owner: it must not acquire
    # again, and it must not certify spend for a run that was killed mid-flight.
    ensure_calls_before = [call for call in _operations(harness["log"]) if "ensure" in call["argv"]]
    reconcile = _invoke(
        [bin_dir / ("ff-job" + suffix), "--jobs-dir", str(harness["jobs"]), "act",
         "--owner-job-id", job_id, "--action", "reconcile",
         "--idempotency-key", "wheel-reconcile-1", "--config", str(harness["config"]),
         "--timeout-seconds", "30"],
        cwd=harness["empty"], env=_job_env(harness, "wheel-reconcile"),
    )
    assert reconcile.returncode == 0, (reconcile.stdout, reconcile.stderr)
    reconciled = json.loads(reconcile.stdout)["job"]
    assert reconciled["status"] == "succeeded"
    assert reconciled["cost_state"] == "unknown", "an interrupted run cannot certify spend"
    result = reconciled["result"]
    assert result["download_events"] == 0, "reconcile re-acquired the original"
    assert result["source_ref"]["content_sha256"] == FILING_SHA

    # Reconcile is idempotent: replaying it must not touch the owner again.
    operations_after_reconcile = _operations(harness["log"])
    ensure_calls = [call for call in operations_after_reconcile if "ensure" in call["argv"]]
    assert ensure_calls == ensure_calls_before, "reconcile acquired instead of cold-reading"
    replay = _invoke(
        [bin_dir / ("ff-job" + suffix), "--jobs-dir", str(harness["jobs"]), "act",
         "--owner-job-id", job_id, "--action", "reconcile",
         "--idempotency-key", "wheel-reconcile-1", "--config", str(harness["config"]),
         "--timeout-seconds", "30"],
        cwd=harness["empty"], env=_job_env(harness, "wheel-reconcile"),
    )
    assert replay.returncode == 0
    replayed = json.loads(replay.stdout)
    assert replayed["job"]["status"] == "succeeded"
    assert replayed["idempotent_replay"] is True
    assert replayed["action"] == "reconcile"
    assert _operations(harness["log"]) == operations_after_reconcile


def test_installed_wheel_scheduled_refresh_ticks_reuse_completed_sources(tmp_path):
    """ff-scheduled-refresh configure -> tick -> tick stays reuse-first."""
    bin_dir, _python, suffix = _install_wheel(tmp_path)
    deployment = tmp_path / "scheduled_refresh.json"
    (tmp_path / "exports.json").write_text(json.dumps({"rosters": {"primary": {
        "snapshot_id": "wheel-closeout-2026",
        "items": [{"entity_id": "issuer-1", "listing_id": "listing-1", "market": "US", "ticker": "AMD"}],
    }}}), encoding="utf-8")
    deployment.write_text(json.dumps({
        "schema_version": "ff-scheduled-refresh-deployment/1", "pinned_rosters": "exports.json",
    }), encoding="utf-8")

    discovery = tmp_path / "public_owner.py"
    discovery.write_text(
        "import json\n"
        "from pathlib import Path\n"
        "import sys\n"
        "\n"
        "operation = sys.argv[1]\n"
        "request = json.load(sys.stdin)\n"
        "with Path('calls.jsonl').open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps({'operation': operation, 'request': request}) + '\\n')\n"
        "if operation == 'discover':\n"
        "    identity = request['identity']\n"
        "    market = identity['market']\n"
        "    ref = {'schema_version': '2.0', 'document_id': 'public-source-' + market,\n"
        "           'source_id': 'native-source-' + market,\n"
        "           'content_sha256': '" + FILING_SHA + "',\n"
        "           'byte_size': 200, 'mime_type': 'application/pdf'}\n"
        "    response = {'schema_version': 'cwp-incremental-discovery/1',\n"
        "                'request_id': request['request_id'], 'next_cursor': None,\n"
        "                'coverage': 'complete',\n"
        "                'scope': {'identity': identity, 'source_market': market},\n"
        "                'usage': {'http_requests': 1, 'response_bytes': 302},\n"
        "                'candidates': [{'provider_document_id': 'accession-' + market,\n"
        "                    'provider': 'fixture-' + market, 'source_market': market,\n"
        "                    'document_kind': 'annual_report',\n"
        "                    'published_at': request['as_of_date'], 'source_ref': ref}]}\n"
        "else:\n"
        "    assert operation == 'read'\n"
        "    response = {'schema_version': 'cwp-incremental-read/1', 'run_id': request['run_id'],\n"
        "                'items': [{'state': 'read', 'source_ref': item,\n"
        "                    'result_ref': 'result-' + item['document_id'],\n"
        "                    'reused': True} for item in request['sources']]}\n"
        "print(json.dumps(response))\n",
        encoding="utf-8",
    )
    owner = tmp_path / "refresh-owner"
    owner.mkdir()
    empty_cwd = tmp_path / "refresh-empty-cwd"
    empty_cwd.mkdir()
    connection = tmp_path / "refresh-connection.json"
    connection.write_text(json.dumps({
        "schema_version": "1.0",
        "connection": {"cwd": str(owner), "commands": {
            "incremental_discover": [sys.executable, "-B", str(discovery), "discover"],
            "incremental_read": [sys.executable, "-B", str(discovery), "read"],
        }},
    }), encoding="utf-8")
    store = tmp_path / "refresh-store"
    env = dict(os.environ)
    for name in ("PYTHONPATH", "RESEARCH_FEEDBACK_DIR", "FILING_FETCH_OWNER_ROOT"):
        env.pop(name, None)
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")

    fixed = [str(bin_dir / ("ff-scheduled-refresh" + suffix)), "--config", str(connection),
             "--jobs-dir", str(store), "--refresh-config", str(deployment)]

    def run(*args, body=None):
        command = [*fixed, *args]
        if body is not None:
            # The mutating subcommands read their request document from stdin.
            command.append("--request-stdin")
        result = _invoke(command, cwd=empty_cwd, env=env,
                         data=(json.dumps(body).encode("utf-8") if body is not None else b""))
        assert result.returncode == 0, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    run("configure", body={
        "schema_version": "ff-scheduled-refresh-config/1",
        "settings": {
            "enabled": True,
            "cadence": {"frequency": "daily", "local_time": "07:30", "time_zone": "Europe/London"},
            "roster": {"mode": "pinned", "roster_ref": "primary"},
            "document_kinds": ["annual_report"],
            "transcripts_enabled": False,
            "reading_level": "local",
            "backlog_enabled": False,
        },
    })
    first = run("tick")
    assert first["last_run"]["counts"]["read"] == 1
    assert first["last_run"]["roster_snapshot_id"] == "wheel-closeout-2026"
    calls_after_first = (owner / "calls.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(calls_after_first) >= 2
    second = run("tick")
    assert second["last_run"]["counts"]["reused"] == second["last_run"]["counts"]["read"] == 1
    assert second["last_run"]["counts"]["downloaded"] == 0
    assert (owner / "calls.jsonl").read_text(encoding="utf-8").splitlines() == calls_after_first
    assert len(run("runs")["items"]) == 1
    status = run("status")
    assert status["effective_limits"]
