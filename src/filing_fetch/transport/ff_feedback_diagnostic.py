"""Owner coordination for filing-fetch diagnostic sinks.

One feedback call can fail several optional diagnostics at once, and one
component can fail on several destinations with different causes. This owner
keeps every truly different failure visible once, in fault order, and
deduplicates the same failure. It never changes a business protocol or result.

The owner lives beside the flat feedback runtime modules: the adapter package
eagerly imports the catalog adapter, so a module under it would pull the
company-wiki connection into every pure feedback import.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from filing_fetch.transport.ff_process_transport import ChildFailed, process_cleanup_facts
from filing_fetch.transport.ff_provider_cause import validated_acquisition_failure, validated_cause
from filing_fetch.transport.ff_runtime_log import child_failure_details, redact_diagnostic, safe_identity

if TYPE_CHECKING:
    from filing_fetch.transport.ff_feedback_cli import CliDiagnostics

SCRIPTS = Path(__file__).resolve().parents[2]
_LOGGER = logging.getLogger("filing_fetch.feedback_diagnostic")


def cause_details(error, *, reason):
    try:
        return _cause_details(error, reason=reason)
    except Exception as exc:
        _LOGGER.debug("cause detail extraction failed for %s: %s", reason, type(exc).__name__, exc_info=True)
        return {"schema_version": "ff-failure-detail/1", "reason": reason, "diagnostic": "cause_unavailable"}


def _cause_details(error, *, reason):
    """Follow Python's native chains, including explicit suppression; omit messages, bodies and absolute paths."""
    child = None
    causes = []
    pending = [("raised", error)] if error is not None else []
    seen = set()
    while pending:
        relation, exc = pending.pop()
        if id(exc) in seen:
            continue
        seen.add(id(exc))
        frames = []
        trace = exc.__traceback__
        while trace is not None:
            code = trace.tb_frame.f_code
            filename = Path(code.co_filename)
            frame = {"file": filename.name, "function": code.co_name, "line": trace.tb_lineno}
            if filename.is_relative_to(SCRIPTS):
                try:
                    frame["source_sha256"] = hashlib.sha256(filename.read_bytes()).hexdigest()
                except OSError as read_error:
                    _LOGGER.debug("source hash read skipped for %s: %s", filename.name, type(read_error).__name__)
            frames.append(frame)
            trace = trace.tb_next
        item = {"relation": relation, "type": type(exc).__name__, "frames": frames}
        if child is None and isinstance(exc, ChildFailed):
            child = child_failure_details(exc.returncode, exc.stderr, truncated=exc.stderr_truncated)
        cleanup = process_cleanup_facts(exc)
        if cleanup:
            item["process_cleanup"] = cleanup
        for name in ("errno", "winerror", "lineno", "colno", "pos"):
            value = getattr(exc, name, None)
            if type(value) is int:
                item[name] = value
        causes.append(item)
        if exc.__context__ is not None and exc.__context__ is not exc.__cause__:
            pending.append(("context", exc.__context__))
        if exc.__cause__ is not None:
            pending.append(("cause", exc.__cause__))
    result = {"schema_version": "ff-failure-detail/1", "reason": reason, "causes": causes}
    if child is not None:
        result["child_process"] = child
    if error is not None:
        failure = validated_acquisition_failure(
            getattr(error, "acquisition_failure", None)
        ) or validated_cause(getattr(error, "upstream_cause", None))
        if failure:
            result["owner_reason"] = failure["code"]
    return redact_diagnostic(result)


def warn_diagnostic_unavailable(
    component: str, error: Exception, *, scope: dict | None = None, diagnostics: "CliDiagnostics | None" = None,
) -> None:
    """Report a failed diagnostics channel without changing the business protocol.

    The same failure stays silent once reported; a new component, coordinate or
    cause class is a truly different failure and stays visible.
    """
    error_type = type(error).__name__
    if not re.fullmatch(r"[A-Za-z_]\w{0,95}", error_type, re.ASCII):
        error_type = "Exception"
    facts = []
    if scope:
        for name in ("run_id", "attempt_id", "step_id"):
            value = scope.get(name)
            if isinstance(value, str):
                safe = safe_identity(value)
                if not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", safe) or ":/" in safe or safe.startswith("/"):
                    safe = "ref-" + hashlib.sha256(safe.encode("utf-8", errors="surrogatepass")).hexdigest()
                facts.append(f"{name}={safe}")
    warning_key = (component, tuple(facts), error_type)
    if diagnostics is not None:
        if warning_key in diagnostics.warned_steps:
            return
        diagnostics.warned_steps.add(warning_key)
    suffix = " " + " ".join(facts) if facts else ""
    stream = sys.stderr  # pythonw.exe may have no attached diagnostic stream.
    if stream is None:
        return
    try:
        stream.write(f"warning: filing-fetch {component} unavailable{suffix} ({error_type})\n")
        stream.flush()
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        # An unavailable host diagnostic stream cannot change the business result.
        return


@dataclass
class DiagnosticNotice:
    """Collect each distinct sink failure of one call and emit them in fault order."""

    scope: dict
    diagnostics: "CliDiagnostics | None"
    failures: list[tuple[str, Exception]] = field(default_factory=list)
    _reported: set[tuple[str, str]] = field(default_factory=set, init=False, repr=False)

    def note(self, component: str, error: Exception | None) -> None:
        """Record a real sink failure; an identical repeat of one failure dedupes."""
        if error is None:
            return
        key = (component, type(error).__name__)
        if key in self._reported:
            return
        self._reported.add(key)
        self.failures.append((component, error))

    def emit(self) -> None:
        for component, error in self.failures:
            warn_diagnostic_unavailable(component, error, scope=self.scope, diagnostics=self.diagnostics)
