"""Owner of filing-fetch runtime feedback delivery: journal and native packets.

The optional feedback layer records what happened without creating F4 work and
without changing a business result: the journal row lands once in the first
reachable root, each native packet keeps its immutable occurrence identity, and
a delivery that ultimately succeeds through a fallback destination stays
silent on the business surface.

The owner lives beside the flat feedback runtime modules: the adapter package
eagerly imports the catalog adapter, so a module under it would pull the
company-wiki connection into every pure feedback import.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filing_fetch.transport.ff_feedback_packets import (
    FEEDBACK_FIELDS,
    DetailUnavailable,
    feedback_wire,
    find_packet,
    write_explicit,
    restore_native_detail,
    stage_explicit_detail,
    write_packet,
)
from filing_fetch.transport.ff_owner_paths import DEFAULT_JOBS_DIR
from filing_fetch.transport.ff_persistence import LockBusy
from filing_fetch.transport.ff_feedback_context import ATTEMPT_ENV, DIR_ENV, RUN_ENV
from filing_fetch.transport.ff_runtime_log import append_runtime_issue, safe_identity
from filing_fetch.transport.ff_feedback_diagnostic import DiagnosticNotice, cause_details, warn_diagnostic_unavailable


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


def _write_runtime_issue(roots, rows, detail, *, execution, notice):
    """Place the journal record once; on total failure keep every root's real cause."""
    failures = []
    for root in roots:
        error = append_runtime_issue([root], rows, detail, execution=execution)
        if error is None:
            return  # First reachable journal holds the record; legs before it are fallback legs.
        failures.append(error)
    for error in failures:
        notice.note("runtime log", error)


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
        notice = DiagnosticNotice(base, diagnostics)
        targets = routing if routing is not None else FeedbackRouting.from_process()
        _write_runtime_issue(
            targets.targets(_job_directory(jobs_dir)), [row], detail or cause_details(error, reason=reason),
            execution=diagnostics.execution() if diagnostics else execution, notice=notice,
        )
        notice.emit()
        return not notice.failures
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


def _publish_native(targets, marker_key, marker, group, prefix, frozen, *, detail, detail_for_all, started, notice):
    """Report what was actually lost, preserving the order of failures across destinations."""
    def try_destinations(payload):
        failures = []
        for root in targets:
            try:
                write_packet(root, marker_key, marker, group, prefix, frozen, detail=payload,
                             detail_for_all=detail_for_all, started=started)
                return True, failures
            except DetailUnavailable as error:
                failures.append(("feedback detail", error.__cause__ or error))
            except LockBusy as error:
                # A concurrent publisher owns this occurrence. Never duplicate its packet.
                failures.append(("feedback publication", error))
                break
            except OSError as error:
                failures.append(("feedback publication", error))
        return False, failures

    delivered, failures = try_destinations(detail)
    if delivered:
        return True
    detail_failures = [item for item in failures if item[0] == "feedback detail"]
    busy = any(isinstance(error, LockBusy) for _, error in failures)
    if detail_failures and not frozen and not busy:
        delivered, retry_failures = try_destinations(None)
        failures = detail_failures if delivered else [*failures, *retry_failures]
    for component, error in failures:
        notice.note(component, error)
    return delivered


def publish(
    rows, *, jobs_dir=None, file=None, context=(), detail=None, recoverable=False,
    detail_for_all=False, diagnostics=None, execution=None, routing: FeedbackRouting | None = None,
):
    """Explicit sidecars keep append semantics. Native packets use one immutable occurrence identity.

    The .ready signal follows a complete same-directory atomic write. On a cold revisit an
    already-delivered identical packet remains acknowledged. A failed sidecar falls back to
    the registered owner state, even when an additional outbox path is unavailable.
    """
    notices: list[DiagnosticNotice] = []
    try:
        offered = True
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
            notice = DiagnosticNotice(marker, diagnostics)
            notices.append(notice)
            frozen = recoverable or (not only_start and any(r["check_id"] == "job-outcome" for r in group))
            _write_runtime_issue(
                runtime_roots, group, detail if local_detail else None,
                execution=execution, notice=notice,
            )
            stage_failures: list[Exception] = []
            sidecar_failure: OSError | None = None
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
                            stage_failures.append(DetailUnavailable("diagnostic slot contains history"))
                        except (OSError, LockBusy) as error:
                            stage_failures.append(error)
                if diagnostic_available or not frozen:
                    try:
                        write_explicit(file, explicit)
                    except OSError as error:
                        sidecar_failure = error
                    else:
                        if not diagnostic_available:
                            for failure in stage_failures:
                                notice.note("feedback detail", failure)
                        continue
            if legacy_root is not None:
                prefix = []
            native_notice = DiagnosticNotice(marker, diagnostics)
            delivered = _publish_native(targets, marker_key, marker, group, prefix, frozen,
                                        detail=detail if local_detail else None, detail_for_all=detail_for_all,
                                        started=only_start, notice=native_notice)
            if not delivered or any(component == "feedback detail" for component, _ in native_notice.failures):
                for failure in stage_failures:
                    notice.note("feedback detail", failure)
            if not delivered and sidecar_failure is not None:
                notice.note("feedback publication", sidecar_failure)
            for component, failure in native_notice.failures:
                notice.note(component, failure)
            offered = offered and delivered
        for notice in notices:
            notice.emit()
        return offered
    except Exception as error:
        # The owner result and fee record take precedence over optional diagnostics.
        for notice in notices:
            notice.emit()
        warn_diagnostic_unavailable("feedback publication", error, diagnostics=diagnostics)
        return False
