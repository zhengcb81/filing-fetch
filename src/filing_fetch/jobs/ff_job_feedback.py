"""Optional feedback from the owner of a durable FF attempt."""

import argparse
import json
import os
import re
import sys
import tempfile
from functools import partial
from pathlib import Path

import filing_fetch.jobs.ff_job_observation as ff_job_observation
from filing_fetch.transport.ff_feedback_packets import feedback_value_digest
from filing_fetch.jobs.ff_direct_run import (
    STATEMENTS,
    flush_direct_observations,
    lookup_direct_run,
    reconcile_direct_run,
    supports_reference,
)
from filing_fetch.jobs.ff_job_contracts import FFJobError, project_job_cost, validate_owner_job_id
from filing_fetch.jobs.ff_job_observation import load_observed_job
from filing_fetch.jobs.ff_job_observation import publish_job_observation as publish_job_observation
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.transport.ff_owner_paths import require_owner_path
from filing_fetch.transport.ff_persistence import owner_io_path, read_regular_bytes
from filing_fetch.refresh.ff_refresh_feedback import publish_refresh_failure as publish_refresh_failure
from filing_fetch.refresh.ff_refresh_feedback import redeliver_refresh, refresh_feedback_identity
from filing_fetch.refresh.ff_refresh_store import RefreshStore
from filing_fetch.transport.ff_runtime_feedback import (
    DEFAULT_JOBS_DIR,
    FeedbackRouting,
    OwnerArgumentParser,
    cli_exit,
    feedback_wire,
    observation_directories,
    observed_cli,
    read_cli_failure,
    read_native_diagnostic,
    record_runtime_failure,
)
from filing_fetch.transport.ff_runtime_log import caller_coordinates
from filing_fetch.usecases.scheduled_reconcile import REFRESH_REFERENCE_PREFIX, lookup_refresh_observation


def _write_receipt_once(path: Path, data: bytes) -> bool:
    """Publish a complete owner receipt without replacing a previous decision."""
    path = owner_io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        if os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    except FileExistsError:
        return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _record_report(root: Path, request: dict) -> dict:
    key = request["action_id"]
    payload = request.get("payload")
    if (request.get("schema_version"), request.get("owner"), request.get("kind"), request.get("method")) != (
        "feedback-action/1", "filing-fetch", "report", "submit",
    ):
        raise ValueError("not a filing-fetch report")
    names = ("occurrence_id", "original_occurrence_id", "origin_owner", "issue_ref", "fixed_version", "evidence_ref")
    if (not isinstance(payload, dict) or payload.get("verdict") not in ("verified", "regressed")
            or any(not isinstance(payload.get(name), str) or not payload[name].strip() for name in names)):
        raise ValueError("not a bound consumer replay result")
    scope = [payload["occurrence_id"], "filing-fetch", payload["issue_ref"], payload["fixed_version"], payload["verdict"]]
    if key != feedback_value_digest(["report", "filing-fetch", *scope]) or request.get("request_digest") != feedback_value_digest(
        ["filing-fetch", "report", key, payload],
    ):
        raise ValueError("report identity mismatch")
    path = root / (key + ".json")
    data = (json.dumps(request, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")
    if not _write_receipt_once(path, data) and owner_io_path(path).read_bytes() != data:
        raise ValueError("conflicting report for the same action")
    return {"recorded": True}


def _job_observation(request: dict, *, kind="reconcile", method="lookup") -> dict:
    owner = "filing-fetch"
    if not isinstance(request, dict) or (
        request.get("schema_version"), request.get("owner"), request.get("kind"), request.get("method")
    ) != ("feedback-action/1", owner, kind, method):
        raise ValueError("not a filing-fetch observation action")
    payload = request.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("missing job observation")
    observation = payload.get("observation")
    if not isinstance(observation, dict):
        raise ValueError("missing job observation")
    origin = observation.get("origin_owner", observation.get("owner"))
    scope = [observation.get(key) for key in ("run_id", "attempt_id", "step_id", "check_id")]
    identity = [observation.get("owner"), origin, *scope]
    key, occurrence = request.get("action_id"), payload.get("occurrence_id")
    if (origin != owner or not all(isinstance(part, str) and part.strip() for part in identity)
            or occurrence != feedback_value_digest(identity) or key != feedback_value_digest([kind, owner, occurrence])
            or request.get("request_digest") != feedback_value_digest([owner, kind, key, payload])):
        raise ValueError("job observation identity mismatch")
    return observation


def _lookup_job(args: argparse.Namespace, request: dict, *, observation=None) -> dict:
    if observation is None:
        observation = _job_observation(request)
    reference = observation.get("evidence_ref")
    if not isinstance(reference, str) or not reference.startswith("ff-job/1/"):
        return {"state": "unknown"}
    try:
        job_id = validate_owner_job_id(reference.removeprefix("ff-job/1/"))
        store = JobStore(args.jobs_dir.expanduser().resolve(), initialize=False)
        job = store.load(job_id)
        if job is None or job.get("owner_job_id") != job_id:
            return {"state": "unknown"}
        attempt = job.get("attempts")
        if type(attempt) is not int or attempt <= 0 or observation["step_id"] != f"{job_id}/{attempt}":
            return {"state": "unknown"}
        original = job.get("feedback_identity")
        if isinstance(original, dict) and caller_coordinates(
            observation["run_id"], observation["attempt_id"],
        ) != caller_coordinates(original.get("run_id"), original.get("attempt_id")):
            return {"state": "unknown"}

        lost = store.run_lost(job) is not None or job.get("status") == "unknown"
        if job.get("status") == "running" and not lost:
            return {"state": "pending"}
        if lost or job.get("status_known") is not True or job.get("status") not in ("succeeded", "failed", "cancelled"):
            return {"state": "unknown"}
        cost, state = project_job_cost(job)
    except (FFJobError, OSError):
        return {"state": "unknown"}

    evidence = job.get("spend_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    usage = {key: evidence[key] if type(evidence.get(key)) is bool else None
             for key in ("provider_started", "usage_complete")}
    downloads = evidence.get("download_events")
    usage["download_events"] = downloads if type(downloads) is int and downloads >= 0 else None
    known = state in ("known", "not_applicable")
    return {"state": "done", "result": {
        "status": "known" if known else "cost_unknown", "job_status": job["status"],
        "cost_state": state if known else "unknown", "cost": cost if known else None,
        "evidence_ref": reference, "owner_job_id": job_id, "native_attempt": attempt,
        "execution_count": job.get("execution_count", 0),
        "recorded_usage": usage,
        "new_provider_requests": 0, "new_downloads": 0, "new_cost_usd": "0.00",
    }}


def _scheduled_observation(observation: dict, roots: list[Path]) -> dict:
    return lookup_refresh_observation(
        observation, roots, open_runs=RefreshStore,
        open_jobs=partial(JobStore, initialize=False), identify=refresh_feedback_identity,
    )


def _lookup(args: argparse.Namespace, request: dict) -> dict:
    observation = _job_observation(request)
    reference = observation.get("evidence_ref")
    roots = _owner_roots(args.jobs_dir)
    if isinstance(reference, str) and supports_reference(reference):
        directories = list(dict.fromkeys(path for root in roots for path in observation_directories(root)))
        if args.observations_dir is not None:
            directories = list(dict.fromkeys([args.observations_dir, *directories]))
        return reconcile_direct_run(reference, directories, observation)
    if isinstance(reference, str) and reference.startswith(REFRESH_REFERENCE_PREFIX):
        return _scheduled_observation(observation, roots)
    for root in roots:
        root_args = argparse.Namespace(jobs_dir=root)
        answer = _lookup_job(root_args, request, observation=observation)
        if answer["state"] != "unknown":
            return answer
    return {"state": "unknown"}


def _owner_roots(values):
    roots = [values] if isinstance(values, Path) else values or [DEFAULT_JOBS_DIR]
    return list(dict.fromkeys(root.expanduser().resolve() for root in roots if root is not None))


def _triage_original(args: argparse.Namespace, observation: dict) -> dict | None:
    reference = observation.get("evidence_ref")
    roots = _owner_roots(args.jobs_dir)
    if observation["check_id"] == "execution-outcome":
        directories = [path for root in roots for path in observation_directories(root)]
        if args.observations_dir is not None:
            directories.insert(0, args.observations_dir)
        facts = read_cli_failure(observation, dict.fromkeys(directories))
        if facts is None:
            return None
        missing = ["original_caller", "original_request"]
        if facts["invocation_usage"]["cost_state"] == "unknown":
            missing.append("original_invocation_usage")
        result = {"facts": facts, "missing_evidence": missing}
        if observation["actual"] == "request_error" or "refusal_code" in observation:
            result["gate_review"] = {
                "decision": "needs_evidence",
                "reason": "The original caller and input are absent from the retained diagnostic.",
                "evidence_ref": facts["diagnostic_ref"],
            }
        return result
    if (observation["check_id"] == "refresh-outcome" and observation.get("actual") == "partial"
            and isinstance(reference, str) and reference.startswith(REFRESH_REFERENCE_PREFIX)):
        reply = _scheduled_observation(observation, roots)
        facts = reply.get("result")
        if isinstance(facts, dict):
            missing = ["original_item_failures"]
            if facts["cost_state"] == "unknown":
                missing.append("original_usage")
            names = ("native_status", "job_status", "cost_state", "reason_codes", "counts")
            return {"facts": {name: facts[name] for name in names}, "missing_evidence": missing}
    return None


def _triage_observation(request: dict) -> dict:
    """Only the feedback action DTO belongs in the immutable owner receipt."""
    observation = _job_observation(request, kind="triage", method="submit")
    fields = {"schema_version", "owner", "origin_owner", "run_id", "attempt_id", "step_id", "check_id",
              "expected", "actual", "issue_key", "version", "evidence_ref", "details_ref", "parent_step_id",
              "disposition", "original_occurrence_id", "terminal_check_id", "refusal_code"}
    if (request.keys() != {"schema_version", "owner", "kind", "method", "action_id", "request_digest", "payload"}
            or request["payload"].keys() != {"occurrence_id", "observation"} or observation.keys() - fields
            or any(value is not None and not isinstance(value, str) for value in observation.values())):
        raise ValueError("invalid durable triage action")
    if (observation["owner"] != "filing-fetch" or observation.get("schema_version") != "feedback-observation/1"
            or not observation.get("actual")):
        raise ValueError("not a native filing-fetch outcome")
    return observation


def _triage_name(key: str) -> str:
    return f"triage-{key}.json"


def _read_triage(path: Path) -> dict:
    receipt = json.loads(read_regular_bytes(path))
    request = receipt.get("request") if isinstance(receipt, dict) else None
    if not isinstance(request, dict):
        raise ValueError("not a filing-fetch observation action")
    observation = _triage_observation(request)
    result = receipt.get("result")
    key = request["action_id"]
    if (path.name != _triage_name(key) or not isinstance(result, dict)
            or result.get("decision") != "needs_evidence"
            or result.get("issue_ref") != f"ff-triage/1/{key}"
            or result.get("evidence_ref") != observation.get("evidence_ref")):
        raise ValueError("invalid triage receipt")
    return receipt


def _record_triage(args: argparse.Namespace, request: dict) -> dict | None:
    observation = _triage_observation(request)
    key = request["action_id"]
    path = args.reports_dir / _triage_name(key)
    try:
        existing = _read_triage(path)
    except FileNotFoundError:
        facts = _triage_original(args, observation)
        if facts is None:
            return None
        result = {
            "decision": "needs_evidence", "issue_ref": f"ff-triage/1/{key}",
            "evidence_ref": observation["evidence_ref"], **facts,
        }
        receipt = {"request": request, "result": result}
        content = (json.dumps(receipt, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")
        if _write_receipt_once(path, content):
            return result
        existing = _read_triage(path)
    if existing["request"] != request:
        raise ValueError("conflicting triage for the same action")
    return existing["result"]


def _flush_observations(roots, observations_dir=None):
    jobs, direct, slots = [], [], []
    # Each auxiliary installation keeps its own native queue. The primary
    # owner can use its configured override for this invocation.
    primary = (FeedbackRouting.from_process() if observations_dir is None
               else FeedbackRouting(observations_dir.expanduser().resolve()))
    native = FeedbackRouting()
    if not roots:
        direct.extend(flush_direct_observations(None, routing=primary))
    for position, root in enumerate(roots):
        routing = primary if position == 0 else native
        jobs.extend(ff_job_observation.flush_job_observations(JobStore(root, initialize=False), routing=routing))
        direct.extend(flush_direct_observations(root, routing=routing))
        slots.append(redeliver_refresh(RefreshStore(root), include_retained=True, routing=routing))
    deferred = jobs.count(False) + direct.count(False) + slots.count(False)
    return {
        "schema_version": "ff-observation-flush/1", "status": "partial" if deferred else "ok",
        "job_offers": jobs.count(True), "direct_offers": direct.count(True), "deferred": deferred,
    }


@observed_cli("feedback", local_only=True)
def main(argv: list[str] | None = None, *, diagnostics) -> int:
    parser = OwnerArgumentParser(description="Filing-fetch owner feedback receipts")
    parser.add_argument("--reports-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    diagnostic = sub.add_parser("get-diagnostic", help="read the original sanitized exception and source identity")
    diagnostic.add_argument("reference")
    diagnostic.add_argument("--observations-dir", type=Path)
    diagnostic.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS_DIR)
    for command in ("get-statement-run", "get-direct-run"):
        reader = sub.add_parser(command, help="cold-read the original run or attempt")
        reader.add_argument("reference", nargs="?")
        reader.add_argument("--run-id")
        reader.add_argument("--attempt-id")
        reader.add_argument("--observations-dir", type=Path)
        reader.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS_DIR)
    reoffer = sub.add_parser("reoffer-job", help="repair and offer the original durable job observation")
    reoffer.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS_DIR)
    reoffer.add_argument("--owner-job-id", required=True)
    flush = sub.add_parser("flush-observations", help="reoffer observations from existing owner receipts only")
    flush.add_argument("--jobs-dir", type=Path, action="append", help="owner state root, repeat as needed")
    flush.add_argument("--observations-dir", type=Path, help="custom observation directory for the primary root")
    sub.add_parser("report")
    sub.add_parser("get-report").add_argument("action_id")
    triage = sub.add_parser("triage", help="record a scoped decision from retained owner evidence")
    triage.add_argument("--jobs-dir", type=Path, action="append", required=True)
    triage.add_argument("--observations-dir", type=Path, help="custom observation directory for the primary root")
    sub.add_parser("get-triage", help="cold-read an original triage action").add_argument("action_id")
    lookup = sub.add_parser("reconcile", help="query the original job or scheduled slot without reacquisition")
    lookup.add_argument("--jobs-dir", type=Path, action="append", required=True)
    lookup.add_argument("--observations-dir", type=Path, help="custom observation directory for the primary root")
    lookup.add_argument("--config", type=Path, help="accepted for legacy deployments; lookup reads receipts only")
    lookup.add_argument("--timeout-seconds", type=float, help="accepted for legacy deployments")
    args = parser.parse_args(argv)
    def _emit_json(payload: object, *, ensure_ascii: bool = True) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=ensure_ascii) + "\n")

    if args.command == "flush-observations":
        try:
            reply = _flush_observations(_owner_roots(args.jobs_dir), args.observations_dir)
        except (OSError, ValueError, RecursionError) as error:
            record_runtime_failure("feedback-flush", "observation_flush_failed", error, diagnostics=diagnostics)
            _emit_json({"error": type(error).__name__})
            return 1
        _emit_json(reply, ensure_ascii=True)
        return int(reply["status"] != "ok")
    if args.command == "reoffer-job":
        args.jobs_dir = require_owner_path(parser, args.jobs_dir, "--jobs-dir")
        try:
            job_id = validate_owner_job_id(args.owner_job_id)
            store = JobStore(args.jobs_dir.expanduser().resolve(), initialize=False)
            load_observed_job(store, job_id, recover_terminal=True)
        except (FFJobError, OSError) as error:
            record_runtime_failure("feedback-reoffer-job", "job_reoffer_failed", error, jobs_dir=args.jobs_dir,
                                   diagnostics=diagnostics)
            _emit_json({"error": type(error).__name__})
            return 1
        _emit_json({"owner_job_id": job_id})
        return 0
    if args.command in {"get-statement-run", "get-direct-run", "get-diagnostic"}:
        directories = observation_directories(args.jobs_dir)
        if args.observations_dir is not None:
            directories = list(dict.fromkeys([args.observations_dir, *directories]))
    if args.command in {"get-statement-run", "get-direct-run"}:
        if (args.reference is None and not (args.run_id and args.attempt_id)
                or args.reference is not None and (args.run_id is not None or args.attempt_id is not None)):
            parser.error("supply the original reference or both --run-id and --attempt-id")
        value = lookup_direct_run(
            directories, reference=args.reference, run_id=args.run_id, attempt_id=args.attempt_id,
            surface=STATEMENTS if args.command == "get-statement-run" else None,
        )
        _emit_json(value, ensure_ascii=True)
        return 0
    if args.command == "get-diagnostic":
        match = re.fullmatch(r"ff-diagnostic/1/(feedback-[a-f0-9]{32})", args.reference)
        if not match:
            parser.error("invalid diagnostic reference")
        value, diagnostic_error = read_native_diagnostic(match[1], directories)
        if value is not None:
            _emit_json(feedback_wire(value), ensure_ascii=True)
            return 0
        if diagnostic_error is not None:
            record_runtime_failure("feedback-get-diagnostic", "diagnostic_unreadable", diagnostic_error, jobs_dir=args.jobs_dir,
                                   diagnostics=diagnostics)
        _emit_json({"status": "unavailable"})
        return 1
    if args.command == "reconcile":
        try:
            reply = _lookup(args, json.load(sys.stdin))
        except (OSError, ValueError, RecursionError) as error:
            record_runtime_failure("feedback-reconcile", "reconcile_failed", error, jobs_dir=args.jobs_dir[0],
                                   diagnostics=diagnostics)
            _emit_json({"error": type(error).__name__})
            return 1
        _emit_json(reply, ensure_ascii=True)
        return 0
    if args.reports_dir is None:
        parser.error("--reports-dir is required for feedback receipts")
    if args.command in {"report", "triage"}:
        try:
            request = json.load(sys.stdin)
        except (OSError, ValueError, RecursionError) as error:
            record_runtime_failure(f"feedback-{args.command}", f"invalid_{args.command}_request", error,
                                   diagnostics=diagnostics)
            if args.command == "report":
                raise
            _emit_json({"error": type(error).__name__})
            return 1
        key = request.get("action_id") if isinstance(request, dict) else None
    else:
        key = args.action_id
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
        parser.error("invalid feedback action id")
    try:
        if args.command == "triage":
            result = _record_triage(args, request)
            if result is None:
                _emit_json({"error": "original_evidence_unavailable"})
                return 1
            value = {"result": result}
        elif args.command == "get-triage":
            value = {"receipt": _read_triage(args.reports_dir / _triage_name(key))}
        elif args.command == "report":
            value = {"result": _record_report(args.reports_dir, request)}
        else:
            path = owner_io_path(args.reports_dir / (key + ".json"))
            value = {"report": json.loads(path.read_bytes())}
    except (OSError, ValueError, RecursionError) as error:
        if args.command not in {"get-report", "get-triage"} or not isinstance(error, FileNotFoundError):
            reason = "triage_io_failed" if args.command.endswith("triage") else "report_io_failed"
            record_runtime_failure("feedback-" + args.command, reason, error, diagnostics=diagnostics)
        _emit_json({"error": type(error).__name__})
        return 1
    _emit_json(value, ensure_ascii=True)
    return 0


def console_main() -> int:
    return cli_exit(main)


if __name__ == "__main__":
    raise SystemExit(console_main())
