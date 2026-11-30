"""Owner delivery and reproducible, data-minimal diagnostics for ordinary filing-fetch runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import NoReturn
from typing import Any

from ff_owner_paths import DEFAULT_JOBS_DIR as DEFAULT_JOBS_DIR
from ff_feedback_packets import (
    FEEDBACK_FIELDS,
    DetailUnavailable,
    feedback_wire as feedback_wire,
    find_packet,
    offer_explicit,
    read_cli_failure as read_cli_failure,
    read_native_diagnostic as read_native_diagnostic,
    restore_native_detail,
    stage_explicit_detail,
    write_packet,
)
from ff_persistence import LockBusy
from ff_process_transport import ChildFailed, process_cleanup_facts
from ff_provider_cause import validated_acquisition_failure, validated_cause
from ff_runtime_log import (
    append_runtime_issue,
    child_failure_details,
    redact_diagnostic,
    redact_text,
    safe_identity,
)

OUT_ENV = "RESEARCH_FEEDBACK_OUT"
DIR_ENV = "RESEARCH_FEEDBACK_DIR"
RUN_ENV = "RESEARCH_FEEDBACK_RUN_ID"
ATTEMPT_ENV = "RESEARCH_FEEDBACK_ATTEMPT_ID"
RULE_CODES = frozenset(
    {"budget_exceeded", "byte_budget_exceeded", "cost_budget_exceeded", "acquisition_budget_exceeded"}
)
SCRIPTS = Path(__file__).resolve().parent


class OwnerArgumentParser(argparse.ArgumentParser):
    """Retain argparse's exit and usage protocol without reflecting a credential."""

    def error(self, message: str) -> NoReturn:
        super().error(redact_text(message))


@dataclass
class CliDiagnostics:
    surface: str
    argv: tuple[str, ...]
    code_version: str
    occurrence: str = field(default_factory=lambda: uuid.uuid4().hex)
    described_error: int | None = None
    warned_steps: set[tuple[str, ...]] = field(default_factory=set)

    def jobs_dir(self):
        for index, arg in enumerate(self.argv):
            if arg == "--jobs-dir" and index + 1 < len(self.argv):
                return self.argv[index + 1]
            if arg.startswith("--jobs-dir="):
                return arg.partition("=")[2]
        return None

    def execution(self):
        input_ref = hashlib.sha256(json.dumps(self.argv, ensure_ascii=True).encode("ascii")).hexdigest()
        return {"surface": self.surface, "code_version": self.code_version, "input_ref": input_ref}

    def note(self, error):
        if error is not None:
            self.described_error = id(error)


def source_package_hashes(root: Path, packages: tuple[str, ...]):
    """Hash a package's installed source with stable relative path identity."""
    for package in packages:
        for path in sorted((root / package).rglob("*.py")):
            logical_path = path.relative_to(root).as_posix().encode("utf-8")
            yield logical_path + b"\0" + hashlib.sha256(path.read_bytes()).digest()


def implementation_version(
    source: str, fallback: str, *, related: tuple[str, ...] = (), packages: tuple[str, ...] = (),
) -> str:
    try:
        owner_source = Path(source)
        digest = hashlib.sha256(owner_source.read_bytes())
        for filename in related:
            part = owner_source.parent / filename
            digest.update(part.name.encode("utf-8") + b"\0" + hashlib.sha256(part.read_bytes()).digest())
        for package_hash in source_package_hashes(owner_source.parent, packages):
            digest.update(package_hash)
        return digest.hexdigest()
    except OSError:
        return fallback


def observed_cli(surface, *, local_only=False, version: Callable[[], str] | None = None):
    """Bind one process entry, including owner-side validation after argument parsing."""
    def decorate(function):
        code_version = (version() if version is not None
                        else implementation_version(function.__code__.co_filename, "ff-cli/1"))

        @wraps(function)
        def run(argv=None):
            invocation = CliDiagnostics(surface, tuple(sys.argv[1:] if argv is None else argv), code_version)
            try:
                return function(argv, diagnostics=invocation)
            except SystemExit as error:
                if error.code and id(error) != invocation.described_error:
                    _entry_failure(invocation, "argument_error", error, local_only=local_only, no_dispatch=True)
                raise
            except Exception as error:
                if id(error) != invocation.described_error:
                    _entry_failure(invocation, "fatal", error, local_only=local_only)
                raise

        return run
    return decorate


def cli_exit(entry) -> int:
    """Render the final CLI-only traceback without exception text or machine inputs."""
    try:
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="backslashreplace")
        return entry()
    except Exception as error:
        if sys.stderr is not None:
            try:
                sys.stderr.write("Traceback (most recent call last):\n")
                trace = error.__traceback__
                while trace is not None:
                    code = trace.tb_frame.f_code
                    filename = safe_identity(Path(code.co_filename).name)
                    sys.stderr.write(f'  File "{filename}", line {trace.tb_lineno}\n')
                    trace = trace.tb_next
                sys.stderr.write(f"{safe_identity(type(error).__name__)}\n")
            except (OSError, ValueError):
                # The ingress already retained the original cause through its own sinks.
                pass
        return 1


def _entry_failure(invocation, reason, error, *, local_only, no_dispatch=False):
    if local_only:
        record_runtime_failure(invocation.surface, reason, error, jobs_dir=invocation.jobs_dir(),
                               diagnostics=invocation)
    else:
        cli_failure(invocation.surface, reason, error, jobs_dir=invocation.jobs_dir(), no_dispatch=no_dispatch,
                    diagnostics=invocation)


def identity(run_id, attempt, step, reference, version, *, labels=None):
    if labels is None:
        labels = os.environ
    return {
        "schema_version": "feedback-observation/1",
        "owner": "filing-fetch",
        "run_id": safe_identity(labels.get(RUN_ENV) or run_id),
        "attempt_id": safe_identity(labels.get(ATTEMPT_ENV) or str(attempt)),
        "step_id": step,
        "evidence_ref": reference,
        "version": version,
    }


def retained_identity(run_id, attempt, step, reference, version, *, stored):
    """Read the original owner's coordinates, including spelling from an earlier release."""
    base = identity(run_id, attempt, step, reference, version, labels={})
    if isinstance(stored, dict):
        for name in ("run_id", "attempt_id"):
            value = stored.get(name)
            if isinstance(value, str) and value:
                base[name] = value
    return base


def cause_details(error, *, reason):
    try:
        return _cause_details(error, reason=reason)
    except Exception:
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
                except OSError:
                    pass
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


def owner_child_environment():
    """Each downstream owner publishes in its own outbox, never into the caller's exclusive files."""
    return {
        key: value for key, value in os.environ.items() if key not in {OUT_ENV, DIR_ENV, RUN_ENV, ATTEMPT_ENV}
    }


@dataclass(frozen=True)
class FeedbackRouting:
    """An invocation's optional inbox ahead of the native owner's directory."""

    override: Path | None = None

    @classmethod
    def from_process(cls) -> FeedbackRouting:
        override = os.environ.get(DIR_ENV)
        return cls(Path(override) if override else None)

    def targets(self, native: Path | None) -> list[Path]:
        return list(dict.fromkeys(path for path in (self.override, native) if path is not None))


def _job_directory(jobs_dir) -> Path | None:
    return Path(jobs_dir) if jobs_dir else DEFAULT_JOBS_DIR


def observation_directories(jobs_dir=None, *, routing: FeedbackRouting | None = None):
    targets = routing if routing is not None else FeedbackRouting.from_process()
    native = _job_directory(jobs_dir)
    return targets.targets(native / "observations" if native is not None else None)


def record_runtime_failure(
    surface, reason, error=None, *, jobs_dir=None, run_id=None, detail=None, base=None,
    diagnostics=None, execution=None, routing: FeedbackRouting | None = None,
) -> bool:
    """Record locally without creating F4 work. Return whether the journal was written."""
    try:
        if diagnostics:
            diagnostics.note(error)
        if base is None:
            occurrence = diagnostics.occurrence if diagnostics else uuid.uuid4().hex
            base = identity(run_id or occurrence, 1, f"{surface}/{occurrence}", f"ff-cli/1/{occurrence}", "ff-cli/1")
        row = dict(base, check_id="execution-outcome", expected="completed", actual=reason,
                   disposition="deviation", issue_key=reason)
        notice = _SinkNotice(base, diagnostics)
        targets = routing if routing is not None else FeedbackRouting.from_process()
        _write_runtime_issue(
            targets.targets(_job_directory(jobs_dir)), [row], detail or cause_details(error, reason=reason),
            execution=diagnostics.execution() if diagnostics else execution, notice=notice,
        )
        notice.emit()
        return notice.failure is None
    except Exception as failure:
        warn_diagnostic_unavailable("runtime log", failure, scope=base, diagnostics=diagnostics)
        return False



def _restore_terminal_detail(packet, detail):
    try:
        restore_native_detail(packet, detail)
    except (OSError, ValueError, TypeError) as error:
        marker = feedback_wire(dict(zip(FEEDBACK_FIELDS, packet.header)))
        warn_diagnostic_unavailable("feedback detail", error, scope=marker)


def terminal_was_offered(row, jobs_dir, *, detail=None, routing: FeedbackRouting | None = None):
    packet = find_packet(row, observation_directories(jobs_dir, routing=routing), started=False)
    if packet is None:
        return False
    _restore_terminal_detail(packet, detail)
    return True


def start_was_offered(row, jobs_dir, *, routing: FeedbackRouting | None = None):
    return find_packet(row, observation_directories(jobs_dir, routing=routing), started=True) is not None


def warn_diagnostic_unavailable(
    component: str, error: Exception, *, scope: dict | None = None, diagnostics: CliDiagnostics | None = None,
) -> None:
    """Report a failed diagnostics channel without changing the business protocol."""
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
    warning_scope = tuple(facts)
    if diagnostics and warning_scope in diagnostics.warned_steps:
        return
    if diagnostics:
        diagnostics.warned_steps.add(warning_scope)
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
class _SinkNotice:
    scope: dict
    diagnostics: CliDiagnostics | None
    failure: tuple[str, Exception] | None = None

    def note(self, component, error):
        if error is not None:
            self.failure = component, error

    def emit(self):
        if self.failure is not None:
            component, error = self.failure
            warn_diagnostic_unavailable(component, error, scope=self.scope, diagnostics=self.diagnostics)


def _write_runtime_issue(roots, rows, detail, *, execution, notice):
    notice.note("runtime log", append_runtime_issue(roots, rows, detail, execution=execution))


def _publish_native(targets, marker_key, marker, group, prefix, frozen, *, detail, detail_for_all, started, notice):
    failed = None
    detail_failure = None
    for root in targets:
        try:
            write_packet(root, marker_key, marker, group, prefix, frozen, detail=detail,
                          detail_for_all=detail_for_all, started=started)
            return True
        except DetailUnavailable as error:
            detail_failure = error.__cause__ or error
        except LockBusy as error:
            # A concurrent writer is already publishing to this same native destination.
            notice.note("feedback publication", error)
            return False
        except OSError as error:
            failed = error
    if detail_failure is not None:
        notice.note("feedback detail", detail_failure)
        if not frozen:
            return _publish_native(targets, marker_key, marker, group, prefix, frozen, detail=None,
                                   detail_for_all=detail_for_all, started=started, notice=notice)
    else:
        notice.note("feedback publication", failed)
    return False


def publish(
    rows, *, jobs_dir=None, file=None, context=(), detail=None, recoverable=False,
    detail_for_all=False, diagnostics=None, execution=None, routing: FeedbackRouting | None = None,
):
    """Explicit sidecars keep append semantics. Native packets use one immutable occurrence identity.

    The .ready signal follows a complete same-directory atomic write. On a cold revisit an
    already-delivered identical packet remains acknowledged. A failed sidecar falls back to
    the registered owner state, even when an additional outbox path is unavailable.
    """
    try:
        offered = True
        notices = []
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        if diagnostics is not None and execution is None:
            execution = diagnostics.execution()
        context = [feedback_wire(row) for row in context]
        for row in rows:
            groups.setdefault(tuple(row[k] for k in FEEDBACK_FIELDS), []).append(row)
        route = routing if routing is not None else FeedbackRouting.from_process()
        directories = observation_directories(jobs_dir, routing=route)
        runtime_roots = route.targets(_job_directory(jobs_dir))
        for original_key, original_group in groups.items():
            local_detail = detail is not None and tuple(rows[0][key] for key in FEEDBACK_FIELDS) == original_key
            only_start = all(row["check_id"] == "action-started" for row in original_group)
            previous = find_packet(original_group[0], directories, started=False)
            if previous is not None:
                if not only_start and local_detail:
                    _restore_terminal_detail(previous, detail)
                continue
            group = [feedback_wire(row) for row in original_group]
            marker_key = tuple(group[0][key] for key in FEEDBACK_FIELDS)
            prefix = [r for r in context if tuple(r[key] for key in FEEDBACK_FIELDS) == marker_key]
            native_start = original_group[0] if only_start else (
                dict(prefix[0], **dict(zip(FEEDBACK_FIELDS, original_key))) if prefix else None
            )
            active = find_packet(native_start, directories, started=True) if native_start else None
            if only_start and active is not None:
                continue
            legacy_root = active.root if active is not None and active.header != marker_key else None
            # The raw start must remain available for F4. Its terminal carries
            # the same owner/evidence/step with safe caller coordinates.
            targets = list(dict.fromkeys([legacy_root, *directories])) if legacy_root is not None else directories
            marker = dict(zip(FEEDBACK_FIELDS, marker_key))
            notice = _SinkNotice(marker, diagnostics)
            notices.append(notice)
            frozen = recoverable or (not only_start and any(r["check_id"] == "job-outcome" for r in group))
            _write_runtime_issue(
                runtime_roots, group, detail if local_detail else None,
                execution=execution, notice=notice,
            )
            if file and legacy_root is None:
                explicit = group
                diagnostic_available = not local_detail
                if local_detail:
                    for root in targets:
                        try:
                            prepared = stage_explicit_detail(
                                root, marker_key, marker, group, detail,
                                detail_for_all=detail_for_all, started=only_start,
                            )
                            if prepared is not None:
                                explicit = prepared
                                diagnostic_available = True
                                break
                        except (OSError, LockBusy) as error:
                            notice.note("feedback detail", error)
                if (diagnostic_available or not frozen) and offer_explicit(file, explicit):
                    continue
            if legacy_root is not None:
                prefix = []
            offered = _publish_native(targets, marker_key, marker, group, prefix, frozen,
                                      detail=detail if local_detail else None, detail_for_all=detail_for_all,
                                      started=only_start, notice=notice) and offered
        for notice in notices:
            notice.emit()
        return offered
    except Exception as error:
        # The owner result and fee record take precedence over optional diagnostics.
        warn_diagnostic_unavailable("feedback publication", error, diagnostics=diagnostics)
        return False


def cli_failure(surface, reason, error=None, *, jobs_dir=None, no_dispatch=False, diagnostics=None):
    if diagnostics:
        diagnostics.note(error)
    op = diagnostics.occurrence if diagnostics else uuid.uuid4().hex
    base = identity(op, 1, f"{surface}/{op}", f"ff-cli/1/{op}", "ff-cli/1")
    row = dict(
        base,
        check_id="execution-outcome",
        expected="completed",
        actual=reason,
        disposition="deviation",
        issue_key=reason,
    )
    rows = [row]
    if no_dispatch:
        rows.append(
            dict(
                base,
                check_id="provider-start",
                expected="not_started",
                actual="not_started",
                disposition="expected",
            )
        )
        rows.append(
            dict(
                base,
                check_id="provider-usage",
                expected="accounted",
                actual="not_applicable",
                disposition="expected",
            )
        )
    detail = cause_details(error, reason=reason)
    publish(rows, file=os.environ.get(OUT_ENV), jobs_dir=jobs_dir, detail=detail, diagnostics=diagnostics)
    return base["evidence_ref"]
