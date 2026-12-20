"""D7: clean installation state and the four skill destinations.

One offline wheel is built from a staged ``pyproject.toml`` + ``scripts`` tree,
installed into a brand-new venv, and every published console script is executed
from an empty working directory with ``PYTHONPATH=""``.  The isolated main chain
then runs from the installed artifact, and the skill syncer is driven against an
isolated home so all four deployment destinations are covered.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest

from e2e_support.cwp_runtime import cwp_checkout
from e2e_support.ff_e2e import (
    FF_ROOT,
    WINDOW_FLAGS,
    LoopbackAcquisition,
    candidate,
    cli_environment,
    original_files,
    stdout_is_one_json_object,
    v2_request,
)

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
SECURITY_ID = "300750"
SYNCER = FF_ROOT / "tools" / "sync_installs_b3.py"
SKILL_NAME = "filing-fetch"
DESTINATIONS = (".agents/skills", ".claude/skills", ".codex/skills", ".gemini/config/skills")


def build_environment() -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("PYTHON", "RESEARCH_FEEDBACK_"))
        and key != "FILING_FETCH_OWNER_ROOT"
    }
    environment.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    return environment


def run_checked(
    argv: list[str], *, cwd: Path, env: dict[str, str], stdin: bytes | None = None, timeout: float = 300
) -> subprocess.CompletedProcess[bytes]:
    process = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True,
        creationflags=WINDOW_FLAGS,
        timeout=timeout,
    )
    assert process.returncode == 0, (argv, process.stdout[-800:], process.stderr[-2000:])
    return process


def bin_dir(installed: Path) -> Path:
    return installed / ("Scripts" if os.name == "nt" else "bin")


def venv_python(installed: Path) -> Path:
    return bin_dir(installed) / ("python.exe" if os.name == "nt" else "python")


def site_packages(installed: Path) -> Path:
    windows = installed / "Lib" / "site-packages"
    if windows.is_dir():
        return windows
    for found in (installed / "lib").glob("python*/site-packages"):
        return found
    raise AssertionError(f"no site-packages directory in {installed}")


def ensure_timezone_data(installed: Path) -> None:
    python = venv_python(installed)
    probe = subprocess.run(
        [str(python), "-c", "import zoneinfo;zoneinfo.ZoneInfo('Europe/London')"],
        capture_output=True,
        creationflags=WINDOW_FLAGS,
    )
    if probe.returncode == 0:
        return
    import tzdata

    target = site_packages(installed) / "tzdata"
    if not target.exists():
        shutil.copytree(Path(tzdata.__file__).parent, target)


@pytest.fixture(scope="module")
def installed_venv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("wheel")
    source = root / "source"
    source.mkdir()
    shutil.copy2(FF_ROOT / "pyproject.toml", source / "pyproject.toml")
    shutil.copytree(
        FF_ROOT / "scripts",
        source / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "*.pyc"),
    )
    shutil.copytree(
        FF_ROOT / "src",
        source / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    dist = root / "dist"
    dist.mkdir()
    environment = build_environment()
    run_checked(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-index",
            "--no-build-isolation",
            "--wheel-dir",
            str(dist),
            ".",
        ],
        cwd=source,
        env=environment,
        timeout=600,
    )
    wheels = list(dist.glob("filing_fetch-*.whl"))
    assert len(wheels) == 1, wheels
    installed = root / "installed"
    venv.EnvBuilder(with_pip=True).create(installed)
    run_checked(
        [str(venv_python(installed)), "-m", "pip", "install", "--no-deps", "--no-index", str(wheels[0])],
        cwd=root,
        env=environment,
        timeout=600,
    )
    ensure_timezone_data(installed)
    assert not list(installed.rglob(".ff_jobs"))
    # Remove the staged source so nothing can be imported from the checkout.
    shutil.rmtree(source)
    return installed


def test_d7_all_seven_console_scripts_run_from_the_installed_wheel(
    installed_venv: Path, tmp_path: Path
) -> None:
    jobs = tmp_path / "jobs"
    receipts = tmp_path / "receipts"
    empty = tmp_path / "empty"
    empty.mkdir()
    environment = build_environment()
    environment["PYTHONPATH"] = ""
    scripts = bin_dir(installed_venv)

    def call(name: str, argv: list[str], *, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [str(scripts / name), *argv],
            cwd=empty,
            env=environment,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            creationflags=WINDOW_FLAGS,
            timeout=120,
        )

    filing = call("filing-fetch", ["--jobs-dir", str(jobs)], stdin=b"{")
    assert filing.returncode == 2, filing.stderr
    assert json.loads(filing.stdout)["status"] == "request_error"

    statements = call("ff-statements", [], stdin=b"{")
    assert statements.returncode == 2, statements.stderr
    assert json.loads(statements.stdout)["status"] == "request_error"

    listing = call("ff-job", ["--jobs-dir", str(jobs), "list_jobs"])
    assert listing.returncode == 0, listing.stderr
    page = json.loads(listing.stdout)
    assert page["items"] == [] and page["page"]["total"] == 0

    feedback = call(
        "ff-job-feedback",
        ["get-direct-run", "--jobs-dir", str(jobs), "--run-id", "r1", "--attempt-id", "a1"],
    )
    assert feedback.returncode == 0, feedback.stderr
    assert json.loads(feedback.stdout)["state"] == "unknown"

    status = call("ff-scheduled-refresh", ["--jobs-dir", str(jobs), "status"])
    assert status.returncode == 0, status.stderr
    view = json.loads(status.stdout)
    assert view["schema_version"] == "ff-scheduled-refresh-status/1"

    scheduled_windows = call(
        "ff-scheduled-windows",
        [
            "run",
            "--python",
            str(venv_python(installed_venv)),
            "--config",
            str(tmp_path / "missing.json"),
            "--jobs-dir",
            str(jobs),
            "--tick-timeout-seconds",
            "20",
        ],
    )
    if os.name == "nt":
        assert scheduled_windows.returncode == 0, scheduled_windows.stderr
    else:
        assert scheduled_windows.returncode == 2, scheduled_windows.stderr

    receipt = call("ff-t3-receipt", ["--receipts-dir", str(receipts), "get", "--run-id", "missing"])
    assert receipt.returncode == 2, receipt.stderr
    assert json.loads(receipt.stdout)["state"] == "missing"
    assert not receipts.exists()
    assert not (installed_venv / ".ff_jobs").exists()


def test_d7_installed_wheel_walks_the_isolated_main_chain(
    installed_venv: Path, tmp_path: Path
) -> None:
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        content = b"%PDF-1.4 installed wheel fixture"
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

        # The company-wiki deployment is named by the product's own connection
        # command seam, so the installed wheel runs with an empty PYTHONPATH and
        # from an empty working directory: nothing from this repository is on
        # the import path of the installed entry point.
        empty = tmp_path / "empty"
        empty.mkdir()
        environment = cli_environment(wiki)
        environment["PYTHONPATH"] = ""
        cwp_src = cwp_checkout() / "src"
        catalog = wiki.config_path
        module = ["-B", "-X", "utf8", "-m"]

        def command(entry: str) -> list[str]:
            return [
                sys.executable,
                *module,
                "company_wiki.source_catalog." + entry,
                "--config",
                str(catalog),
            ]

        config = tmp_path / "installed_connection.json"
        config.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "connection": {
                        "cwd": str(cwp_src),
                        "commands": {
                            "catalog": command("cli"),
                            "query": command("source_query_cli"),
                            "open": command("source_reader_cli"),
                            "local_prepare": command("local_prepare_cli"),
                        },
                        "acquisition_config": str(
                            wiki.root / "config" / "source_acquisition.yaml"
                        ),
                    },
                }
            ),
            encoding="utf-8",
        )
        jobs = tmp_path / "jobs"
        executable = str(bin_dir(installed_venv) / "filing-fetch")
        request = json.dumps(
            v2_request(company_query=ENTITY, market="CN", fiscal_year=2025)
        ).encode()

        def acquire(*, allow: bool) -> subprocess.CompletedProcess[bytes]:
            argv = [
                executable,
                "--config",
                str(config),
                "--jobs-dir",
                str(jobs),
                "--timeout-seconds",
                "120",
            ]
            if allow:
                argv.append("--allow-download")
            return subprocess.run(
                argv,
                cwd=empty,
                env=environment,
                input=request,
                capture_output=True,
                creationflags=WINDOW_FLAGS,
                timeout=180,
            )

        first = acquire(allow=True)
        payload = stdout_is_one_json_object(first)
        assert first.returncode == 0, (payload, first.stderr)
        assert payload["status"] == "source_candidate"
        assert payload["downloads"] == 1
        stored = original_files(wiki)
        assert len(stored) == 1

        second = acquire(allow=False)
        replay = stdout_is_one_json_object(second)
        assert second.returncode == 0, (replay, second.stderr)
        assert replay["downloads"] == 0
        assert replay["filing"]["source_ref"] == payload["filing"]["source_ref"]
        assert original_files(wiki) == stored


def test_d7_skill_sync_covers_four_destinations_and_detects_orphans(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    environment = build_environment()
    environment.update(HOME=str(home), USERPROFILE=str(home))

    def sync(*arguments: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-B", str(SYNCER), *arguments],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            creationflags=WINDOW_FLAGS,
            timeout=240,
        )

    first = sync("--install", "--json")
    assert first.returncode == 0, first.stderr
    installed = json.loads(first.stdout)
    assert installed["schema_version"] == "ff-install-result/1"
    assert installed["status"] == "completed"
    assert len(installed["targets"]) == 4
    destinations = sorted(row["physical_target"] for row in installed["targets"])
    expected = sorted(str(home / part / SKILL_NAME) for part in DESTINATIONS)
    assert [str(Path(item)) for item in destinations] == expected
    for row in installed["targets"]:
        assert row["written"], row
        assert row["conflicts"] == []
        assert row["orphan_scan"] == "NOT_EVALUATED"

    second = sync("--install", "--json")
    assert second.returncode == 0, second.stderr
    repeat = json.loads(second.stdout)
    assert repeat["status"] == "completed"
    for row in repeat["targets"]:
        assert row["written"] == [], row
        assert row["not_written"] == [], row
        assert row["runtime_byte_complete"] is True, row

    orphan = home / ".claude" / "skills" / SKILL_NAME / "scripts" / "retired_old_script.py"
    orphan.write_text("retired\n", encoding="utf-8")
    checked = sync("--check", "--check-orphans", "--json")
    assert checked.returncode == 1, checked.stderr
    report = json.loads(checked.stdout)
    flagged = [
        row
        for row in report["targets"]
        if row["orphan_files"] == ["scripts/retired_old_script.py"]
    ]
    assert flagged, report["targets"]
    assert all(row["orphan_check_errors"] == [] for row in report["targets"])
    assert orphan.is_file()
