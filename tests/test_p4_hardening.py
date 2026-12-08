"""Phase-4 hardening tests: FF-02 syncer upgrades and FF-03 settings/env/gate fixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import ff_financial_statements  # noqa: E402
import ff_job_runner  # noqa: E402
import pre_push_gate  # noqa: E402
import sync_installs_b3 as installer  # noqa: E402
from ff_errors import FilingFetchError  # noqa: E402
from ff_et_configuration import TranscriptToolSettings  # noqa: E402
from filing_fetch import clock  # noqa: E402
from filing_fetch.adapters.catalog import load_company_wiki_root  # noqa: E402
from filing_fetch.domain.settings import DEFAULT_SETTINGS, FFSettings  # noqa: E402
from filing_fetch.usecases import job_actions, job_execution  # noqa: E402
from filing_fetch.usecases.resolve import prepare_filing_execution  # noqa: E402


def _make_canonical(tmp_path: Path) -> Path:
    root = tmp_path / "canonical"
    files = {
        "SKILL.md": b"# filing-fetch\n",
        "CHANGELOG.md": b"# changes\n",
        "config/company_wiki.json": b'{"schema_version": "1.0", "company_wiki_root": "${USER_PROFILE}/wiki"}\n',
        "scripts/fetch_filing.py": b"print('fetch')\n",
        "scripts/filing_fetch/domain/settings.py": b"DEFAULT = 900.0\n",
        "references/identity.md": b"identity\n",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    }


# ---------------------------------------------------------------------------
# FF-02: 4 default destinations, idempotent re-sync, lazy Path.home(),
#        orphan file drift detection, WinError {5, 32, 33} retry.
# ---------------------------------------------------------------------------


def test_default_destinations_include_all_four_global_roots(tmp_path: Path) -> None:
    fake_home = tmp_path / "profile-home"
    destinations = installer.default_destinations(fake_home)
    assert destinations == (
        fake_home / ".agents" / "skills",
        fake_home / ".claude" / "skills",
        fake_home / ".codex" / "skills",
        fake_home / ".gemini" / "config" / "skills",
    )


def test_clean_dir_install_syncs_all_four_defaults_and_resync_writes_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    canonical = _make_canonical(tmp_path)
    fake_home = tmp_path / "clean-home"
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert installer.main(["--install", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["status"] == "completed"
    assert len(first["targets"]) == 4

    expected_manifest = set(installer.manifest(canonical))
    expected_roots = {
        str((dest / installer.SKILL).resolve())
        for dest in installer.default_destinations(fake_home)
    }
    assert {row["physical_target"] for row in first["targets"]} == expected_roots
    snapshots = {}
    for row in first["targets"]:
        assert set(row["written"]) == expected_manifest
        assert row["not_written"] == []
        assert row["runtime_byte_complete"] is True
        target_root = Path(row["physical_target"])
        snapshots[row["physical_target"]] = _snapshot(target_root)

    # Second install must be a zero-write idempotent no-op across all 4 targets.
    assert installer.main(["--install", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["status"] == "completed"
    for row in second["targets"]:
        assert row["written"] == []
        assert row["not_written"] == []
        assert row["runtime_byte_complete"] is True
        assert _snapshot(Path(row["physical_target"])) == snapshots[row["physical_target"]]

    # Read-only check exits 0 across all 4 targets.
    assert installer.main(["--check", "--json"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert all(row["needs_update"] == [] for row in checked["targets"])


def test_lazy_path_home_allows_import_and_explicit_destination_without_home_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. In-process: failing Path.home() must never affect explicit --destination calls.
    canonical = _make_canonical(tmp_path)
    dest = tmp_path / "explicit-skills"
    monkeypatch.setattr(installer, "CANONICAL", canonical)

    def broken_home(cls):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(broken_home))
    assert installer.main(["--install", "--destination", str(dest), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
    assert set(payload["targets"][0]["written"]) == set(installer.manifest(canonical))

    # 2. Fresh subprocess with HOME/USERPROFILE/HOMEDRIVE/HOMEPATH stripped.
    sub_dest = tmp_path / "profileless-dest"
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in {"HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"}
    }
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    import_probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import sync_installs_b3; print('ok')",
            str(TOOLS),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert import_probe.returncode == 0, import_probe.stderr
    assert import_probe.stdout.strip() == "ok"

    cli_plan = subprocess.run(
        [
            sys.executable,
            "-B",
            str(TOOLS / "sync_installs_b3.py"),
            "--plan",
            "--destination",
            str(sub_dest),
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert cli_plan.returncode == 0, cli_plan.stderr
    plan_doc = json.loads(cli_plan.stdout)
    assert plan_doc["schema_version"] == "ff-install-plan/1"
    assert not sub_dest.exists()


def test_orphan_drift_detection_reports_retired_owned_files_and_preserves_user_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    canonical = _make_canonical(tmp_path)
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    dest = tmp_path / "skills"
    assert installer.sync(dest)["status"] == "completed"
    assert installer.detect_orphan_files(dest) == []

    root = dest / installer.SKILL
    # Retired canonical files inside owned subtrees.
    retired_files = [
        "references/retired_spec.md",
        "scripts/filing_fetch/domain/obsolete_module.py",
        "scripts/retired_old_script.py",
    ]
    for rel in retired_files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"retired canonical payload\n")

    # User configuration, credentials, excluded caches, and unowned dirs must never be flagged or touched.
    user_files = {
        "config/company_wiki.json": b'{"schema_version": "1.0", "company_wiki_root": "custom"}\n',
        "config/FMP_API_KEY.txt": b"USER_CREDENTIAL_FIXTURE\n",
        ".env": b"LOCAL_ENV=1\n",
        "scripts/.env": b"SCRIPT_ENV=1\n",
        "scripts/FMP_API_KEY.txt": b"SCRIPT_KEY_FIXTURE\n",
        "scripts/__pycache__/cached.pyc": b"bytecode\n",
        "output/report.json": b"{}\n",
    }
    for rel, content in user_files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    before_user = {rel: ((root / rel).read_bytes(), (root / rel).stat().st_mtime_ns) for rel in user_files}
    before_retired = {rel: ((root / rel).read_bytes(), (root / rel).stat().st_mtime_ns) for rel in retired_files}

    # Ensure orphan detection never hashes/reads orphan or credential file contents.
    original_sha = installer._sha

    def guarded_sha(path: Path) -> str:
        if path.is_relative_to(root):
            rel = path.relative_to(root).as_posix()
            assert rel not in set(retired_files), f"orphan file bytes must not be read: {rel}"
            assert rel not in set(user_files), f"user file bytes must not be read: {rel}"
        return original_sha(path)

    monkeypatch.setattr(installer, "_sha", guarded_sha)

    assert installer.detect_orphan_files(dest) == sorted(retired_files)

    # --check --check-orphans exits 1 and surfaces the exact orphans in JSON.
    assert installer.main(["--check", "--check-orphans", "--dest", str(dest), "--json"]) == 1
    checked = json.loads(capsys.readouterr().out)
    row = checked["targets"][0]
    assert row["needs_update"] == []
    assert row["orphan_scan"] == "EVALUATED"
    assert row["orphan_files"] == sorted(retired_files)
    assert row["orphan_check_errors"] == []

    # --plan --check-orphans exits 0 (zero-write preview) with the same orphan report.
    assert installer.main(["--plan", "--check-orphans", "--dest", str(dest), "--json"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["targets"][0]["orphan_files"] == sorted(retired_files)

    # --install --check-orphans never deletes orphans or touches user config/credentials.
    assert installer.main(["--install", "--check-orphans", "--dest", str(dest), "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "completed"
    assert applied["targets"][0]["orphan_files"] == sorted(retired_files)
    for rel, expected in before_user.items():
        assert ((root / rel).read_bytes(), (root / rel).stat().st_mtime_ns) == expected
    for rel, expected in before_retired.items():
        assert ((root / rel).read_bytes(), (root / rel).stat().st_mtime_ns) == expected


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_replace_retries_transient_winerrors_and_preserves_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    winerror: int,
) -> None:
    canonical = _make_canonical(tmp_path)
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    dest = tmp_path / "skills"

    events: list[str] = []
    real_fsync = installer.os.fsync
    real_replace = installer.os.replace
    replace_attempts = 0
    sleeps: list[float] = []

    def tracking_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def flaky_replace(source: Path, target: Path) -> None:
        nonlocal replace_attempts
        replace_attempts += 1
        events.append(f"replace-{replace_attempts}")
        if replace_attempts <= 2:
            err = PermissionError(13, f"transient winerror {winerror}")
            setattr(err, "winerror", winerror)
            raise err
        real_replace(source, target)

    monkeypatch.setattr(installer.os, "fsync", tracking_fsync)
    monkeypatch.setattr(installer.os, "replace", flaky_replace)
    monkeypatch.setattr(installer.time, "sleep", lambda delay: sleeps.append(delay))

    result = installer.sync(dest, files=["SKILL.md"])
    assert result["status"] == "completed"
    assert result["targets"][0]["written"] == ["SKILL.md"]
    assert replace_attempts == 3
    assert len(sleeps) == 2
    assert events == ["fsync", "replace-1", "replace-2", "replace-3"]
    assert (dest / installer.SKILL / "SKILL.md").read_bytes() == (canonical / "SKILL.md").read_bytes()
    assert not list((dest / installer.SKILL).rglob(".ff-install-*"))


def test_replace_retry_exhaustion_and_permanent_error_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _make_canonical(tmp_path)
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    dest = tmp_path / "skills"

    attempts = 0

    def always_locked(source: Path, target: Path) -> None:
        nonlocal attempts
        attempts += 1
        err = PermissionError(13, "persistent winerror 32")
        setattr(err, "winerror", 32)
        raise err

    monkeypatch.setattr(installer.os, "replace", always_locked)
    monkeypatch.setattr(installer.time, "sleep", lambda _: None)

    failed = installer.sync(dest, files=["SKILL.md"])
    assert failed["status"] == "failed"
    assert attempts == installer._REPLACE_RETRY_ATTEMPTS
    assert not (dest / installer.SKILL / "SKILL.md").exists()
    assert not list((dest / installer.SKILL).rglob(".ff-install-*"))

    # Permanent non-WinError OSError must not retry.
    non_transient_attempts = 0

    def permanent_failure(source: Path, target: Path) -> None:
        nonlocal non_transient_attempts
        non_transient_attempts += 1
        raise OSError("permanent disk failure")

    monkeypatch.setattr(installer.os, "replace", permanent_failure)
    failed_once = installer.sync(dest, files=["SKILL.md"])
    assert failed_once["status"] == "failed"
    assert non_transient_attempts == 1


# ---------------------------------------------------------------------------
# FF-03: Remove sibling guess in pre_push_gate, typed FFSettings, env overrides
# ---------------------------------------------------------------------------


def test_pre_push_gate_never_guesses_sibling_revenue_forecast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ff = tmp_path / "filing-fetch"
    fake_ff.mkdir()
    sibling_rf = tmp_path / "revenue-forecast"
    (sibling_rf / "config").mkdir(parents=True)
    (sibling_rf / "config" / "filing_fetch.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(pre_push_gate, "PROJECT_ROOT", fake_ff)
    monkeypatch.delenv(pre_push_gate.REVENUE_ROOT_ENV, raising=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(pre_push_gate, "_run", lambda cmd, label, **kw: calls.append(cmd) or 0)

    # Even though a sibling revenue-forecast dir exists, unconfigured gate must skip cleanly.
    assert pre_push_gate._config_doctor_gate() == 0
    assert calls == []

    # Explicit env var runs config_doctor against the configured root.
    monkeypatch.setenv(pre_push_gate.REVENUE_ROOT_ENV, str(sibling_rf))
    assert pre_push_gate._config_doctor_gate() == 0
    assert len(calls) == 1
    assert "--revenue-root" in calls[0]
    assert str(sibling_rf) in calls[0]

    # Explicit CLI arg overrides env var.
    other_rf = tmp_path / "explicit-rf"
    other_rf.mkdir()
    calls.clear()
    assert pre_push_gate._config_doctor_gate(other_rf) == 0
    assert len(calls) == 1
    assert str(other_rf) in calls[0]

    # Explicit nonexistent root fails cleanly instead of silently skipping.
    missing = tmp_path / "missing-rf"
    assert pre_push_gate._config_doctor_gate(missing) == 1


def test_ff_settings_defaults_validation_and_from_env(tmp_path: Path) -> None:
    assert DEFAULT_SETTINGS.filing_timeout_seconds == 900.0
    assert DEFAULT_SETTINGS.statements_timeout_seconds == 300.0
    assert DEFAULT_SETTINGS.job_action_timeout_seconds == 300.0
    assert DEFAULT_SETTINGS.job_action_lock_timeout_seconds == 5.0
    assert DEFAULT_SETTINGS.job_reconcile_lock_timeout_seconds == 10.0
    assert DEFAULT_SETTINGS.job_run_lock_timeout_seconds == 10.0
    assert DEFAULT_SETTINGS.max_stdout_bytes == 32 * 1024 * 1024
    assert DEFAULT_SETTINGS.max_stderr_bytes == 64 * 1024
    assert DEFAULT_SETTINGS.cleanup_grace_seconds == 2.5

    for bad_kwargs in (
        {"filing_timeout_seconds": 0.0},
        {"filing_timeout_seconds": -1.0},
        {"filing_timeout_seconds": float("nan")},
        {"filing_timeout_seconds": float("inf")},
        {"filing_timeout_seconds": True},
        {"max_stdout_bytes": 0},
        {"max_stdout_bytes": True},
        {"job_action_lock_timeout_seconds": -5.0},
        {"job_run_lock_timeout_seconds": 0.0},
    ):
        with pytest.raises(ValueError):
            FFSettings(**bad_kwargs)

    with pytest.raises(TypeError):
        FFSettings(company_wiki_root="not-a-path")  # type: ignore[arg-type]

    wiki = tmp_path / "wiki"
    tool = tmp_path / "et.py"
    parsed = FFSettings.from_env(
        {
            "FF_FILING_TIMEOUT_SECONDS": "450",
            "FF_STATEMENTS_TIMEOUT_SECONDS": "120",
            "FF_JOB_ACTION_TIMEOUT_SECONDS": "90",
            "FF_JOB_ACTION_LOCK_TIMEOUT_SECONDS": "3.5",
            "FF_JOB_RECONCILE_LOCK_TIMEOUT_SECONDS": "7.5",
            "FF_JOB_RUN_LOCK_TIMEOUT_SECONDS": "8.5",
            "FF_MAX_STDOUT_BYTES": "65536",
            "FF_MAX_STDERR_BYTES": "4096",
            "FF_CLEANUP_GRACE_SECONDS": "1.5",
            "FF_COMPANY_WIKI_ROOT": str(wiki),
            "FF_TRANSCRIPT_TOOL": str(tool),
        }
    )
    assert parsed.filing_timeout_seconds == 450.0
    assert parsed.statements_timeout_seconds == 120.0
    assert parsed.job_action_timeout_seconds == 90.0
    assert parsed.job_action_lock_timeout_seconds == 3.5
    assert parsed.job_reconcile_lock_timeout_seconds == 7.5
    assert parsed.job_run_lock_timeout_seconds == 8.5
    assert parsed.max_stdout_bytes == 65536
    assert parsed.max_stderr_bytes == 4096
    assert parsed.cleanup_grace_seconds == 1.5
    assert parsed.company_wiki_root == wiki
    assert parsed.transcript_tool == tool


def test_ff_settings_wired_into_resolve_jobs_and_statements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. prepare_filing_execution consumes FFSettings.filing_timeout_seconds
    monkeypatch.setattr(clock.time, "monotonic", lambda: 1000.0)
    request = {
        "schema_version": "2.0",
        "company_query": "AMD",
        "market": "US",
        "document_kind": "annual_report",
        "fiscal_year": 2025,
        "mode": "exact",
        "filing_intent": "reuse_only",
        "as_of_date": "2026-11-10",
    }
    custom = FFSettings(
        filing_timeout_seconds=42.0,
        statements_timeout_seconds=77.0,
        job_action_timeout_seconds=88.0,
        job_action_lock_timeout_seconds=2.5,
        job_reconcile_lock_timeout_seconds=6.5,
        job_run_lock_timeout_seconds=7.5,
        max_stdout_bytes=12345,
    )
    execution = prepare_filing_execution(request, source_ref_v2=True, settings=custom)
    assert execution.deadline == pytest.approx(1042.0)

    # 2. job_actions & job_execution consume lock timeouts from FFSettings
    lock_timeouts: list[float] = []

    class DummyLock:
        def release(self) -> None:
            pass

    class DummyStore:
        def __init__(self, record: dict) -> None:
            self._record = record

        def acquire_lock(self, owner_job_id: str, *, timeout_seconds: float) -> DummyLock:
            lock_timeouts.append(timeout_seconds)
            return DummyLock()

        def load(self, owner_job_id: str) -> dict:
            return self._record

        def load_checked(self, owner_job_id: str, *, fix: bool = False) -> tuple[dict, bool]:
            return self._record, False

    class DummyDiagnostics:
        def publish(self, record: dict, *, started: bool) -> None:
            pass

    terminal_record = {
        "owner_job_id": "ffjob-1234567890ab",
        "status": "succeeded",
        "actions": [{"action": "cancel", "idempotency_key": "k1"}],
    }
    job_actions.act(
        DummyStore(terminal_record),
        "ffjob-1234567890ab",
        action="cancel",
        idempotency_key="k1",
        sources=None,  # type: ignore[arg-type]
        diagnostics=DummyDiagnostics(),  # type: ignore[arg-type]
        settings=custom,
    )
    assert lock_timeouts == [2.5]

    unknown_record = {
        "owner_job_id": "ffjob-1234567890ab",
        "status": "unknown",
        "kind": "filing.acquire",
        "request": request,
        "actions": [],
    }
    reconcile_store = DummyStore(unknown_record)
    with patch("ff_job_recovery.query_recovery", side_effect=RuntimeError("stop-after-lock")):
        with pytest.raises(RuntimeError, match="stop-after-lock"):
            job_actions.reconcile(
                reconcile_store,
                "ffjob-1234567890ab",
                idempotency_key="k2",
                sources=None,  # type: ignore[arg-type]
                diagnostics=DummyDiagnostics(),  # type: ignore[arg-type]
                settings=custom,
            )
    assert lock_timeouts == [2.5, 6.5]

    job_execution.run_job(
        DummyStore(terminal_record),
        "ffjob-1234567890ab",
        coordinates=None,  # type: ignore[arg-type]
        engine=None,  # type: ignore[arg-type]
        diagnostics=DummyDiagnostics(),  # type: ignore[arg-type]
        timeout_seconds=42.0,
        settings=custom,
    )
    assert lock_timeouts == [2.5, 6.5, 7.5]

    # 3. ff_job_runner.act forwards FFSettings.job_action_timeout_seconds & lock settings
    captured_sources: list[float] = []
    with patch.object(
        ff_job_runner.job_actions,
        "act",
        side_effect=lambda *a, **kw: captured_sources.append(kw["sources"].timeout_seconds)
        or (terminal_record, True),
    ):
        ff_job_runner.act(
            DummyStore(terminal_record),  # type: ignore[arg-type]
            "ffjob-1234567890ab",
            action="cancel",
            idempotency_key="k1",
            settings=custom,
        )
    assert captured_sources == [88.0]

    # 4. ff_financial_statements.fetch_statements forwards FFSettings timeout & stdout cap
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    config = tmp_path / "company_wiki.json"
    config.write_text(
        json.dumps({"schema_version": "1.0", "company_wiki_root": str(wiki)}), encoding="utf-8"
    )
    stmt_request = {
        "schema_version": "financial-statements-request/1",
        "company_query": "600519",
        "market": "CN",
        "intent": "reuse_only",
    }
    captured_stmt: dict[str, object] = {}

    def fake_bounded(cmd, *, timeout_seconds, stdout_cap_bytes, **kwargs):
        captured_stmt["timeout_seconds"] = timeout_seconds
        captured_stmt["stdout_cap_bytes"] = stdout_cap_bytes
        reply = json.dumps(
            {
                "schema_version": "financial-statements-response/1",
                "status": "complete",
                "statements": [],
            }
        ).encode("utf-8")
        return reply, b"", 0

    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", fake_bounded)
    response = ff_financial_statements.fetch_statements(
        config_path=config, request=stmt_request, settings=custom
    )
    assert response["status"] == "complete"
    assert captured_stmt == {"timeout_seconds": 77.0, "stdout_cap_bytes": 12345}


def test_env_overrides_company_wiki_root_and_transcript_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_wiki = tmp_path / "env-wiki"
    env_wiki.mkdir()
    cfg_wiki = tmp_path / "cfg-wiki"
    cfg_wiki.mkdir()
    config = tmp_path / "company_wiki.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "company_wiki_root": "${USER_PROFILE}/cfg-wiki",
                "earnings_transcripts_tool": "${USER_PROFILE}/cfg_et.py",
            }
        ),
        encoding="utf-8",
    )
    cfg_tool = tmp_path / "cfg_et.py"
    cfg_tool.write_text("# cfg\n", encoding="utf-8")
    env_tool = tmp_path / "env_et.py"
    env_tool.write_text("# env\n", encoding="utf-8")
    legacy_tool = tmp_path / "legacy_et.py"
    legacy_tool.write_text("# legacy\n", encoding="utf-8")

    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    # FF_COMPANY_WIKI_ROOT applies when config_path is None, and supports ${USER_PROFILE}.
    monkeypatch.setenv("FF_COMPANY_WIKI_ROOT", "${USER_PROFILE}/env-wiki")
    assert load_company_wiki_root() == env_wiki.resolve()

    # Explicit config_path keeps precedence and ${USER_PROFILE} expansion stays intact.
    assert load_company_wiki_root(config_path=config) == cfg_wiki.resolve()

    # Invalid FF_COMPANY_WIKI_ROOT raises named config_error.
    monkeypatch.setenv("FF_COMPANY_WIKI_ROOT", str(tmp_path / "does-not-exist"))
    with pytest.raises(FilingFetchError) as missing_err:
        load_company_wiki_root()
    assert missing_err.value.code == "config_error"
    monkeypatch.delenv("FF_COMPANY_WIKI_ROOT", raising=False)

    # FF_TRANSCRIPT_TOOL overrides EARNINGS_TRANSCRIPTS_TOOL and config file.
    monkeypatch.setenv("EARNINGS_TRANSCRIPTS_TOOL", str(legacy_tool))
    monkeypatch.setenv("FF_TRANSCRIPT_TOOL", "${USER_PROFILE}/env_et.py")
    settings_env = TranscriptToolSettings(tool=None, config_path=config, fmp_api_key_file=None)
    assert settings_env.location[0] == env_tool.resolve()

    # Explicit tool kwarg still beats FF_TRANSCRIPT_TOOL.
    settings_explicit = TranscriptToolSettings(
        tool=cfg_tool, config_path=config, fmp_api_key_file=None
    )
    assert settings_explicit.location[0] == cfg_tool.resolve()

    # Unsetting FF_TRANSCRIPT_TOOL falls back to EARNINGS_TRANSCRIPTS_TOOL, then config ${USER_PROFILE}.
    monkeypatch.delenv("FF_TRANSCRIPT_TOOL", raising=False)
    settings_legacy = TranscriptToolSettings(tool=None, config_path=config, fmp_api_key_file=None)
    assert settings_legacy.location[0] == legacy_tool.resolve()

    monkeypatch.delenv("EARNINGS_TRANSCRIPTS_TOOL", raising=False)
    settings_cfg = TranscriptToolSettings(tool=None, config_path=config, fmp_api_key_file=None)
    assert settings_cfg.location[0] == cfg_tool.resolve()
