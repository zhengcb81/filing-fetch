"""Phase-4 hardening tests: FF-02 syncer upgrades and FF-03 settings/env/gate fixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat as stat_mod
import subprocess
import sys
from typing import Any, cast
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import filing_fetch.statements.fetch_statements as fetch_statements_cli  # noqa: E402
import filing_fetch.jobs.ff_direct_run as ff_direct_run  # noqa: E402
import filing_fetch.statements.ff_financial_statements as ff_financial_statements  # noqa: E402
import filing_fetch.jobs.ff_job as ff_job  # noqa: E402
import filing_fetch.jobs.ff_job_runner as ff_job_runner  # noqa: E402
import filing_fetch.transport.ff_process_transport as ff_process_transport  # noqa: E402
import pre_push_gate  # noqa: E402
import sync_installs_b3 as installer  # noqa: E402
from filing_fetch.transport.ff_errors import FilingFetchError  # noqa: E402
from filing_fetch.transcripts.ff_et_configuration import TranscriptToolSettings  # noqa: E402
from filing_fetch import clock, composition  # noqa: E402
from filing_fetch.adapters.catalog import load_company_wiki_root  # noqa: E402
from filing_fetch.cli import short_filing  # noqa: E402
from filing_fetch.domain.settings import (  # noqa: E402
    DEFAULT_SETTINGS,
    FFSettings,
    env_company_wiki_root,
    env_transcript_tool,
)
from filing_fetch.usecases import job_actions, job_execution  # noqa: E402
from filing_fetch.usecases.resolve import prepare_filing_execution  # noqa: E402


def _make_canonical(tmp_path: Path) -> Path:
    root = tmp_path / "canonical"
    files = {
        "SKILL.md": b"# filing-fetch\n",
        "CHANGELOG.md": b"# changes\n",
        "config/company_wiki.json": b'{"schema_version": "1.0", "company_wiki_root": "${USER_PROFILE}/wiki"}\n',
        "scripts/fetch_filing.py": b"print('fetch')\n",
        "src/filing_fetch/domain/settings.py": b"DEFAULT = 900.0\n",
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

    def broken_home(cls: type[Path]) -> Path:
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
        "src/filing_fetch/domain/obsolete_module.py",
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

    # Text output must NOT falsely print MATCH when orphans exist and exit code is 1.
    assert installer.main(["--check", "--check-orphans", "--dest", str(dest)]) == 1
    text_out = capsys.readouterr().out
    first_line = text_out.splitlines()[0]
    assert first_line.startswith("DIFF ")
    assert "3 orphan(s)" in first_line
    assert not first_line.startswith("MATCH ")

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


def test_orphan_scan_handles_lstat_links_oserrors_and_source_read_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _make_canonical(tmp_path)
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    dest = tmp_path / "skills"
    assert installer.sync(dest)["status"] == "completed"
    root = dest / installer.SKILL

    # 1. Link/reparse on owned subtree base is caught before exists() via single os.lstat.
    scripts_dir = root / "scripts"
    real_lstat = installer.os.lstat
    fake_link_stat = os.stat_result((stat_mod.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def link_on_scripts(path: Path) -> os.stat_result:
        if Path(path) == scripts_dir:
            return fake_link_stat
        return real_lstat(path)

    monkeypatch.setattr(installer.os, "lstat", link_on_scripts)
    orphans, errors = installer._scan_owned_subtree_orphans(root, set(installer.manifest(canonical)))
    assert orphans == []
    assert any(err["path"] == "scripts" and "linked owned subtree" in err["reason"] for err in errors)

    # 2. PermissionError from os.lstat on owned subtree is captured in orphan_check_errors, never crashing.
    def deny_references(path: Path) -> os.stat_result:
        if Path(path) == root / "references":
            raise PermissionError("access denied")
        return real_lstat(path)

    monkeypatch.setattr(installer.os, "lstat", deny_references)
    orphans2, errors2 = installer._scan_owned_subtree_orphans(root, set(installer.manifest(canonical)))
    assert orphans2 == []
    assert any(err["path"] == "references" and "access denied" in err["reason"] for err in errors2)
    monkeypatch.setattr(installer.os, "lstat", real_lstat)

    # 3. Canonical file failing source read during _runtime_snapshot must NOT be flagged as an orphan.
    unreadable_rel = "scripts/fetch_filing.py"
    unreadable_src = canonical / unreadable_rel
    real_sha = installer._sha

    def fail_canonical_sha(path: Path) -> str:
        if path.resolve() == unreadable_src.resolve():
            raise OSError("transient source read failure")
        return real_sha(path)

    monkeypatch.setattr(installer, "_sha", fail_canonical_sha)
    plan = installer.plan_installations((dest,), files=["SKILL.md"], check_orphans=True)
    row = plan["targets"][0]
    assert row["orphan_scan"] == "EVALUATED"
    assert unreadable_rel not in (row["orphan_files"] or [])


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_replace_retries_transient_winerrors_and_preserves_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    winerror: int,
) -> None:
    canonical = _make_canonical(tmp_path)
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    monkeypatch.setattr(installer, "_is_windows", lambda: True)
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


def test_replace_retry_exhaustion_bounds_directory_posix_and_staging_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _make_canonical(tmp_path)
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    monkeypatch.setattr(installer, "_is_windows", lambda: True)
    dest = tmp_path / "skills"

    # 1. Invalid max_attempts and base_delay_seconds rejected BEFORE any os.replace or sleep.
    src_probe = tmp_path / "probe.src"
    dst_probe = tmp_path / "probe.dst"
    src_probe.write_bytes(b"x")
    precheck_replaces = 0
    precheck_sleeps: list[float] = []

    def unexpected_replace(source: Path, target: Path) -> None:
        nonlocal precheck_replaces
        precheck_replaces += 1

    monkeypatch.setattr(installer.os, "replace", unexpected_replace)
    monkeypatch.setattr(installer.time, "sleep", lambda delay: precheck_sleeps.append(delay))
    for bad_attempts in (0, -1, True, False):
        with pytest.raises(ValueError, match="max_attempts"):
            installer._replace_with_retry(src_probe, dst_probe, max_attempts=bad_attempts)
    for bad_delay in (
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        -0.1,
        10**400,
        "0.1",
    ):
        with pytest.raises(ValueError, match="base_delay_seconds"):
            installer._replace_with_retry(
                src_probe, dst_probe, base_delay_seconds=cast(Any, bad_delay)
            )
    assert precheck_replaces == 0
    assert precheck_sleeps == []

    # Valid boundary delays: 0.0 sleeps 0.0; huge finite 1e308 caps cleanly at 0.25 without overflow.
    for valid_delay, expected_sleep in ((0.0, 0.0), (1e308, 0.25)):
        bound_attempts = 0
        bound_sleeps: list[float] = []

        def lock_once(source: Path, target: Path) -> None:
            nonlocal bound_attempts
            bound_attempts += 1
            if bound_attempts == 1:
                err = PermissionError(13, "transient winerror 32")
                setattr(err, "winerror", 32)
                raise err

        monkeypatch.setattr(installer.os, "replace", lock_once)
        monkeypatch.setattr(installer.time, "sleep", lambda d, _s=bound_sleeps: _s.append(d))
        installer._replace_with_retry(
            src_probe, dst_probe, max_attempts=2, base_delay_seconds=valid_delay
        )
        assert bound_attempts == 2
        assert bound_sleeps == [expected_sleep]

    # 2. Retry exhaustion on persistent WinError 32 cleans up staging file.
    attempts = 0
    sleeps: list[float] = []

    def always_locked(source: Path, target: Path) -> None:
        nonlocal attempts
        attempts += 1
        err = PermissionError(13, "persistent winerror 32")
        setattr(err, "winerror", 32)
        raise err

    monkeypatch.setattr(installer.os, "replace", always_locked)
    monkeypatch.setattr(installer.time, "sleep", lambda delay: sleeps.append(delay))

    failed = installer.sync(dest, files=["SKILL.md"])
    assert failed["status"] == "failed"
    assert attempts == installer._REPLACE_RETRY_ATTEMPTS
    assert len(sleeps) == installer._REPLACE_RETRY_ATTEMPTS - 1
    assert not (dest / installer.SKILL / "SKILL.md").exists()
    assert not list((dest / installer.SKILL).rglob(".ff-install-*"))

    # 3. WinError 5 targeting an existing real directory must re-raise immediately (attempts==1, sleeps==[]).
    dir_target = tmp_path / "existing-dir"
    dir_target.mkdir()
    dir_attempts = 0
    dir_sleeps: list[float] = []

    def winerror5_on_dir(source: Path, target: Path) -> None:
        nonlocal dir_attempts
        dir_attempts += 1
        err = PermissionError(13, "access denied on directory")
        setattr(err, "winerror", 5)
        raise err

    monkeypatch.setattr(installer.os, "replace", winerror5_on_dir)
    monkeypatch.setattr(installer.time, "sleep", lambda delay: dir_sleeps.append(delay))
    with pytest.raises(PermissionError):
        installer._replace_with_retry(src_probe, dir_target)
    assert dir_attempts == 1
    assert dir_sleeps == []

    # 4. POSIX mode (_is_windows -> False) must never retry PermissionError (winerror=None or 5).
    monkeypatch.setattr(installer, "_is_windows", lambda: False)
    for posix_winerror in (None, 5):
        posix_attempts = 0
        posix_sleeps: list[float] = []

        def posix_denied(source: Path, target: Path, *, _we: int | None = posix_winerror) -> None:
            nonlocal posix_attempts
            posix_attempts += 1
            err = PermissionError(13, "posix permission denied")
            if _we is not None:
                setattr(err, "winerror", _we)
            raise err

        monkeypatch.setattr(installer.os, "replace", posix_denied)
        monkeypatch.setattr(installer.time, "sleep", lambda delay: posix_sleeps.append(delay))
        with pytest.raises(PermissionError):
            installer._replace_with_retry(src_probe, dst_probe)
        assert posix_attempts == 1
        assert posix_sleeps == []

    # 5. Permanent non-WinError OSError must not retry even on Windows.
    monkeypatch.setattr(installer, "_is_windows", lambda: True)
    non_transient_attempts = 0

    def permanent_failure(source: Path, target: Path) -> None:
        nonlocal non_transient_attempts
        non_transient_attempts += 1
        raise OSError("permanent disk failure")

    monkeypatch.setattr(installer.os, "replace", permanent_failure)
    failed_once = installer.sync(dest, files=["SKILL.md"])
    assert failed_once["status"] == "failed"
    assert non_transient_attempts == 1

    # 6. Mid-write staging failure (os.fsync error) cleans up temp file and leaves target untouched.
    monkeypatch.undo()
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    target_skill = dest / installer.SKILL / "SKILL.md"
    target_skill.parent.mkdir(parents=True, exist_ok=True)
    target_skill.write_bytes(b"existing-untouched-content\n")

    def fail_fsync(fd: int) -> None:
        raise OSError("mid-write disk error")

    monkeypatch.setattr(installer.os, "fsync", fail_fsync)
    mid_write_fail = installer.sync(dest, files=["SKILL.md"])
    assert mid_write_fail["status"] == "failed"
    assert target_skill.read_bytes() == b"existing-untouched-content\n"
    assert not list((dest / installer.SKILL).rglob(".ff-install-*"))

    # 7. _stage_file uses .tmp suffix and fdopen failure closes raw fd + removes temp file.
    monkeypatch.undo()
    monkeypatch.setattr(installer, "CANONICAL", canonical)
    seen_staged: list[Path] = []
    closed_fds: list[int] = []
    real_stage = installer._stage_file
    real_close = installer.os.close

    def tracking_stage(parent: Path) -> tuple[int, Path]:
        fd, temp_path = real_stage(parent)
        seen_staged.append(temp_path)
        return fd, temp_path

    def tracking_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def fail_fdopen(fd: int, mode: str) -> Any:
        raise OSError("fdopen failed before taking ownership")

    monkeypatch.setattr(installer, "_stage_file", tracking_stage)
    monkeypatch.setattr(installer.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(installer.os, "close", tracking_close)
    fdopen_fail = installer.sync(dest, files=["SKILL.md"])
    assert fdopen_fail["status"] == "failed"
    assert len(seen_staged) == 1
    assert seen_staged[0].name.startswith(".ff-install-")
    assert seen_staged[0].name.endswith(".tmp")
    assert len(closed_fds) == 1
    assert not seen_staged[0].exists()
    assert target_skill.read_bytes() == b"existing-untouched-content\n"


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

    bad_cases: tuple[dict[str, Any], ...] = (
        {"filing_timeout_seconds": 0.0},
        {"filing_timeout_seconds": -1.0},
        {"filing_timeout_seconds": float("nan")},
        {"filing_timeout_seconds": float("inf")},
        {"filing_timeout_seconds": -float("inf")},
        {"filing_timeout_seconds": 10**400},
        {"filing_timeout_seconds": True},
        {"max_stdout_bytes": 0},
        {"max_stdout_bytes": True},
        {"job_action_lock_timeout_seconds": -5.0},
        {"job_run_lock_timeout_seconds": 0.0},
    )
    for bad_kwargs in bad_cases:
        with pytest.raises(ValueError):
            FFSettings(**bad_kwargs)

    with pytest.raises(TypeError):
        FFSettings(company_wiki_root=cast(Any, "not-a-path"))

    # Strict env parsing: non-str values, non-ASCII Unicode digits, underscores, whitespace/empty paths.
    for bad_env in (
        {"FF_FILING_TIMEOUT_SECONDS": 42},
        {"FF_FILING_TIMEOUT_SECONDS": True},
        {"FF_FILING_TIMEOUT_SECONDS": "١٢"},
        {"FF_FILING_TIMEOUT_SECONDS": "１２.5"},
        {"FF_FILING_TIMEOUT_SECONDS": "1_000"},
        {"FF_FILING_TIMEOUT_SECONDS": "1e400"},
        {"FF_FILING_TIMEOUT_SECONDS": "-inf"},
        {"FF_MAX_STDOUT_BYTES": 123},
        {"FF_MAX_STDOUT_BYTES": True},
        {"FF_MAX_STDOUT_BYTES": "٣"},
        {"FF_MAX_STDOUT_BYTES": "１２３"},
        {"FF_MAX_STDOUT_BYTES": "१२३"},
        {"FF_MAX_STDOUT_BYTES": "1_000"},
        {"FF_COMPANY_WIKI_ROOT": 123},
        {"FF_COMPANY_WIKI_ROOT": ""},
        {"FF_COMPANY_WIKI_ROOT": "   "},
        {"FF_TRANSCRIPT_TOOL": 123},
        {"FF_TRANSCRIPT_TOOL": ""},
        {"FF_TRANSCRIPT_TOOL": "   "},
        {"FF_TRANSCRIPT_TOOL": "", "EARNINGS_TRANSCRIPTS_TOOL": str(tmp_path / "et.py")},
        {"FF_TRANSCRIPT_TOOL": "   ", "EARNINGS_TRANSCRIPTS_TOOL": str(tmp_path / "et.py")},
    ):
        with pytest.raises(ValueError):
            FFSettings.from_env(bad_env)

    with pytest.raises(ValueError, match="FF_MAX_STDOUT_BYTES must be a positive integer"):
        FFSettings.from_env({"FF_MAX_STDOUT_BYTES": "9" * 5000})

    with pytest.raises(ValueError):
        env_company_wiki_root({"FF_COMPANY_WIKI_ROOT": 123})
    with pytest.raises(ValueError):
        env_transcript_tool({"FF_TRANSCRIPT_TOOL": 123})
    with pytest.raises(ValueError):
        env_transcript_tool({"EARNINGS_TRANSCRIPTS_TOOL": True})

    # Explicit empty FF_TRANSCRIPT_TOOL never falls through to EARNINGS_TRANSCRIPTS_TOOL.
    assert (
        env_transcript_tool(
            {"FF_TRANSCRIPT_TOOL": "", "EARNINGS_TRANSCRIPTS_TOOL": str(tmp_path / "et.py")}
        )
        == ""
    )

    wiki = tmp_path / "wiki"
    tool = tmp_path / "et.py"
    parsed = FFSettings.from_env(
        {
            "USERPROFILE": str(tmp_path),
            "FF_FILING_TIMEOUT_SECONDS": "450",
            "FF_STATEMENTS_TIMEOUT_SECONDS": "120",
            "FF_JOB_ACTION_TIMEOUT_SECONDS": "90",
            "FF_JOB_ACTION_LOCK_TIMEOUT_SECONDS": "3.5",
            "FF_JOB_RECONCILE_LOCK_TIMEOUT_SECONDS": "7.5",
            "FF_JOB_RUN_LOCK_TIMEOUT_SECONDS": "8.5",
            "FF_MAX_STDOUT_BYTES": "65536",
            "FF_MAX_STDERR_BYTES": "4096",
            "FF_CLEANUP_GRACE_SECONDS": "1.5",
            "FF_COMPANY_WIKI_ROOT": "${USER_PROFILE}/wiki",
            "FF_TRANSCRIPT_TOOL": "${USER_PROFILE}/et.py",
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
        def __init__(self, record: dict[str, Any]) -> None:
            self._record = record

        def acquire_lock(self, owner_job_id: str, *, timeout_seconds: float) -> DummyLock:
            lock_timeouts.append(timeout_seconds)
            return DummyLock()

        def load(self, owner_job_id: str) -> dict[str, Any]:
            return self._record

        def load_checked(self, owner_job_id: str, *, fix: bool = False) -> tuple[dict[str, Any], bool]:
            return self._record, False

    class DummyDiagnostics:
        def publish(self, record: dict[str, Any], *, started: bool) -> None:
            pass

    terminal_record: dict[str, Any] = {
        "owner_job_id": "ffjob-1234567890ab",
        "status": "succeeded",
        "actions": [{"action": "cancel", "idempotency_key": "k1"}],
    }
    job_actions.act(
        cast(Any, DummyStore(terminal_record)),
        "ffjob-1234567890ab",
        action="cancel",
        idempotency_key="k1",
        sources=cast(Any, None),
        diagnostics=cast(Any, DummyDiagnostics()),
        settings=custom,
    )
    assert lock_timeouts == [2.5]

    unknown_record: dict[str, Any] = {
        "owner_job_id": "ffjob-1234567890ab",
        "status": "unknown",
        "kind": "filing.acquire",
        "request": request,
        "actions": [],
    }
    reconcile_store = DummyStore(unknown_record)
    with patch("filing_fetch.jobs.ff_job_recovery.query_recovery", side_effect=RuntimeError("stop-after-lock")):
        with pytest.raises(RuntimeError, match="stop-after-lock"):
            job_actions.reconcile(
                cast(Any, reconcile_store),
                "ffjob-1234567890ab",
                idempotency_key="k2",
                sources=cast(Any, None),
                diagnostics=cast(Any, DummyDiagnostics()),
                settings=custom,
            )
    assert lock_timeouts == [2.5, 6.5]

    job_execution.run_job(
        cast(Any, DummyStore(terminal_record)),
        "ffjob-1234567890ab",
        coordinates=cast(Any, None),
        engine=cast(Any, None),
        diagnostics=cast(Any, DummyDiagnostics()),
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
            cast(Any, DummyStore(terminal_record)),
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

    def fake_bounded(
        cmd: list[str], *, timeout_seconds: float, stdout_cap_bytes: int, **kwargs: Any
    ) -> tuple[bytes, bytes, int]:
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


def test_ff_settings_env_vars_honored_dynamically_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Dynamic transport caps & cleanup grace from env (including legacy fallback).
    monkeypatch.delenv("FF_MAX_STDOUT_BYTES", raising=False)
    monkeypatch.setenv("FF_MAX_JSON_OUTPUT_BYTES", "8192")
    assert ff_process_transport._effective_stdout_cap() == 8192
    monkeypatch.setenv("FF_MAX_STDOUT_BYTES", "16384")
    assert ff_process_transport._effective_stdout_cap() == 16384
    monkeypatch.setenv("FF_MAX_STDERR_BYTES", "2048")
    assert ff_process_transport._effective_stderr_cap() == 2048
    monkeypatch.setenv("FF_CLEANUP_GRACE_SECONDS", "1.25")
    assert ff_process_transport._effective_cleanup_grace() == pytest.approx(1.25)

    # >4300-digit ASCII env cap falls back cleanly without crashing configured_cap or module import.
    monkeypatch.setenv("FF_MAX_STDOUT_BYTES", "9" * 5000)
    assert ff_process_transport.configured_cap("FF_MAX_STDOUT_BYTES", 4096) == 4096
    import_env = dict(os.environ)
    import_env["FF_MAX_STDOUT_BYTES"] = "9" * 5000
    import_env["PYTHONPATH"] = str(REPO / "src")
    import_env["PYTHONDONTWRITEBYTECODE"] = "1"
    probe_import = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import filing_fetch.transport.ff_process_transport as ff_process_transport; print(ff_process_transport.MAX_JSON_OUTPUT_BYTES)",
        ],
        env=import_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert probe_import.returncode == 0, probe_import.stderr
    assert int(probe_import.stdout.strip()) == 8192

    # Real run_bounded enforces dynamic FF_MAX_STDOUT_BYTES and FF_MAX_STDERR_BYTES.
    monkeypatch.setenv("FF_MAX_STDOUT_BYTES", "16")
    with pytest.raises(ff_process_transport.OutputLimitExceeded):
        ff_process_transport.run_bounded(
            [sys.executable, "-B", "-c", "import sys; sys.stdout.write('x' * 64)"],
            timeout_seconds=10.0,
        )
    monkeypatch.setenv("FF_MAX_STDOUT_BYTES", "4096")
    monkeypatch.setenv("FF_MAX_STDERR_BYTES", "8")
    bounded_res = ff_process_transport.run_bounded(
        [sys.executable, "-B", "-c", "import sys; sys.stderr.write('0123456789abcdef')"],
        timeout_seconds=10.0,
    )
    assert bounded_res["returncode"] == 0
    assert bounded_res["stdout"] == b""
    assert bounded_res["stderr"] == b"89abcdef"
    assert bounded_res["stderr_truncated"] is True

    # 2. FF_FILING_TIMEOUT_SECONDS dynamically applied by prepare_filing_execution, resolve_filing,
    #    short_filing.main, and ff_job.main(["run", ...]).
    monkeypatch.setattr(clock.time, "monotonic", lambda: 5000.0)
    monkeypatch.setenv("FF_FILING_TIMEOUT_SECONDS", "55.0")
    filing_req = {
        "schema_version": "2.0",
        "company_query": "AMD",
        "market": "US",
        "document_kind": "annual_report",
        "fiscal_year": 2025,
        "mode": "exact",
        "filing_intent": "reuse_only",
        "as_of_date": "2026-11-10",
    }
    assert prepare_filing_execution(filing_req, source_ref_v2=True).deadline == pytest.approx(5055.0)

    jobs_dir = tmp_path / "jobs"
    req_file = tmp_path / "req.json"
    req_file.write_text(json.dumps(filing_req), encoding="utf-8")
    seen_short_timeout: list[float] = []
    with (
        patch.object(
            short_filing,
            "resolve_prepared_filing",
            side_effect=lambda **kw: seen_short_timeout.append(kw["execution"].deadline)
            or {"status": "not_found"},
        ),
        patch.object(
            short_filing,
            "complete_filing_v2",
            side_effect=lambda **kw: {"schema_version": "2.0", "status": "not_found"},
        ),
    ):
        rc_short = short_filing.main(
            ["--request-file", str(req_file), "--jobs-dir", str(jobs_dir)]
        )
    assert rc_short == 0
    assert seen_short_timeout == [pytest.approx(5055.0)]

    seen_job_run_timeout: list[float] = []
    with patch.object(
        ff_job,
        "run_job",
        side_effect=lambda *a, **kw: seen_job_run_timeout.append(kw["timeout_seconds"])
        or (
            {
                "owner_job_id": "ffjob-1234567890ab",
                "status": "succeeded",
                "kind": "filing.acquire",
                "idempotency_key": "k-run",
                "request": filing_req,
                "actions": [],
                "events": [],
            },
            True,
        ),
    ):
        rc_job = ff_job.main(
            ["--jobs-dir", str(jobs_dir), "run", "--owner-job-id", "ffjob-1234567890ab"]
        )
    assert rc_job == 0
    assert seen_job_run_timeout == [55.0]

    # 3. FF_JOB_ACTION_TIMEOUT_SECONDS & FF_JOB_*_LOCK_TIMEOUT_SECONDS dynamically applied.
    monkeypatch.setenv("FF_JOB_ACTION_TIMEOUT_SECONDS", "61.0")
    monkeypatch.setenv("FF_JOB_ACTION_LOCK_TIMEOUT_SECONDS", "3.25")
    monkeypatch.setenv("FF_JOB_RECONCILE_LOCK_TIMEOUT_SECONDS", "6.25")
    monkeypatch.setenv("FF_JOB_RUN_LOCK_TIMEOUT_SECONDS", "7.25")

    dyn_locks: list[float] = []

    class EnvDummyLock:
        def release(self) -> None:
            pass

    class EnvDummyStore:
        def __init__(self, record: dict[str, Any]) -> None:
            self._record = record

        def acquire_lock(self, owner_job_id: str, *, timeout_seconds: float) -> EnvDummyLock:
            dyn_locks.append(timeout_seconds)
            return EnvDummyLock()

        def load(self, owner_job_id: str) -> dict[str, Any]:
            return self._record

        def load_checked(self, owner_job_id: str, *, fix: bool = False) -> tuple[dict[str, Any], bool]:
            return self._record, False

    class EnvDummyDiag:
        def publish(self, record: dict[str, Any], *, started: bool) -> None:
            pass

    term_rec: dict[str, Any] = {
        "owner_job_id": "ffjob-1234567890ab",
        "status": "succeeded",
        "actions": [{"action": "cancel", "idempotency_key": "k-dyn"}],
    }
    job_actions.act(
        cast(Any, EnvDummyStore(term_rec)),
        "ffjob-1234567890ab",
        action="cancel",
        idempotency_key="k-dyn",
        sources=cast(Any, None),
        diagnostics=cast(Any, EnvDummyDiag()),
    )
    unk_rec: dict[str, Any] = {
        "owner_job_id": "ffjob-1234567890ab",
        "status": "unknown",
        "kind": "filing.acquire",
        "request": filing_req,
        "actions": [],
    }
    with patch("filing_fetch.jobs.ff_job_recovery.query_recovery", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError, match="stop"):
            job_actions.reconcile(
                cast(Any, EnvDummyStore(unk_rec)),
                "ffjob-1234567890ab",
                idempotency_key="k-rec",
                sources=cast(Any, None),
                diagnostics=cast(Any, EnvDummyDiag()),
            )
    job_execution.run_job(
        cast(Any, EnvDummyStore(term_rec)),
        "ffjob-1234567890ab",
        coordinates=cast(Any, None),
        engine=cast(Any, None),
        diagnostics=cast(Any, EnvDummyDiag()),
        timeout_seconds=55.0,
    )
    assert dyn_locks == [3.25, 6.25, 7.25]

    dyn_action_timeouts: list[float] = []
    with patch.object(
        ff_job_runner.job_actions,
        "act",
        side_effect=lambda *a, **kw: dyn_action_timeouts.append(kw["sources"].timeout_seconds)
        or (term_rec, True),
    ):
        ff_job_runner.act(
            cast(Any, EnvDummyStore(term_rec)),
            "ffjob-1234567890ab",
            action="cancel",
            idempotency_key="k-dyn",
        )
    assert dyn_action_timeouts == [61.0]

    # 4. FF_STATEMENTS_TIMEOUT_SECONDS + FF_MAX_STDOUT_BYTES + ${USER_PROFILE} via FFSettings.from_env.
    env_wiki = tmp_path / "env-wiki"
    env_wiki.mkdir()
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("FF_STATEMENTS_TIMEOUT_SECONDS", "83.0")
    monkeypatch.setenv("FF_MAX_STDOUT_BYTES", "24576")
    stmt_req = {
        "schema_version": "financial-statements-request/1",
        "company_query": "600519",
        "market": "CN",
        "intent": "reuse_only",
    }
    stmt_file = tmp_path / "stmt_req.json"
    stmt_file.write_text(json.dumps(stmt_req), encoding="utf-8")

    captured_stmt_cli: dict[str, Any] = {}

    def fake_stmt_call(**kw: Any) -> dict[str, Any]:
        captured_stmt_cli.update(kw)
        return {
            "schema_version": "financial-statements-response/1",
            "status": "complete",
            "statements": [],
        }

    with patch.object(fetch_statements_cli, "fetch_statements", side_effect=fake_stmt_call):
        rc_stmt = fetch_statements_cli.main(
            ["--request-file", str(stmt_file), "--jobs-dir", str(jobs_dir)]
        )
    assert rc_stmt == 0
    assert captured_stmt_cli["timeout_seconds"] == 83.0

    # End-to-end FFSettings.from_env with ${USER_PROFILE} passed into resolve_filing & fetch_statements.
    env_settings = FFSettings.from_env(
        {
            "USERPROFILE": str(tmp_path),
            "FF_COMPANY_WIKI_ROOT": "${USER_PROFILE}/env-wiki",
            "FF_FILING_TIMEOUT_SECONDS": "66.0",
            "FF_STATEMENTS_TIMEOUT_SECONDS": "84.0",
            "FF_MAX_STDOUT_BYTES": "20000",
        }
    )
    resolved_roots: list[Path] = []
    with patch.object(
        composition,
        "resolve_filing_with_catalog",
        side_effect=lambda **kw: resolved_roots.append(kw["port"].root)
        or {"schema_version": "2.0", "status": "not_found"},
    ):
        composition.resolve_filing(request=filing_req, source_ref_v2=True, settings=env_settings)
    assert resolved_roots == [env_wiki.resolve()]

    # Manual FFSettings with unexpanded ${USER_PROFILE} also expands identically.
    raw_token_settings = FFSettings(company_wiki_root=Path("${USER_PROFILE}/env-wiki"))
    resolved_roots.clear()
    with patch.object(
        composition,
        "resolve_filing_with_catalog",
        side_effect=lambda **kw: resolved_roots.append(kw["port"].root)
        or {"schema_version": "2.0", "status": "not_found"},
    ):
        composition.resolve_filing(
            request=filing_req, source_ref_v2=True, settings=raw_token_settings
        )
    assert resolved_roots == [env_wiki.resolve()]

    stmt_roots: list[Path] = []
    with patch.object(
        ff_financial_statements,
        "_run_bounded_json",
        side_effect=lambda cmd, **kw: stmt_roots.append(Path(kw["cwd"]))
        or (
            json.dumps(
                {
                    "schema_version": "financial-statements-response/1",
                    "status": "complete",
                    "statements": [],
                }
            ).encode("utf-8"),
            b"",
            0,
        ),
    ):
        ff_financial_statements.fetch_statements(
            config_path=None, request=stmt_req, settings=env_settings
        )
    assert stmt_roots == [env_wiki.resolve()]

    # 5. complete_filing_v2 threads settings.transcript_tool to EarningsTranscriptsTransport.
    custom_tool = tmp_path / "custom_et.py"
    custom_tool.write_text("# tool\n", encoding="utf-8")
    captured_tool: list[Path | None] = []
    with (
        patch.object(
            composition,
            "EarningsTranscriptsTransport",
            side_effect=lambda **kw: captured_tool.append(kw["transcript_tool"]) or object(),
        ),
        patch.object(
            composition,
            "complete_with_transcript",
            side_effect=lambda **kw: kw["open_transcript"]() and {"status": "ok"},
        ),
    ):
        composition.complete_filing_v2(
            request=filing_req,
            handle={},
            config_path=None,
            deadline=9999.0,
            stats={"calls": 0, "downloads": 0},
            settings=FFSettings(company_wiki_root=env_wiki, transcript_tool=custom_tool),
        )
    assert captured_tool == [custom_tool]

    # 6. P2-03: ff_direct_run fingerprints include ff_configuration.py for both surfaces.
    cfg_src = (REPO / "src" / "filing_fetch" / "transport" / "ff_configuration.py").resolve()
    original_read = Path.read_bytes
    seen_fingerprinted: set[Path] = set()

    def tracking_read(self: Path) -> bytes:
        seen_fingerprinted.add(self.resolve())
        return original_read(self)

    monkeypatch.setattr(Path, "read_bytes", tracking_read)
    ff_direct_run.Surface.fingerprint.cache_clear()
    ff_direct_run.STATEMENTS.fingerprint()
    assert cfg_src in seen_fingerprinted
    seen_fingerprinted.clear()
    ff_direct_run.Surface.fingerprint.cache_clear()
    ff_direct_run.SHORT.fingerprint()
    assert cfg_src in seen_fingerprinted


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

    # Explicit empty or whitespace FF_TRANSCRIPT_TOOL is invalid and NEVER falls through to EARNINGS_TRANSCRIPTS_TOOL.
    for invalid_env_tool in ("", "   "):
        monkeypatch.setenv("FF_TRANSCRIPT_TOOL", invalid_env_tool)
        settings_bad = TranscriptToolSettings(tool=None, config_path=config, fmp_api_key_file=None)
        assert settings_bad.location == (None, "transcript_tool_config_invalid")

    # Explicit tool kwarg still beats FF_TRANSCRIPT_TOOL.
    monkeypatch.setenv("FF_TRANSCRIPT_TOOL", "${USER_PROFILE}/env_et.py")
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
