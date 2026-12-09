"""D3: forced termination, cold recovery, and idempotent reconcile.

The acquisition child tree is held inside a real loopback request, then the
owning CLI process is killed with ``TerminateProcess`` on Windows and
``SIGKILL`` on POSIX.  Recovery is then driven through the published ``ff-job``
surface only: the durable record keeps its original ``running`` bytes while the
projection reports ``unknown``, and reconcile is proven to be a read-only query
with a strictly zero provider-request increment.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from e2e_support.ff_e2e import (
    SCRIPTS,
    WINDOW_FLAGS,
    LoopbackAcquisition,
    candidate,
    cli_environment,
    run_ff_job,
    run_scheduled_refresh,
    v2_request,
    write_launcher_config,
)

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
SECURITY_ID = "300750"
PROC = Path(os.sep + "proc")


def _windows_snapshot() -> dict[int, int]:
    """Map every live PID to its parent PID via Toolhelp32."""
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID = ctypes.c_void_p(-1).value

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    handle = kernel.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    parents: dict[int, int] = {}
    if not handle or handle == INVALID:
        return parents
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while ok:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = kernel.Process32NextW(handle, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(handle)
    return parents


def _posix_snapshot() -> dict[int, int]:
    parents: dict[int, int] = {}
    try:
        entries = list(PROC.iterdir())
    except OSError:
        return parents
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[-1].split()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if len(fields) > 1:
            parents[int(entry.name)] = int(fields[1])
    return parents


def descendants(pid: int) -> set[int]:
    snapshot = _windows_snapshot() if os.name == "nt" else _posix_snapshot()
    children: dict[int, set[int]] = {}
    for child, parent in snapshot.items():
        children.setdefault(parent, set()).add(child)
    found: set[int] = set()
    frontier = [pid]
    while frontier:
        current = frontier.pop()
        for child in children.get(current, ()):  # pragma: no branch - simple walk
            if child not in found:
                found.add(child)
                frontier.append(child)
    return found


def alive(pid: int) -> bool:
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        fields = (PROC / str(pid) / "stat").read_bytes().rsplit(b")", 1)[-1].split()
    except OSError:
        return True
    return bool(fields) and fields[0] not in {b"Z", b"X", b"x"}


def survivors(pids: set[int]) -> set[int]:
    return {item for item in pids if alive(item)}


def wait_process_gone(pid: int, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"process {pid} survived forced termination")


def wait_descendants_gone(pids: set[int], timeout: float = 20.0) -> set[int]:
    deadline = time.monotonic() + timeout
    remaining = survivors(pids)
    while remaining and time.monotonic() < deadline:
        time.sleep(0.05)
        remaining = survivors(remaining)
    return remaining


def job_record_path(jobs_dir: Path, owner_job_id: str) -> Path:
    return jobs_dir / "jobs" / f"{owner_job_id}.json"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def submit_filing_job(wiki: Any, jobs_dir: Path, *, key: str = "d3-job-1") -> str:
    body = {
        "schema_version": "ff-job/1",
        "command_id": "d3-command",
        "kind": "filing.acquire",
        "idempotency_key": key,
        "request": v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
    }
    process = run_ff_job(wiki, ["submit"], jobs_dir=jobs_dir, stdin=json.dumps(body).encode())
    assert process.returncode == 0, process.stderr
    payload = json.loads(process.stdout)
    assert payload["status"] == "ok", payload
    owner_job_id = payload["owner_job_id"]
    assert isinstance(owner_job_id, str)
    return owner_job_id


def run_job_process(wiki: Any, jobs_dir: Path, owner_job_id: str, config: Path) -> subprocess.Popen[bytes]:
    argv = [
        sys.executable,
        "-B",
        str(SCRIPTS / "ff_job.py"),
        "--jobs-dir",
        str(jobs_dir),
        "run",
        "--owner-job-id",
        owner_job_id,
        "--config",
        str(config),
        "--timeout-seconds",
        "120",
    ]
    return subprocess.Popen(
        argv,
        cwd=wiki.root,
        env=cli_environment(wiki),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=WINDOW_FLAGS,
    )


def await_event(event: Any, process: subprocess.Popen[bytes], timeout: float = 180) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if event.wait(0.25):
            return
        if process.poll() is not None:
            stdout, stderr = process.communicate(timeout=10)
            raise AssertionError(
                "the owned process exited before reaching the held provider call: "
                f"rc={process.returncode} stdout={stdout[:800]!r} stderr={stderr[:800]!r}"
            )
    raise AssertionError("the owned process never reached the held provider call")


def test_d3_killed_job_tree_recovers_unknown_and_reconciles_without_redispatch(
    tmp_path: Path,
) -> None:
    jobs_dir = tmp_path / "jobs"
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
        provider.state.fetch_payload = b"%PDF-1.4 held download"
        provider.state.hold = True
        config = write_launcher_config(wiki)
        wiki.scan()
        owner_job_id = submit_filing_job(wiki, jobs_dir)

        process = run_job_process(wiki, jobs_dir, owner_job_id, config)
        try:
            await_event(provider.state.fetch_started, process)
            tree = descendants(process.pid)
            assert tree, "the job process launched no acquisition children"
            root_pid = process.pid
            process.kill()
            process.communicate(timeout=60)
            assert process.returncode != 0
            wait_process_gone(root_pid)
            if os.name == "nt":
                # The owned Job object is kill-on-close; nothing may survive it.
                assert wait_descendants_gone(tree) == set()
            else:
                # POSIX unwinds the interrupted read after the root is gone; the
                # bounded retry budget of the interrupted child is allowed to
                # drain here so a permanent orphan can never be mistaken for it.
                provider.state.release_fetch.set()
                assert wait_descendants_gone(tree, timeout=45.0) == set()
        finally:
            provider.state.release_fetch.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=30)

        # The durable record keeps the original run bytes; the projection is unknown.
        record_path = job_record_path(jobs_dir, owner_job_id)
        preserved_bytes = record_path.read_bytes()
        stored = json.loads(preserved_bytes.decode("utf-8"))
        assert stored["status"] == "running"
        assert stored["owner_pid"] == root_pid

        status_process = run_ff_job(
            wiki, ["get_status", "--owner-job-id", owner_job_id], jobs_dir=jobs_dir
        )
        improved = json.loads(status_process.stdout)
        assert status_process.returncode == 0, improved
        assert improved["status"] == "ok"
        assert improved["job"]["status"] == "unknown"
        assert improved["job"]["status_known"] is False
        assert improved["job"]["error"]["code"] == "run_lost"

        actions_process = run_ff_job(
            wiki, ["allowed_actions", "--owner-job-id", owner_job_id], jobs_dir=jobs_dir
        )
        actions = json.loads(actions_process.stdout)
        assert actions["actions"] == ["reconcile"], actions
        # Both projections are read-only: a late writer cannot have changed the
        # original attempt, and neither projection rewrote it.
        assert record_path.read_bytes() == preserved_bytes

        # Cross-platform late-writer & stale-attempt isolation: a late runner
        # against the interrupted attempt and a reconcile carrying a stale
        # expected-attempt must both be rejected with zero provider traffic.
        provider_before = provider.state.count()
        late_run = run_ff_job(
            wiki,
            ["run", "--owner-job-id", owner_job_id, "--config", str(config)],
            jobs_dir=jobs_dir,
        )
        late_run_view = json.loads(late_run.stdout)
        assert late_run.returncode == 2, late_run_view
        assert late_run_view["status"] == "request_error"
        assert record_path.read_bytes() == preserved_bytes
        assert provider.state.count() == provider_before

        stale_attempt = int(stored["attempts"]) - 1
        stale_reconcile = run_ff_job(
            wiki,
            [
                "act",
                "--owner-job-id",
                owner_job_id,
                "--action",
                "reconcile",
                "--idempotency-key",
                "d3-reconcile-stale",
                "--expected-attempt",
                str(stale_attempt),
                "--config",
                str(config),
            ],
            jobs_dir=jobs_dir,
        )
        stale_view = json.loads(stale_reconcile.stdout)
        assert stale_reconcile.returncode == 2, stale_view
        assert stale_view["status"] == "request_error"
        assert "attempt" in stale_view["error"]["message"].lower()
        assert provider.state.count() == provider_before

        # Reconcile is a read-only owner query: strictly zero provider requests.
        files_before = sorted(
            path.relative_to(wiki.root).as_posix()
            for path in (wiki.root / "companies").rglob("*")
            if path.is_file()
        )
        reconcile = run_ff_job(
            wiki,
            [
                "act",
                "--owner-job-id",
                owner_job_id,
                "--action",
                "reconcile",
                "--idempotency-key",
                "d3-reconcile-1",
                "--expected-attempt",
                str(stored["attempts"]),
                "--config",
                str(config),
            ],
            jobs_dir=jobs_dir,
        )
        landed = json.loads(reconcile.stdout)
        assert reconcile.returncode == 0, landed
        assert landed["status"] == "ok"
        assert landed["job"]["status"] in {"succeeded", "failed"}, landed["job"]
        assert landed["job"]["cost_state"] == "unknown"
        assert provider.state.count() == provider_before

        reconciled_bytes = sha256(job_record_path(jobs_dir, owner_job_id))
        replay = run_ff_job(
            wiki,
            [
                "act",
                "--owner-job-id",
                owner_job_id,
                "--action",
                "reconcile",
                "--idempotency-key",
                "d3-reconcile-1",
                "--config",
                str(config),
            ],
            jobs_dir=jobs_dir,
        )
        replayed = json.loads(replay.stdout)
        assert replay.returncode == 0, replayed
        assert replayed["idempotent_replay"] is True
        assert sha256(job_record_path(jobs_dir, owner_job_id)) == reconciled_bytes
        assert provider.state.count() == provider_before
        # The interrupted download never landed a partial original.
        assert sorted(
            path.relative_to(wiki.root).as_posix()
            for path in (wiki.root / "companies").rglob("*")
            if path.is_file()
        ) == files_before


def test_d3_killed_scheduled_tick_recovers_without_duplicate_dispatch(
    tmp_path: Path,
) -> None:
    jobs_dir = tmp_path / "jobs"
    with LoopbackAcquisition(tmp_path / "wiki") as provider:
        wiki = provider.wiki
        provider.state.hold_roster = True
        config = write_launcher_config(wiki)
        deployment = tmp_path / "scheduled_refresh.json"
        deployment.write_text(
            json.dumps(
                {
                    "schema_version": "ff-scheduled-refresh-deployment/1",
                    "universe_origin": f"http://127.0.0.1:{provider.port}",
                    "limits": {"tick_seconds": 30, "acquisitions": 1, "reading_documents": 1},
                }
            ),
            encoding="utf-8",
        )
        settings = {
            "schema_version": "ff-scheduled-refresh-config/1",
            "settings": {
                "enabled": True,
                "roster": {"mode": "universe", "universe_id": "d3-universe"},
                "transcripts_enabled": False,
                "reading_level": "off",
                "backlog_enabled": False,
            },
        }
        configured = run_scheduled_refresh(
            wiki,
            ["configure", "--request-stdin"],
            jobs_dir=jobs_dir,
            config=config,
            stdin=json.dumps(settings).encode(),
        )
        assert configured.returncode == 0, configured.stderr

        argv = [
            sys.executable,
            "-B",
            str(SCRIPTS / "ff_scheduled_refresh.py"),
            "--config",
            str(config),
            "--refresh-config",
            str(deployment),
            "--jobs-dir",
            str(jobs_dir),
            "tick",
        ]
        process = subprocess.Popen(
            argv,
            cwd=wiki.root,
            env=cli_environment(wiki),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=WINDOW_FLAGS,
        )
        try:
            await_event(provider.state.roster_started, process, timeout=120)
            tree = descendants(process.pid)
            root_pid = process.pid
            process.kill()
            process.communicate(timeout=60)
            wait_process_gone(root_pid)
            assert wait_descendants_gone(tree) == set()
        finally:
            provider.state.release_roster.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=30)

        status = run_scheduled_refresh(
            wiki, ["status"], jobs_dir=jobs_dir, config=config
        )
        view = json.loads(status.stdout)
        assert status.returncode == 0, view
        assert view["schema_version"] == "ff-scheduled-refresh-status/1"
        current = view["current_run"]
        assert current is not None, view
        assert current["state"] == "discovering"
        assert view["last_run"] is None

        second = run_scheduled_refresh(
            wiki,
            ["--refresh-config", str(deployment), "tick"],
            jobs_dir=jobs_dir,
            config=config,
        )
        after = json.loads(second.stdout)
        assert second.returncode == 0, after
        assert "schedule_deployment_missing" not in after.get("reason_codes", [])
        # Cold recovery resumes the interrupted run_id to completion without
        # minting a duplicate run.
        assert after["current_run"] is None, after
        assert after["last_run"] is not None, after
        assert after["last_run"]["run_id"] == current["run_id"]
        assert after["last_run"]["state"] == "completed"

        history = run_scheduled_refresh(
            wiki,
            ["--refresh-config", str(deployment), "runs"],
            jobs_dir=jobs_dir,
            config=config,
        )
        runs_view = json.loads(history.stdout)
        assert history.returncode == 0, runs_view
        assert [item["run_id"] for item in runs_view["items"]] == [current["run_id"]]

        # A subsequent tick in the same consumed slot adds zero provider requests
        # and does not mint a duplicate run.
        requests_after_recovery = provider.state.count()
        third = run_scheduled_refresh(
            wiki,
            ["--refresh-config", str(deployment), "tick"],
            jobs_dir=jobs_dir,
            config=config,
        )
        third_view = json.loads(third.stdout)
        assert third.returncode == 0, third_view
        assert "schedule_deployment_missing" not in third_view.get("reason_codes", [])
        assert provider.state.count() == requests_after_recovery
        assert third_view["current_run"] is None
        assert third_view["last_run"]["run_id"] == current["run_id"]
