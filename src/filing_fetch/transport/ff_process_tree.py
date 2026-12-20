"""OS ownership for exactly one subprocess tree; no external utilities/dependencies."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
import errno
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from ctypes import wintypes

# ``os.killpg`` and ``signal.SIGKILL`` exist only on POSIX. Both callers below
# are POSIX-only by construction: the Windows teardown path owns the tree through
# a Job object and never reaches them. Probing the capability once keeps the
# portable source surface honest on both hosts instead of carrying a
# platform-specific ``type: ignore`` that one of the two type-checking hosts
# cannot justify. The fallbacks are unreachable because ``_KILLPG`` is ``None``
# on every host that lacks them.
_KILLPG: Callable[[int, int], None] | None = getattr(os, "killpg", None)
_SIGKILL: int = int(getattr(signal, "SIGKILL", 0))
CREATE_SUSPENDED: int = 0x00000004


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t),
        ("active_processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
    ]


class _IOCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "read_ops",
            "write_ops",
            "other_ops",
            "read_bytes",
            "write_bytes",
            "other_bytes",
        )
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io", _IOCounters),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    declarations = {
        "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": (
            [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD],
            wintypes.BOOL,
        ),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "GetExitCodeProcess": ([wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
    }
    for name, (arguments, result) in declarations.items():
        function = getattr(kernel, name)
        function.argtypes, function.restype = arguments, result
    return kernel


def _win_error() -> OSError:
    # Typeshed exposes these only for Windows; this function is Windows-only at runtime.
    if sys.platform == "win32":
        return ctypes.WinError(ctypes.get_last_error())
    return OSError("Windows Job API unavailable on this platform")


class WindowsJob:
    """The waiting bootstrap is assigned before it can launch the user's command."""

    def __init__(self, process_handle: int) -> None:
        self.kernel = _kernel()
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise _win_error()
        try:
            info = _ExtendedLimits()
            info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.kernel.SetInformationJobObject(
                self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise _win_error()
            if not self.kernel.AssignProcessToJobObject(self.handle, process_handle):
                raise _win_error()
        except BaseException:
            self.close()
            raise

    def terminate(self) -> None:
        if self.handle and not self.kernel.TerminateJobObject(self.handle, 1):
            raise _win_error()

    def close(self) -> None:
        handle, self.handle = self.handle, None
        if handle and not self.kernel.CloseHandle(handle):
            raise _win_error()


def finish_owned_process(
    proc: subprocess.Popen,
    job: WindowsJob | None,
    *,
    deadline: float,
    stop: Callable[[], object] | None = None,
) -> list[tuple[str, Exception]]:
    """Try owned teardown in one grace window and retain each native failure."""
    failures: list[tuple[str, Exception]] = []

    def attempt(stage: str, action: Callable[[], object]) -> bool:
        try:
            action()
        except (OSError, subprocess.TimeoutExpired) as error:
            failures.append((stage, error))
            return False
        return True

    if stop is not None:
        if not attempt("process_terminate", stop):
            if job is not None:
                # The existing OS Job is kill-on-close. Use it before waiting
                # when explicit termination failed.
                attempt("job_close", job.close)
                job = None
            if proc.poll() is None:
                attempt("process_kill", proc.kill)
        attempt("process_reap", lambda: proc.wait(timeout=max(0.0, deadline - time.monotonic())))
    if job is not None:
        attempt("job_close", job.close)
    return failures


def kill_owned_group(group_id: int) -> None:
    # start_new_session makes proc.pid the PGID. Save it; the leader may be gone.
    if _KILLPG is None:  # pragma: no cover - Windows owns teardown via the Job object
        raise RuntimeError("process groups are POSIX-only")
    try:
        _KILLPG(group_id, _SIGKILL)
    except OSError as error:
        if error.errno != errno.ESRCH:
            raise


def _linux_group_has_live_members(group_id: int) -> bool:
    """A killed orphan may remain visible as a zombie until init reaps it."""
    expected = str(group_id).encode("ascii")
    try:
        processes = Path("/proc").iterdir()
        for process in processes:
            if not process.name.isdecimal():
                continue
            try:
                # comm can contain spaces and parentheses, and is not UTF-8.
                fields = (process / "stat").read_bytes().rsplit(b")", 1)[-1].split()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if len(fields) > 2 and fields[2] == expected and fields[0] not in {b"Z", b"X", b"x"}:
                return True
    except OSError:
        return True  # No procfs observation; the group probe remains authoritative.
    return False


def wait_owned_group_stopped(group_id: int, deadline: float) -> bool:
    """Wait within the existing cleanup grace; sending SIGKILL is asynchronous."""
    if _KILLPG is None:  # pragma: no cover - Windows owns teardown via the Job object
        raise RuntimeError("process groups are POSIX-only")
    while True:
        try:
            _KILLPG(group_id, 0)
        except ProcessLookupError:
            return True
        if sys.platform.startswith("linux") and not _linux_group_has_live_members(group_id):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))


def pid_is_alive(pid: int) -> bool:
    """Diagnostic only; a Windows handle can exist after the process has exited."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True
    kernel = _kernel()
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


def assign_windows_job(proc: subprocess.Popen) -> WindowsJob:
    # Popen already owns the process handle created with the required rights.
    # Do not reopen by PID or request extra PROCESS_ALL_ACCESS privileges.
    return WindowsJob(int(proc._handle))  # type: ignore[attr-defined] # Windows Popen handle


def resume_windows_process(proc: subprocess.Popen) -> None:
    """Resume a process spawned with CREATE_SUSPENDED after Job attachment."""
    if sys.platform != "win32":
        raise OSError("Windows process resume unavailable on this platform")
    try:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=False)
        resume = ntdll.NtResumeProcess
        resume.argtypes = [wintypes.HANDLE]
        resume.restype = ctypes.c_long
        handle = int(getattr(proc, "_handle"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise OSError("Windows process resume handle or API unavailable") from exc
    status = resume(handle)
    if status != 0:
        raise OSError(f"NtResumeProcess failed with status 0x{status & 0xFFFFFFFF:08x}")
