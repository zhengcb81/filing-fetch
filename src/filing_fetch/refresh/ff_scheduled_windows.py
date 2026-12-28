"""Install, remove or preview the current user's filing-fetch Windows task."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as xml
from xml.parsers.expat import errors as xml_errors

from filing_fetch.transport.ff_owner_paths import DEFAULT_CONFIG, DEFAULT_JOBS_DIR, OWNER_ENV, OWNER_ROOT, require_owner_path
from filing_fetch.transport.ff_process_transport import ChildFailed, ChildTimeout, run_bounded
from filing_fetch.refresh.ff_refresh_policy import utc_text
from filing_fetch.refresh.ff_refresh_store import RefreshStore
from filing_fetch.transport.ff_runtime_feedback import OwnerArgumentParser, cli_exit, cli_failure, observed_cli
from filing_fetch.transport.ff_runtime_log import redact_text

_LOGGER = logging.getLogger("filing_fetch.scheduled_windows")


_HERE = Path(__file__).resolve()
_SOURCE_SCRIPTS = _HERE.parents[3] / "scripts"
_SELF_SCRIPT = _SOURCE_SCRIPTS / "ff_scheduled_windows.py"
if not _SELF_SCRIPT.is_file():
    _SELF_SCRIPT = _HERE
ENTRY = _SOURCE_SCRIPTS / "ff_scheduled_refresh.py"
if not ENTRY.is_file():
    ENTRY = _HERE.with_name("ff_scheduled_refresh.py")
NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
DESCRIPTION = "Filing-fetch scheduled document refresh"
DEFAULT_TICK_TIMEOUT_SECONDS = 1800
_WATCHDOG_GRACE_SECONDS = 180
TICK_TIMEOUT_EXIT = 124
_NS = {"t": NAMESPACE}
xml.register_namespace("", NAMESPACE)

# subprocess.CREATE_NO_WINDOW only exists on Windows; this module is the Windows
# scheduler owner, but the portable source surface is type-checked on both hosts,
# so the flag is resolved once instead of repeated inline.
_CREATE_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _node(parent, name, text=None, **attributes):
    element = xml.SubElement(parent, f"{{{NAMESPACE}}}{name}", attributes)
    element.text = text
    return element


def _identity() -> tuple[str, str]:
    result = subprocess.run(
        ["whoami.exe", "/user", "/fo", "csv", "/nh"], capture_output=True, check=False,
        encoding="mbcs", timeout=8, creationflags=_CREATE_NO_WINDOW,
    )
    if result.returncode != 0:
        if result.stderr:
            _LOGGER.debug(
                "whoami failed (%s): %s",
                result.returncode,
                redact_text(result.stderr.strip()),
            )
        raise subprocess.CalledProcessError(
            result.returncode, result.args, output=result.stdout, stderr=result.stderr,
        )
    name, sid = next(csv.reader(result.stdout.splitlines()))
    if not sid.startswith("S-"):
        raise ValueError("Windows user SID is unavailable")
    return name, sid


def task_definition(*, sid: str, task_name: str, launcher: Path, arguments: list[str], work_dir: Path | None = OWNER_ROOT) -> str:
    task = xml.Element(f"{{{NAMESPACE}}}Task", {"version": "1.3"})
    registration = _node(task, "RegistrationInfo")
    _node(registration, "Description", DESCRIPTION)
    _node(registration, "URI", "\\" + task_name)
    triggers = _node(task, "Triggers")
    periodic = _node(triggers, "TimeTrigger")
    _node(_node(periodic, "Repetition"), "Interval", "PT30M")
    _node(periodic, "StartBoundary", (datetime.now() + timedelta(minutes=1)).isoformat(timespec="seconds"))
    logon = _node(triggers, "LogonTrigger")
    _node(logon, "UserId", sid)
    _node(logon, "Delay", "PT1M")
    principal = _node(_node(task, "Principals"), "Principal", id="Author")
    for name, value in (("UserId", sid), ("LogonType", "InteractiveToken"), ("RunLevel", "LeastPrivilege")):
        _node(principal, name, value)
    settings = _node(task, "Settings")
    for name, value in (
        ("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
        ("ExecutionTimeLimit", "PT0S"), ("Enabled", "true"),
    ):
        _node(settings, name, value)
    execution = _node(_node(task, "Actions", Context="Author"), "Exec")
    _node(execution, "Command", str(launcher))
    _node(execution, "Arguments", subprocess.list2cmdline(arguments))
    if work_dir is not None:
        _node(execution, "WorkingDirectory", str(work_dir))
    return xml.tostring(task, encoding="unicode")


_EXPLICIT_TASK_TIME_FORMATS = (
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
)


def _valid_task_name(task_name: object) -> bool:
    return (
        isinstance(task_name, str)
        and bool(task_name.strip())
        and not any(char in "\\/" or ord(char) < 32 for char in task_name)
    )


def _parse_windows_local_datetime(text: str) -> datetime | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    for fmt in _EXPLICIT_TASK_TIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    if os.name != "nt" or ":" not in cleaned:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _SystemTime(ctypes.Structure):
            _fields_ = [
                ("wYear", wintypes.WORD), ("wMonth", wintypes.WORD), ("wDayOfWeek", wintypes.WORD),
                ("wDay", wintypes.WORD), ("wHour", wintypes.WORD), ("wMinute", wintypes.WORD),
                ("wSecond", wintypes.WORD), ("wMilliseconds", wintypes.WORD),
            ]

        oleaut32 = getattr(ctypes, "WinDLL")("oleaut32")
        oleaut32.VarDateFromStr.argtypes = [
            wintypes.LPCWSTR, wintypes.LCID, wintypes.DWORD, ctypes.POINTER(ctypes.c_double),
        ]
        oleaut32.VarDateFromStr.restype = ctypes.c_long
        oleaut32.VariantTimeToSystemTime.argtypes = [ctypes.c_double, ctypes.POINTER(_SystemTime)]
        oleaut32.VariantTimeToSystemTime.restype = wintypes.INT

        variant = ctypes.c_double()
        # 0x0400 = LOCALE_USER_DEFAULT (matches schtasks.exe local formatting).
        if oleaut32.VarDateFromStr(cleaned, 0x0400, 0, ctypes.byref(variant)) != 0:
            return None
        st = _SystemTime()
        if not oleaut32.VariantTimeToSystemTime(variant.value, ctypes.byref(st)):
            return None
        return datetime(st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond)
    except (OSError, ValueError, AttributeError):
        return None


_CONSOLE_ENCODING = "oem" if os.name == "nt" else "utf-8"


def _parse_next_run_csv(stdout: bytes, task_name: str) -> str | None:
    text = stdout.decode(_CONSOLE_ENCODING, errors="replace")
    target = task_name.casefold()
    candidates: list[datetime] = []
    for row in csv.reader(text.splitlines()):
        if len(row) < 2:
            continue
        if row[0].strip().lstrip("\\").casefold() != target:
            continue
        parsed = _parse_windows_local_datetime(row[1])
        if parsed is not None:
            candidates.append(parsed.astimezone().astimezone(timezone.utc))
    if not candidates:
        return None
    return utc_text(min(candidates))


def _is_windows() -> bool:
    return os.name == "nt"


def query_next_check_at(task_name: object, *, timeout: float = 3.0) -> str | None:
    """Read the Windows Task Scheduler's next check time as UTC ISO-8601, or None."""
    if not _is_windows() or not _valid_task_name(task_name):
        return None
    assert isinstance(task_name, str)
    try:
        result = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", task_name, "/FO", "CSV", "/NH"],
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
            timeout=timeout, creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _LOGGER.debug("schtasks next-run query failed: %s", redact_text(type(exc).__name__))
        return None
    if result.returncode != 0:
        _LOGGER.debug(
            "schtasks next-run query failed: %s",
            redact_text(result.stderr.decode(_CONSOLE_ENCODING, errors="replace").strip()),
        )
        return None
    return _parse_next_run_csv(result.stdout, task_name)


def _query_task(task_name: str) -> xml.Element | None:
    result = subprocess.run(
        ["schtasks.exe", "/Query", "/TN", task_name, "/XML"],
        capture_output=True, timeout=10, creationflags=_CREATE_NO_WINDOW,
    )
    if result.returncode != 0:
        if result.stderr:
            _LOGGER.debug(
                "schtasks query failed (%s): %s",
                result.returncode,
                redact_text(result.stderr.decode(_CONSOLE_ENCODING, errors="replace").strip()),
            )
        return None
    try:
        return xml.fromstring(result.stdout)
    except xml.ParseError as exc:
        if exc.code != xml_errors.codes[xml_errors.XML_ERROR_INCORRECT_ENCODING]:
            raise
    # Redirected schtasks may write OEM console bytes while leaving the
    # task definition's UTF-16 declaration intact.
    return xml.fromstring(result.stdout.decode(_CONSOLE_ENCODING))


def _change_task(parser: argparse.ArgumentParser, arguments: list[str], *, timeout: float) -> None:
    result = subprocess.run(
        ["schtasks.exe", *arguments], stdin=subprocess.DEVNULL, capture_output=True,
        timeout=timeout, creationflags=_CREATE_NO_WINDOW,
    )
    if result.returncode:
        message = (result.stderr or result.stdout).decode(_CONSOLE_ENCODING, errors="replace").strip()
        parser.error(f"schtasks {arguments[0]} failed (exit {result.returncode}) {message}".rstrip())


def _find(task: xml.Element, field: str) -> str | None:
    return task.findtext(field, namespaces=_NS)


def _registered_task(task: xml.Element, task_name: str, name: str, sid: str) -> bool:
    return (_find(task, "t:RegistrationInfo/t:Description") == DESCRIPTION
            and _find(task, "t:RegistrationInfo/t:URI") == "\\" + task_name
            and _find(task, "t:Principals/t:Principal/t:UserId") in (name, sid))


def _action_args(args: argparse.Namespace) -> list[str]:
    return ["--config", str(args.config), "--refresh-config", str(args.refresh_config),
            "--jobs-dir", str(args.jobs_dir)]


def _configured_tick_seconds(refresh_config: Path | None) -> float | None:
    if refresh_config is None:
        return None
    try:
        if not refresh_config.is_file():
            return None
        payload = json.loads(refresh_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        _LOGGER.debug(
            "could not read refresh config for watchdog timeout: %s",
            redact_text(type(exc).__name__),
        )
        return None
    if not isinstance(payload, dict):
        return None
    limits = payload.get("limits")
    raw = limits.get("tick_seconds") if isinstance(limits, dict) else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw > 0:
        return float(raw)
    return None


def _resolve_tick_timeout_seconds(refresh_config: Path | None, explicit: float | None) -> int | float:
    if explicit is not None:
        return explicit
    tick_seconds = _configured_tick_seconds(refresh_config)
    if tick_seconds is not None:
        return max(DEFAULT_TICK_TIMEOUT_SECONDS, int(tick_seconds) + _WATCHDOG_GRACE_SECONDS)
    return DEFAULT_TICK_TIMEOUT_SECONDS


def _normalized(args: argparse.Namespace) -> argparse.Namespace:
    args.owner_root = args.owner_root or OWNER_ROOT
    if args.owner_root is not None:
        args.owner_root = args.owner_root.resolve()
    args.python = args.python.resolve()
    if args.config is not None:
        args.config = args.config.resolve()
        args.refresh_config = (args.refresh_config or args.config.with_name("scheduled_refresh.json")).resolve()
    elif args.refresh_config is not None:
        args.refresh_config = args.refresh_config.resolve()
    args.jobs_dir = args.jobs_dir.resolve()
    args.explicit_tick_timeout_seconds = args.tick_timeout_seconds
    args.tick_timeout_seconds = _resolve_tick_timeout_seconds(args.refresh_config, args.tick_timeout_seconds)
    return args


def _positive_seconds(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite duration")
    return result


@observed_cli("windows-task")
def run(argv=None, *, diagnostics) -> int:
    parser = OwnerArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "install", "remove", "run"), default="preview", nargs="?")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--refresh-config", type=Path)
    parser.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS_DIR)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--task-name")
    parser.add_argument("--owner-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--tick-timeout-seconds", type=_positive_seconds, default=None,
        help=(
            "Windows watchdog deadline for the complete tick process "
            f"(default: {DEFAULT_TICK_TIMEOUT_SECONDS}, or tick_seconds + {_WATCHDOG_GRACE_SECONDS} when larger)"
        ),
    )
    args = parser.parse_args(argv)
    if args.action != "remove":
        args.config = require_owner_path(parser, args.config, "--config")
    args.jobs_dir = require_owner_path(parser, args.jobs_dir, "--jobs-dir")
    args = _normalized(args)
    try:
        return _run_action(parser, args, diagnostics=diagnostics)
    except SystemExit as exc:
        if exc.code:
            cli_failure("windows-" + args.action, "task_control_failed", exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
        raise
    except Exception as exc:
        cli_failure("windows-" + args.action, "task_launch_failed", exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
        raise


def _task_xml(parser, args, sid, task_name):
    work_dir = args.owner_root or args.config.parent
    launcher = args.python.with_name("pythonw.exe")
    if not launcher.is_file():
        candidate = shutil.which("pythonw.exe")
        if candidate is None:
            parser.error("Windows scheduled refresh requires an installed pythonw.exe")
        launcher = Path(candidate)
    arguments = [
        "-B", str(_SELF_SCRIPT), "run", "--python", str(args.python),
    ]
    if getattr(args, "explicit_tick_timeout_seconds", None) is not None:
        arguments.extend(("--tick-timeout-seconds", str(args.tick_timeout_seconds)))
    arguments.extend(_action_args(args))
    if args.owner_root is not None:
        arguments.extend(("--owner-root", str(args.owner_root)))
    return task_definition(
        sid=sid, task_name=task_name, launcher=launcher, arguments=arguments, work_dir=work_dir,
    )


def _run_action(parser, args, *, diagnostics=None):
    if not _is_windows():
        parser.error("Windows Task Scheduler requires Windows")
    if args.action == "run":
        work_dir = args.owner_root or args.config.parent
        if not args.python.is_file():
            raise FileNotFoundError("configured tick interpreter is not a file")
        # Use the shared process owner so a timed-out launcher also reaps descendants.
        command = [str(args.python), "-B", str(ENTRY), *_action_args(args), "tick"]
        environment = dict(os.environ)
        if args.owner_root is not None:
            environment[OWNER_ENV] = str(args.owner_root)
        try:
            run_bounded(
                command, timeout_seconds=args.tick_timeout_seconds, cwd=str(work_dir),
                env=environment, discard_stdout=True,
            )
        except ChildTimeout as exc:
            cli_failure("windows-tick", "tick_timeout", exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
            return TICK_TIMEOUT_EXIT
        except ChildFailed as exc:
            cli_failure("windows-tick", f"tick_exit_{exc.returncode}", exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
            return exc.returncode
        return 0
    name, sid = _identity()
    task_name = args.task_name or f"FilingFetch-ScheduledRefresh-{sid}"
    if not _valid_task_name(task_name):
        parser.error("task name must be a single Windows task name")
    if args.action == "preview":
        definition = _task_xml(parser, args, sid, task_name)
        sys.stdout.write(json.dumps({"action": "preview", "task_name": task_name, "definition": definition}) + "\n")
        return 0
    existing = _query_task(task_name)
    if existing is not None and not _registered_task(existing, task_name, name, sid):
        parser.error("the task name belongs to a different Windows task")
    if args.action == "remove":
        if existing is None:
            parser.error("scheduled task state could not be confirmed; no registration receipt changed")
        _change_task(parser, ["/Delete", "/TN", task_name, "/F"], timeout=15)
    else:
        definition = _task_xml(parser, args, sid, task_name)
        target = xml.fromstring(definition)
        action = "t:Actions/t:Exec/"
        differs = existing is None or any(
            _find(existing, field) != _find(target, field) for field in (
                action + "Command", action + "Arguments", action + "WorkingDirectory",
                "t:Settings/t:MultipleInstancesPolicy", "t:Triggers/t:TimeTrigger/t:Repetition/t:Interval",
            )
        )
        if differs:
            with tempfile.TemporaryDirectory(prefix="sr-task-") as directory:
                path = Path(directory) / "task.xml"
                path.write_text('<?xml version="1.0" encoding="UTF-16"?>\n' + definition, encoding="utf-16")
                arguments = ["/Create", "/TN", task_name, "/XML", str(path)]
                if existing is not None:
                    arguments.append("/F")
                _change_task(parser, arguments, timeout=20)
            observed = _query_task(task_name)
            if observed is None or not _registered_task(observed, task_name, name, sid):
                parser.error("newly created task could not be confirmed")
    receipt = {"registered": args.action == "install", "task_name": task_name,
               "observed_at": utc_text(datetime.now(timezone.utc))}
    RefreshStore(args.jobs_dir).record_host(receipt)
    sys.stdout.write(json.dumps(receipt) + "\n")
    return 0


def console_main() -> int:
    return cli_exit(run)


if __name__ == "__main__":
    raise SystemExit(console_main())
