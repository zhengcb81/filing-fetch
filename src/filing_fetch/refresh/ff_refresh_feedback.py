"""Publish and reoffer observations owned by a scheduled refresh slot."""

import os
import re

from filing_fetch.transport.ff_feedback_packets import feedback_value_digest
from filing_fetch.transport.ff_runtime_feedback import (
    OUT_ENV,
    RULE_CODES,
    FeedbackRouting,
    cause_details,
    publish,
    record_runtime_failure,
    retained_identity,
    start_was_offered,
    terminal_was_offered,
)


def refresh_feedback_identity(run, step):
    rid = run["run_id"]
    return retained_identity(rid, "scheduled", step, f"ff-scheduled-refresh/1/{rid}", "ff-scheduled-refresh/1",
                             stored=run.get("feedback_identity"))


def _refresh_summary(run, jobs_dir, file, *, routing: FeedbackRouting | None = None):
    rid = run["run_id"]
    base = refresh_feedback_identity(run, rid)
    outcome = run["state"]
    rows = [dict(base, check_id="refresh-outcome", expected="completed", actual=outcome,
                 disposition="deviation" if outcome == "partial" else "expected")]
    if terminal_was_offered(rows[0], jobs_dir, routing=routing):
        return True
    usage = run.get("usage", {})
    snapshots = [value for key in ("reading_runs", "acquisition_jobs")
                 for value in usage.get(key, {}).values()]
    if snapshots or outcome == "partial":
        known = (snapshots and all(item.get("cost_state") in {"settled", "known", "not_applicable"}
                                   for item in snapshots) and not usage.get("metadata_usage_incomplete"))
        rows.append(dict(base, check_id="refresh-usage", expected="accounted", actual="known" if known else "unknown",
                         disposition="expected" if known else "unknown"))
    return publish(rows, jobs_dir=jobs_dir, file=file, recoverable=True, context=[_refresh_start_row(base)],
                   execution=run.get("diagnostic_execution"), routing=routing)


def _refresh_start_row(base):
    return dict(base, check_id="action-started", expected="started", actual="started",
                disposition="expected", terminal_check_id="refresh-outcome")


def _refresh_item(run, key, failure, jobs_dir, file, *, routing: FeedbackRouting | None = None):
    base = refresh_feedback_identity(run, f"{run['run_id']}/{key}")
    detail = {"schema_version": "ff-failure-detail/1", **failure}
    reason = failure["reason"]
    row = dict(base, check_id="refresh-item-outcome", expected="completed", actual=reason,
               issue_key=reason, disposition="deviation")
    if reason in RULE_CODES:
        row.update(disposition="expected", refusal_code=reason)
    if terminal_was_offered(row, jobs_dir, detail=detail, routing=routing):
        return True
    return publish([row], jobs_dir=jobs_dir, file=file, detail=detail, recoverable=True,
                   execution=run.get("diagnostic_execution"), routing=routing)


def _retain_refresh_failure(run, *, reason, reference, stage, error=None) -> str | None:
    reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_.-]*", reason) else "owner_failure"
    key = feedback_value_digest([stage, reference, reason])
    failures = run.setdefault("failures", {})
    if key in failures:
        return None
    failures[key] = {
        **cause_details(error, reason=reason), "stage": stage, "reference_hash": feedback_value_digest(reference),
    }
    return key


def publish_refresh_failure(run, *, jobs_dir, reason, reference, stage, error=None):
    key = _retain_refresh_failure(run, reason=reason, reference=reference, stage=stage, error=error)
    if key is not None:
        _offer_failures(run, (key,), jobs_dir)


def _offer_failures(run, keys, jobs_dir):
    for key in keys:
        try:
            _refresh_item(run, key, run["failures"][key], jobs_dir, os.environ.get(OUT_ENV))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            base = refresh_feedback_identity(run, f"{run['run_id']}/{key}")
            record_runtime_failure("feedback-offer-refresh", "schedule_feedback_unavailable", error,
                                   jobs_dir=jobs_dir, base=base, execution=run.get("diagnostic_execution"))


class NativeRefreshFeedback:
    """Offer recorded slot facts through the existing native feedback outbox."""

    def __init__(self, store) -> None:
        self.__store = store

    def retain_failure(self, run, *, reason, reference, stage, error=None):
        return _retain_refresh_failure(run, reason=reason, reference=reference, stage=stage, error=error)

    def offer_failures(self, run, keys):
        _offer_failures(run, keys, self.__store.root.parent)

    def offer_terminal(self, run):
        redeliver_refresh(self.__store, (run,), active_run=run["run_id"])


def redeliver_refresh(
    store, visible=(), *, active_run=None, include_retained=False, routing: FeedbackRouting | None = None,
):
    """Offer original native receipts; this path has no acquisition or reading port."""
    try:
        waiting, runs = store.feedback_receipts(visible, include_retained=include_retained)
        offered = set()
        successful = True
        for rid, run in runs.items():
            file = os.environ.get(OUT_ENV) if rid == active_run else None
            delivered = [_refresh_item(run, key, failure, store.root.parent, file, routing=routing)
                         for key, failure in (run.get("failures") or {}).items()]
            if run.get("state") in {"partial", "completed", "superseded"}:
                delivered.append(_refresh_summary(run, store.root.parent, file, routing=routing))
                if all(delivered) and rid in waiting:
                    offered.add(rid)
            elif include_retained:
                base = refresh_feedback_identity(run, rid)
                start = _refresh_start_row(base)
                if not start_was_offered(start, store.root.parent, routing=routing):
                    delivered.append(publish([start], jobs_dir=store.root.parent,
                                             recoverable=True, routing=routing))
            successful &= all(delivered)
        if offered:
            store.acknowledge_feedback(offered)
        return successful
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        # Directory repair and later cold reads can resume. Diagnostics cannot change the slot.
        record_runtime_failure("feedback-flush-refresh", "schedule_receipt_unreadable", error,
                               jobs_dir=store.root.parent, routing=routing)
        return False
