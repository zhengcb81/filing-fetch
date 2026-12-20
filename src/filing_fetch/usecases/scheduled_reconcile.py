"""Read scheduled slot evidence and usage without dispatching work."""

import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Protocol

from filing_fetch.jobs.ff_job_contracts import FFJobError, project_job_cost
from filing_fetch.refresh.ff_refresh_store import COUNTS, RefreshStateError
from filing_fetch.transport.ff_runtime_log import caller_coordinates, safe_identity


class _RefreshHistory(Protocol):
    def receipt(self, run_id: str) -> dict | None: ...
    def current(self, run_id: str) -> dict | None: ...


class _AcquisitionHistory(Protocol):
    def load(self, owner_id: str, /) -> dict | None: ...
    def iter_job_ids(self) -> Iterable[str]: ...


REFRESH_REFERENCE_PREFIX = "ff-scheduled-refresh/1/"
_SLOT_RUN = re.compile(r"sr-\d{8}T\d{6}Z-[0-9a-f]{10}")
_FINISHED_REFRESH = {"partial", "completed", "superseded"}
_ACCOUNTED = {"settled", "known", "not_applicable"}


def _slot_binding(run: dict, observation: dict, identify: Callable[[dict, str], dict]) -> str | None:
    """Return "" for the slot, a recorded failure key for one sub-item, or None for any other original."""
    original = identify(run, run["run_id"])
    if caller_coordinates(observation["run_id"], observation["attempt_id"]) != caller_coordinates(
        original["run_id"], original["attempt_id"],
    ):
        return None
    step = observation["step_id"]
    if step == run["run_id"]:
        return ""
    item = step.removeprefix(run["run_id"] + "/")
    return item if item != step and item and "/" not in item else None


def _is_slot_retry_key(idem: object, run_id: str, owner_id: str) -> bool:
    base = f"{run_id}-retry-{owner_id}"
    return isinstance(idem, str) and (idem == base or idem.startswith(base + "-"))


def _dispatched_job(store, owner_id: object, run_id: str) -> tuple[str, dict] | None:
    """Bind one recorded acquisition job to a scheduled dispatch of this slot."""
    if not isinstance(owner_id, str):
        return None
    try:
        job = store.load(owner_id)
    except (FFJobError, OSError):
        return None
    if not isinstance(job, dict) or job.get("owner_job_id") != owner_id:
        return None
    actions, command = job.get("actions"), job.get("command_id")
    if command == run_id:
        dispatched = "original"
    elif isinstance(actions, list) and any(
        isinstance(action, dict) and action.get("action") == "retry"
        and _is_slot_retry_key(action.get("idempotency_key"), run_id, owner_id) for action in actions
    ):
        dispatched = "retry"
    elif isinstance(command, str) and _SLOT_RUN.fullmatch(command):
        # Another slot's job reused as-is; its cost was accounted at that slot and is only read here.
        dispatched = "reused"
    else:
        return None
    return dispatched, job


def _refresh_usage(run: dict, store: _AcquisitionHistory) -> tuple[bool, list[dict]]:
    """Account a slot from the sub-calls it recorded itself; one unknown or unbound call keeps it unknown."""
    usage = run.get("usage")
    if not isinstance(usage, dict):
        return False, []
    items: list[dict] = []
    known = True
    for group in ("acquisition_jobs", "reading_runs"):
        snapshots = usage.get(group, {})
        if not isinstance(snapshots, dict):
            return False, items
        for owner_id, snapshot in snapshots.items():
            recorded = snapshot.get("cost_state") if isinstance(snapshot, dict) else None
            item: dict = {"kind": group[:-1], "id": owner_id,
                    "cost_state": recorded if recorded in _ACCOUNTED else "unknown"}
            if group == "acquisition_jobs":
                bound = _dispatched_job(store, owner_id, run["run_id"])
                item["dispatch"] = "unbound" if bound is None else bound[0]
                if bound is None:
                    item["cost_state"] = None
                else:
                    job = bound[1]
                    evidence = job.get("spend_evidence")
                    evidence = evidence if isinstance(evidence, dict) else {}
                    status = job.get("status")
                    item["job_status"] = status if job.get("status_known") is True and isinstance(status, str) else "unknown"
                    item["recorded_usage"] = {key: evidence[key] if type(evidence.get(key)) is bool else None
                                              for key in ("provider_started", "usage_complete")}
                    downloads = evidence.get("download_events")
                    item["recorded_usage"]["download_events"] = (
                        downloads if type(downloads) is int and downloads >= 0 else None)
                    if item["cost_state"] != "unknown":
                        # Native job rules decide; a zero copied into the slot cannot settle a later unknown.
                        try:
                            native = project_job_cost(job)[1]
                        except FFJobError:
                            native = None
                        item["cost_state"] = native if native in ("known", "not_applicable") else "unknown"
            known &= item["cost_state"] in _ACCOUNTED
            items.append(item)
    # A job dispatched by this very slot but missing from its usage is an unaccounted sub-item.
    # The reverse check is bound by the original run identity, never by date or company.
    listed = usage.get("acquisition_jobs")
    listed = set(listed) if isinstance(listed, dict) else set()
    indexed_lookup = getattr(store, "iter_job_ids_for_run", None)
    indexed_ids = indexed_lookup(run["run_id"]) if callable(indexed_lookup) else None
    candidate_ids = indexed_ids if indexed_ids is not None else store.iter_job_ids()
    for job_id in candidate_ids:
        if job_id in listed:
            continue
        candidate = store.load(job_id)
        if not isinstance(candidate, dict) or candidate.get("owner_job_id") != job_id:
            continue
        actions = candidate.get("actions")
        attached = candidate.get("command_id") == run["run_id"] or (
            isinstance(actions, list) and any(
                isinstance(action, dict) and action.get("action") == "retry"
                and _is_slot_retry_key(action.get("idempotency_key"), run["run_id"], job_id)
                for action in actions
            )
        )
        if attached:
            items.append({"kind": "acquisition_job", "id": job_id, "dispatch": "unlisted", "cost_state": None})
            known = False
    # The same native rule as the offered refresh-usage row, plus every dispatched call accounted.
    if not items or usage.get("metadata_usage_incomplete"):
        known = False
    return known, items


def _refresh_outcome(run: dict, counts: dict, failures: dict, item: str) -> str | None:
    """Native ``partial`` has no cross-repository value: report the proven end of the asked sub-item."""
    if item:
        failure = failures.get(item)
        reason = failure.get("reason") if isinstance(failure, dict) else None
        return "failed" if isinstance(reason, str) and reason else None
    if counts["pending"] or run.get("active_action") is not None:
        # A sub-item was never settled; the slot's zero elsewhere cannot stand in for it.
        return "unconfirmed"
    if run["state"] == "superseded":
        return "cancelled"
    if run["state"] == "completed":
        return "failed" if counts["failed"] or failures else "succeeded"
    return "failed" if counts["failed"] or failures else "unconfirmed"


def _lookup_in_root(
    root: Path,
    run_id: str,
    observation: dict,
    open_runs: Callable[[Path], _RefreshHistory],
    open_jobs: Callable[[Path], _AcquisitionHistory],
    identify: Callable[[dict, str], dict],
) -> dict:
    try:
        store = open_runs(root)
        run = store.receipt(run_id)
        if run is None:
            current = store.current(run_id)
            if current is not None and _slot_binding(current, observation, identify) is not None:
                return {"state": "pending"}
            return {"state": "unknown"}
        item = _slot_binding(run, observation, identify)
        raw_counts = run.get("counts")
        failures = run.get("failures")
        failures = failures if isinstance(failures, dict) else {}
        if (item is None or run.get("state") not in _FINISHED_REFRESH or not isinstance(raw_counts, dict)
                or any(type(raw_counts.get(name)) is not int or raw_counts[name] < 0 for name in COUNTS)):
            return {"state": "unknown"}
        counts = {name: raw_counts[name] for name in COUNTS}
        known, items = _refresh_usage(run, open_jobs(root))
        outcome = _refresh_outcome(run, counts, failures, item)
        if outcome is None:
            return {"state": "unknown"}
        known &= counts["pending"] == 0
        codes = run.get("reason_codes")
        result = {
            "status": "known" if known else "cost_unknown", "job_status": outcome,
            "cost_state": ("not_applicable" if all(row["cost_state"] == "not_applicable" for row in items)
                           else "known") if known else "unknown",
            "evidence_ref": observation["evidence_ref"], "native_attempt": safe_identity(observation["attempt_id"]),
            "native_status": run["state"], "counts": counts, "items": items,
            "reason_codes": [code for code in codes if isinstance(code, str)] if isinstance(codes, list) else [],
        }
        if item:
            stage = failures[item].get("stage")
            result["item"] = {"key": item, "reason": failures[item]["reason"],
                              "stage": stage if isinstance(stage, str) else None}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, FFJobError, RefreshStateError):
        # An unreadable original stays unknown; nothing here repairs it or starts work.
        return {"state": "unknown"}
    return {"state": "done", "result": result}

def lookup_refresh_observation(
    observation: dict,
    roots: Iterable[Path],
    *,
    open_runs: Callable[[Path], _RefreshHistory],
    open_jobs: Callable[[Path], _AcquisitionHistory],
    identify: Callable[[dict, str], dict],
) -> dict:
    """Prefer the exact terminal receipt over an active copy of the same slot."""
    reference = observation["evidence_ref"]
    if not isinstance(reference, str) or not reference.startswith(REFRESH_REFERENCE_PREFIX):
        return {"state": "unknown"}
    run_id = reference.removeprefix(REFRESH_REFERENCE_PREFIX)
    if not _SLOT_RUN.fullmatch(run_id):
        return {"state": "unknown"}

    observed = observation.get("actual")
    native_status = (
        observed
        if observation.get("check_id") == "refresh-outcome"
        and isinstance(observed, str)
        and observed in _FINISHED_REFRESH
        else None
    )
    pending = False
    for root in roots:
        result = _lookup_in_root(root, run_id, observation, open_runs, open_jobs, identify)
        if result["state"] == "done" and (
            native_status is None or result["result"]["native_status"] == native_status
        ):
            return result
        pending |= result["state"] == "pending"
    return {"state": "pending" if pending else "unknown"}
