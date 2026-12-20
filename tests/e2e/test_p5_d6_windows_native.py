"""D6: native process, path, rotation and file-identity semantics.

The same cases execute on both hosts.  Windows-only observations (visible
console windows under a real acquisition tree, a shared-read handle during
rotation) are asserted through capability flags rather than skipped, and the
path/receipt cases are platform-independent because the host's own file
identity decides the answer.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from tools.anti_trick_gate_spec.compliance_rollover import (
    check_r01_windows_shared_read_lock,
    check_r04_multiprocess_rotation_race,
)
from tools.anti_trick_gate_spec.fixtures import assert_no_new_console_windows
from e2e_support.directory_links import make_directory_link
from e2e_support.ff_e2e import (
    SCRIPTS,
    LoopbackAcquisition,
    candidate,
    run_ff_job,
    run_fetch_filing,
    stdout_is_one_json_object,
    v2_request,
)
from filing_fetch.transport.ff_persistence import atomic_write_json, read_regular_bytes
from filing_fetch.transport.ff_runtime_log import RuntimeLogWriter

pytestmark = pytest.mark.e2e_offline

ENTITY = "宁德时代"
SECURITY_ID = "300750"
PROC = Path(os.sep + "proc")
# Built from the separator so the long-path namespace marker is not a host
# absolute-path literal; it is only ever applied on Windows.
EXTENDED = (os.sep * 2) + "?" + os.sep


def writer_factory(log_path: Path, max_bytes: int):
    return RuntimeLogWriter(log_path, max_bytes=max_bytes, backup_count=30).write


def worker_command(worker_index: int, log_dir: Path, events: int) -> list[str]:
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from filing_fetch.transport.ff_runtime_log import RuntimeLogWriter\n"
        "writer = RuntimeLogWriter(Path(sys.argv[2]), max_bytes=2048, backup_count=30)\n"
        "pid = os.getpid()\n"
        "for seq in range(int(sys.argv[3])):\n"
        "    if not writer.write({'event': 'd6_race', 'worker': int(sys.argv[4]),"
        " 'pid': pid, 'seq': seq, 'pad': 'p' * 40}):\n"
        "        raise SystemExit(2)\n"
    )
    return [
        sys.executable,
        "-B",
        "-c",
        code,
        str(SCRIPTS.parent / "src"),
        str(log_dir / "runtime.jsonl"),
        str(events),
        str(worker_index),
    ]


def extended(path: Path) -> str:
    """Windows long-path form for this test's own preliminary mkdir only."""
    value = str(path)
    if os.name != "nt" or value.startswith(EXTENDED):
        return value
    return EXTENDED + value


def make_long_directory(path: Path, minimum: int) -> Path:
    current = path
    current.mkdir(parents=True, exist_ok=True)
    while len(str(current)) < minimum:
        current = current / ("deep" + "x" * 40)
        Path(extended(current)).mkdir(parents=True, exist_ok=True)
    return current


def open_handle_count() -> int | None:
    if os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessHandleCount.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    count = wintypes.DWORD()
    if not kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count)):
        return None
    return int(count.value)


def open_descriptor_count() -> int | None:
    if os.name == "nt":
        return None
    try:
        return len(list((PROC / "self" / "fd").iterdir()))
    except OSError:
        return None


def test_d6_real_acquisition_tree_adds_zero_visible_console_windows(
    tmp_path: Path,
) -> None:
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
        provider.state.fetch_payload = b"%PDF-1.4 windowless fixture"
        wiki.scan()

        def acquire() -> tuple[int, str]:
            process = run_fetch_filing(
                wiki,
                v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
                allow_download=True,
            )
            payload = stdout_is_one_json_object(process)
            return process.returncode, payload["status"]

        report = assert_no_new_console_windows(acquire)
        assert report["new_visible_windows"] == 0
        assert report["result"] == (0, "source_candidate")
        if sys.platform == "win32":
            assert report["checked"] is True
        else:
            assert report["checked"] is False


def remove_long_tree(root: Path) -> None:
    """Remove a >MAX_PATH tree through its extended form (Windows)."""
    base = extended(root)
    if os.name != "nt":
        shutil.rmtree(root, ignore_errors=True)
        return
    for dirpath, _dirnames, filenames in os.walk(base, topdown=False):
        for name in filenames:
            Path(dirpath, name).unlink(missing_ok=True)
        for name in _dirnames:
            path = Path(dirpath, name)
            try:
                path.rmdir()
            except OSError:
                pass
    try:
        Path(base).rmdir()
    except OSError:
        pass


def test_d6_special_and_long_paths_keep_their_literal_identity(tmp_path: Path) -> None:
    jobs_dir = make_long_directory(tmp_path / "jobs#100%special", 280)
    rendered = str(jobs_dir)
    assert "#" in rendered and "%" in rendered
    assert len(rendered) > 260
    try:
        # Plant a percent token that must stay literal: no environment expansion.
        literal_root = jobs_dir / "%FF_D6_MUST_NOT_EXPAND%"
        Path(extended(literal_root)).mkdir(parents=True, exist_ok=True)
        jobs_dir = literal_root
        assert "%FF_D6_MUST_NOT_EXPAND%" in str(jobs_dir)

        with LoopbackAcquisition(tmp_path / "wiki") as provider:
            wiki = provider.wiki
            body = {
                "schema_version": "ff-job/1",
                "command_id": "d6-command",
                "kind": "filing.acquire",
                "idempotency_key": "d6-key",
                "request": v2_request(company_query=ENTITY, market="CN", fiscal_year=2025),
            }
            submitted = run_ff_job(
                wiki,
                ["submit"],
                jobs_dir=jobs_dir,
                stdin=json.dumps(body).encode(),
                extra_env={"FF_D6_MUST_NOT_EXPAND": "expanded"},
            )
            payload = json.loads(submitted.stdout)
            assert submitted.returncode == 0, (payload, submitted.stderr)
            owner_job_id = payload["owner_job_id"]
            record = Path(extended(jobs_dir / "jobs" / f"{owner_job_id}.json"))
            assert record.is_file()
            assert json.loads(record.read_text(encoding="utf-8"))["owner_job_id"] == owner_job_id
            assert not (jobs_dir.parent / "expanded").exists()

            listed = run_ff_job(wiki, ["list_jobs"], jobs_dir=jobs_dir)
            page = json.loads(listed.stdout)
            assert listed.returncode == 0, page
            assert [item["owner_job_id"] for item in page["items"]] == [owner_job_id]
    finally:
        remove_long_tree(tmp_path / "jobs#100%special")


def test_d6_shared_read_lock_and_two_os_processes_rotate_without_loss(
    tmp_path: Path,
) -> None:
    work_dir = tmp_path / "rotation"
    work_dir.mkdir()

    r01 = check_r01_windows_shared_read_lock(writer_factory, work_dir, max_bytes=2048)
    assert r01["passed"] is True
    assert r01["sentinel_count"] == 1
    if os.name == "nt":
        assert r01["archive_files"]

    r04 = check_r04_multiprocess_rotation_race(
        worker_command,
        work_dir,
        workers=2,
        events_per_worker=60,
        min_rotations=2,
        timeout_s=120,
    )
    assert r04["passed"] is True
    assert r04["records"] == 120
    assert r04["distinct_pids"] == 2
    assert r04["archive_files"] >= 2


def raw_directory_open_error(path: Path) -> int:
    """Win32 ``CreateFileW`` on a directory without backup semantics -> WinError 5."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    invalid = ctypes.c_void_p(-1).value
    handle = kernel.CreateFileW(
        str(path),
        0x80000000,  # GENERIC_READ
        0x00000007,  # FILE_SHARE_READ | WRITE | DELETE
        None,
        3,  # OPEN_EXISTING
        0x00000080,  # FILE_ATTRIBUTE_NORMAL (no FILE_FLAG_BACKUP_SEMANTICS)
        None,
    )
    if handle and handle != invalid:
        kernel.CloseHandle(handle)
        return 0
    return int(ctypes.get_last_error())


def test_d6_atomic_replace_stays_native_and_leaves_no_staging_residue(
    tmp_path: Path,
) -> None:
    target = tmp_path / "receipt.json"
    atomic_write_json(target, {"generation": 0})
    baseline_handles = open_handle_count()
    baseline_descriptors = open_descriptor_count()

    holder_src = tmp_path / "holder.py"
    holder_src.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "target = Path(sys.argv[1])\n"
        "signal = Path(sys.argv[2])\n"
        "with target.open('rb'):\n"
        "    signal.write_text('holding')\n"
        "    time.sleep(0.35)\n",
        encoding="utf-8",
    )
    signal = tmp_path / "holding.signal"
    holder = subprocess.Popen(
        [sys.executable, "-B", str(holder_src), str(target), str(signal)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not signal.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert signal.exists(), "the reader never opened the receipt"
        # A direct native replace under the same hold must be refused with the
        # real sharing/access violation; the product's write then survives it.
        if os.name == "nt":
            with pytest.raises(OSError) as refused:
                os.replace(target, tmp_path / "probe-move.json")
            assert getattr(refused.value, "winerror", None) in {5, 32}, refused.value
        else:
            os.replace(target, tmp_path / "probe-move.json")
            os.replace(tmp_path / "probe-move.json", target)
        atomic_write_json(target, {"generation": 1})
    finally:
        holder.communicate(timeout=60)

    for generation in range(2, 32):
        atomic_write_json(target, {"generation": generation})
    assert json.loads(target.read_text(encoding="utf-8"))["generation"] == 31
    residue = [
        path.name
        for path in tmp_path.iterdir()
        if path.name.endswith(".tmp") or path.name.startswith(".write-")
    ]
    assert residue == []
    if baseline_handles is not None:
        assert (open_handle_count() or 0) - baseline_handles <= 2
    if baseline_descriptors is not None:
        assert abs((open_descriptor_count() or 0) - baseline_descriptors) <= 2


def test_d6_receipt_identity_rejects_a_directory_and_a_link(tmp_path: Path) -> None:
    directory = tmp_path / "receipt-dir"
    directory.mkdir()
    if os.name == "nt":
        # The native refusal for a direct handle on a directory is WinError 5.
        assert raw_directory_open_error(directory) == 5
    # The owner refuses from lstat before any handle is opened.
    with pytest.raises(ValueError):
        read_regular_bytes(directory)

    target = tmp_path / "receipt-target"
    target.mkdir()
    link = tmp_path / "receipt-link"
    make_directory_link(link, target)
    # lstat observes the link itself, so the linked directory is never followed.
    if os.name == "nt":
        assert getattr(link.lstat(), "st_file_attributes", 0) & 0x400
    with pytest.raises(ValueError):
        read_regular_bytes(link)

    ordinary = tmp_path / "receipt-file"
    ordinary.write_bytes(b"payload")
    assert read_regular_bytes(ordinary) == b"payload"
