"""Bounded, data-minimal native diagnostics for filing-fetch."""

from __future__ import annotations

import builtins
from datetime import UTC, datetime
import errno
from io import BytesIO
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import time

from filing_fetch.transport.ff_persistence import acquire_file_lock, owner_io_path, separate_partial_line
from filing_fetch.transport.ff_redaction import redact_diagnostic as redact_diagnostic, redact_text as redact_text


RUNTIME_LOG_NAME = "runtime-errors.jsonl"
_MAX_LOG_BYTES = 2 * 1024 * 1024
_DEFAULT_BACKUP_COUNT = 5
_LOCK_TIMEOUT_SECONDS = 15.0
_ROLLOVER_RETRY_ATTEMPTS = 4
_ROLLOVER_RETRY_BASE_SECONDS = 0.015
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
_TRANSIENT_POSIX_ERRNOS = frozenset({errno.EAGAIN, errno.EACCES})
_LABEL = re.compile(r"[A-Za-z0-9_.:/-]+")
_LOGGER = logging.getLogger("filing_fetch.runtime_log")


def safe_identity(value: str) -> str:
    """Keep caller identity when safe and use an opaque stable reference for any credential."""
    if redact_text(value) == value:
        return value
    return "ref-" + hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def caller_coordinates(run_id, attempt_id):
    """Compare raw historical labels and their opaque current form without leaking either input."""
    return tuple(safe_identity(value) if isinstance(value, str) else None for value in (run_id, attempt_id))


_TRACEBACK_HEADER = b"Traceback (most recent call last):"
_TRACEBACK_FRAME = re.compile(rb'^  File "([^"]+)", line ([0-9]{1,8})(?:, in .*)?$')
_EXCEPTION_LINE = re.compile(rb"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?::(?=\s|$)|$)")
_SAFE_FILENAME = re.compile(rb"[A-Za-z0-9_.-]{1,96}")
_BUILTIN_EXCEPTIONS = frozenset(
    name.encode("ascii")
    for name, value in vars(builtins).items()
    if isinstance(value, type) and value.__module__ == "builtins" and issubclass(value, BaseException)
)


def child_failure_details(returncode: int, stderr: bytes, *, truncated: bool = False) -> dict:
    """Project known diagnostic shapes without retaining any child stream text."""
    if not stderr:
        return {"exit_code": returncode, "stderr_form": "empty"}
    if _TRACEBACK_HEADER in stderr or truncated:
        facts = {"exit_code": returncode, "stderr_form": "python_traceback"}
        last_frame: dict[str, int | str] | None = None
        tracing = truncated
        for raw in BytesIO(stderr):
            line = raw.rstrip(b"\r\n")
            if line == _TRACEBACK_HEADER:
                last_frame = None
                tracing = True
                continue
            if not tracing:
                continue
            frame = _TRACEBACK_FRAME.fullmatch(line)
            if frame is not None:
                filename, number = frame.groups()
                basename = re.split(rb"[/\\]", filename)[-1]
                last_frame = {"line": int(number)}
                if _SAFE_FILENAME.fullmatch(basename):
                    filename_label = basename.decode("ascii")
                    if safe_identity(filename_label) == filename_label:
                        last_frame["file"] = filename_label
                continue
            name = _EXCEPTION_LINE.match(line)
            if last_frame is None or name is None:
                continue
            tracing = False  # Continuation lines are exception text, not types.
            if len(name[1]) > 96:
                continue
            kind = name[1].decode("ascii")
            facts["last_frame"] = last_frame
            if safe_identity(kind) == kind:
                facts["exception_type"] = kind
            else:
                facts.pop("exception_type", None)
            facts.pop("builtin_exception", None)
            if name[1] in _BUILTIN_EXCEPTIONS:
                facts["builtin_exception"] = facts["exception_type"]
        if not truncated or "exception_type" in facts:
            return facts
    if b": can't open file " in stderr or stderr.startswith(b"Fatal Python error:"):
        return {"exit_code": returncode, "stderr_form": "python_startup_error"}
    return {"exit_code": returncode, "stderr_form": "unclassified"}


def diagnostic_fields(
    value: object, *, labels: tuple[str, ...], numbers: tuple[str, ...] = (),
) -> dict:
    if not isinstance(value, dict):
        return {}
    projected: dict[str, str | int] = {}
    for key in labels:
        field = value.get(key)
        if isinstance(field, str) and redact_text(field) == field and re.fullmatch(r"[\w.<>-]+", field):
            projected[key] = field
    for key in numbers:
        field = value.get(key)
        if type(field) is int:
            projected[key] = field
    return projected


def diagnostic_view(value: object) -> dict | None:
    # Keep the existing cause vocabulary. Older free-form diagnostics must
    # not introduce messages or physical paths into this public receipt.
    if not isinstance(value, dict) or value.get("schema_version") != "ff-failure-detail/1":
        return None
    public = diagnostic_fields(value, labels=("reason", "owner_reason", "diagnostic"))
    public["schema_version"] = "ff-failure-detail/1"
    causes = value.get("causes")
    if isinstance(causes, list):
        public["causes"] = []
        for cause in causes:
            row = diagnostic_fields(
                cause, labels=("relation", "type"),
                numbers=("errno", "winerror", "lineno", "colno", "pos"),
            )
            if not isinstance(cause, dict) or not {"relation", "type"} <= row.keys():
                continue
            for field, labels, numbers in (
                ("frames", ("file", "function", "source_sha256"), ("line",)),
                ("process_cleanup", ("stage", "type"), ()),
            ):
                entries = cause.get(field)
                if isinstance(entries, list):
                    row[field] = [
                        item for entry in entries
                        if (item := diagnostic_fields(entry, labels=labels, numbers=numbers))
                    ]
            public["causes"].append(row)
    child = value.get("child_process")
    if isinstance(child, dict):
        fields = diagnostic_fields(
            child, labels=("stderr_form", "builtin_exception", "exception_type"), numbers=("exit_code",),
        )
        frame = diagnostic_fields(child.get("last_frame"), labels=("file",), numbers=("line",))
        if frame:
            fields["last_frame"] = frame
        if fields:
            public["child_process"] = fields
    return public


def _label(value: str) -> str:
    if (safe_identity(value) == value and _LABEL.fullmatch(value) and not value.startswith("/")
            and all(part not in value for part in ("..", "://", ":/"))):
        return value
    return "ref-" + hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _fields(item: dict, keys: tuple[str, ...]) -> dict[str, str]:
    return {key: _label(value) for key in keys if isinstance(value := item.get(key), str)}


def _is_transient_lock_error(exc: OSError) -> bool:
    """Identify transient file-sharing or lock contention errors during rollover."""
    if sys.platform == "win32":
        return getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS
    return exc.errno in _TRANSIENT_POSIX_ERRNOS


def _replace_with_retry(src: str, dst: str) -> bool:
    """Atomically replace src -> dst; defer only on transient lock errors."""
    for attempt in range(_ROLLOVER_RETRY_ATTEMPTS):
        try:
            os.replace(src, dst)
            return True
        except OSError as exc:
            if not _is_transient_lock_error(exc):
                raise
            if attempt + 1 < _ROLLOVER_RETRY_ATTEMPTS:
                time.sleep(_ROLLOVER_RETRY_BASE_SECONDS * (attempt + 1))
    return False


class _OwnerLogHandler(RotatingFileHandler):
    failure: OSError | None = None
    rollover_deferred: bool = False

    def handleError(self, record: logging.LogRecord) -> None:
        # Never send a traceback or its record arguments to the host.
        raised = sys.exc_info()[1]
        self.failure = raised if isinstance(raised, OSError) else OSError("diagnostic write failed")

    def flush(self) -> None:
        self.acquire()
        try:
            if self.stream is not None and hasattr(self.stream, "flush"):
                self.stream.flush()
                try:
                    fileno = self.stream.fileno()
                except (OSError, ValueError, AttributeError):
                    fileno = None
                if fileno is not None:
                    os.fsync(fileno)
        finally:
            self.release()

    def doRollover(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]  # FileHandler uses None to reopen lazily.
        if self.backupCount <= 0:
            return
        for index in range(self.backupCount - 1, 0, -1):
            source = self.rotation_filename(f"{self.baseFilename}.{index}")
            dest = self.rotation_filename(f"{self.baseFilename}.{index + 1}")
            if os.path.exists(source):
                if not _replace_with_retry(source, dest):
                    self.rollover_deferred = True
                    return
        dest = self.rotation_filename(f"{self.baseFilename}.1")
        if os.path.exists(self.baseFilename):
            if not _replace_with_retry(self.baseFilename, dest):
                # Transient shared-read lock: defer rollover so FileHandler.emit()
                # safely appends and fsyncs the current event without loss.
                self.rollover_deferred = True
                return
        self.rollover_deferred = False


def append_locked_log(
    path: Path,
    event: dict,
    *,
    max_bytes: int = _MAX_LOG_BYTES,
    backup_count: int = _DEFAULT_BACKUP_COUNT,
    lock_timeout_seconds: float = _LOCK_TIMEOUT_SECONDS,
) -> None:
    """Append a safe JSON object with fsync durability or raise permanent I/O failure."""
    payload = json.dumps(redact_diagnostic(event), ensure_ascii=True, separators=(",", ":"))
    path = owner_io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with acquire_file_lock(path.with_suffix(".lock"), timeout_seconds=lock_timeout_seconds):
        with path.open("ab+") as existing:
            separate_partial_line(existing)
        handler = _OwnerLogHandler(
            path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=True,
        )
        try:
            handler.handle(logging.makeLogRecord({"msg": payload, "levelno": logging.WARNING}))
        finally:
            handler.close()
        if handler.failure is not None:
            raise handler.failure


class RuntimeLogWriter:
    """Durable JSONL log writer with deferred rollover and deduplicated permanent-fault warnings."""

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = _MAX_LOG_BYTES,
        backup_count: int = _DEFAULT_BACKUP_COUNT,
        lock_timeout_seconds: float = _LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.lock_timeout_seconds = lock_timeout_seconds
        self._warned_errors: set[tuple[str, int | None, int | None]] = set()

    def _warn_once(self, error: OSError) -> None:
        key = (type(error).__name__, getattr(error, "errno", None), getattr(error, "winerror", None))
        if key in self._warned_errors:
            return
        self._warned_errors.add(key)
        stream = sys.stderr
        if stream is None:
            return
        try:
            stream.write(f"warning: filing-fetch runtime log unavailable ({type(error).__name__})\n")
            stream.flush()
        except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
            return

    def write(self, event: dict) -> bool:
        try:
            append_locked_log(
                self.path,
                event,
                max_bytes=self.max_bytes,
                backup_count=self.backup_count,
                lock_timeout_seconds=self.lock_timeout_seconds,
            )
        except OSError as error:
            self._warn_once(error)
            return False
        self._warned_errors.clear()
        return True


def execution_view(value: object) -> dict:
    """Project optional provenance without allowing an old record to supply scope or event fields."""
    if not isinstance(value, dict):
        return {}
    projected = {}
    surface = value.get("surface")
    if isinstance(surface, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", surface):
        if safe_identity(surface) == surface:
            projected["surface"] = surface
    for key in ("code_version", "input_ref"):
        token = value.get(key)
        if isinstance(token, str) and re.fullmatch(r"[a-f0-9]{64}", token):
            projected[key] = token
    version = value.get("code_version")
    if isinstance(version, str) and re.fullmatch(r"ff-[a-z0-9-]{1,48}/\d{1,4}", version):
        projected["code_version"] = version
    return projected


def append_runtime_issue(
    roots: list[Path], rows: list[dict], detail: dict | None = None, *, execution: dict | None = None,
) -> Exception | None:
    """Write one warning per stage. Return the last sink error if both are unavailable."""
    try:
        if not any(row.get("disposition") in {"deviation", "unknown"} or row.get("refusal_code") for row in rows):
            return None
        scope = _fields(rows[0], ("owner", "run_id", "attempt_id", "step_id", "evidence_ref", "version"))
        record: dict[str, object] = {
            "schema_version": "ff-runtime-log/1",
            "level": "warning",
            "observed_at": datetime.now(UTC).isoformat(),
            "event": scope["step_id"].partition("/")[0],
            **scope,
            "checks": [
                _fields(row, ("check_id", "expected", "actual", "disposition", "issue_key", "refusal_code"))
                for row in rows
            ],
        }
        record.update(execution_view(execution))
        projected = diagnostic_view(detail)
        if projected is not None:
            record["diagnostic"] = projected
        failure = None
        for root in roots:
            try:
                append_locked_log(root / "logs" / RUNTIME_LOG_NAME, record)
            except (OSError, ValueError) as error:
                failure = error
            else:
                return None
        return failure
    except Exception as error:
        # A projection problem cannot change the owner result.
        _LOGGER.debug("runtime issue projection failed: %s", type(error).__name__, exc_info=True)
        return error
