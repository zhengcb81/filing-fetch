"""Owner receipts for direct requests and their independent feedback delivery."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from filing_fetch.transport.ff_persistence import atomic_write_json, now_iso, owner_io_path
from filing_fetch.transport.ff_runtime_log import caller_coordinates
from filing_fetch.transport.ff_process_tree import pid_is_alive
from filing_fetch.transport.ff_runtime_feedback import (
    FEEDBACK_SOURCE_FILES, FeedbackRouting, identity, observation_directories, publish, start_was_offered, terminal_was_offered,
    source_package_hashes, warn_diagnostic_unavailable,
)


@dataclass(frozen=True)
class Surface:
    prefix: str
    step: str
    terminal_check: str
    sources: tuple[str, ...]
    packages: tuple[str, ...] = ()

    @property
    def schema(self) -> str:
        return self.prefix.removesuffix("/")

    @lru_cache(maxsize=None)
    def fingerprint(self) -> str:
        """Fingerprint the installed implementation that produced a new receipt."""
        digest = hashlib.sha256()
        shared = ("ff_direct_run.py", "ff_run_input.py", "ff_process_transport.py", "ff_owner_paths.py",
                  "ff_company_wiki_connection.py", "ff_configuration.py", *FEEDBACK_SOURCE_FILES)
        try:
            for name in (*self.sources, *shared):
                digest.update(hashlib.sha256(_source_bytes(name)).digest())
            for package_hash in source_package_hashes(_OWNER_SOURCE, self.packages):
                digest.update(package_hash)
        except OSError:
            return self.schema
        return digest.hexdigest()

    def version(self) -> str:
        fingerprint = self.fingerprint()
        return self.schema if fingerprint == self.schema else "sha256-" + fingerprint


STATEMENTS = Surface(
    "ff-statement-run/1/",
    "statements",
    "execution-outcome",
    ("fetch_statements.py", "ff_financial_statements.py", "ff_statement_usecase.py", "ff_statement_feedback.py"),
    packages=("filing_fetch",),
)
SHORT = Surface(
    "ff-short/1/", "short-filing", "request-outcome",
    (
        "ff_short_feedback.py", "transcript_companion.py",
        "transcript_tool_transport.py", "transcript_view_transport.py",
        "ff_et_process.py", "ff_et_configuration.py",
        "ff_deployment_files.py", "transcript_reuse_selection.py",
        "ff_catalog_retry.py", "ff_provider_cause.py", "ff_request_diagnostic_contract.py",
        "ff_source_failure.py", "ff_operation_usage.py",
    ),
    packages=("filing_fetch",),
)
_SURFACES = (STATEMENTS, SHORT)
_OWNER_SOURCE = Path(__file__).resolve().parents[2]
_PACKAGE_SOURCE = _OWNER_SOURCE / "filing_fetch"
_SOURCE_DIRS = ("jobs", "refresh", "statements", "transcripts", "transport")


def _source_bytes(name: str) -> bytes:
    for candidate in (_PACKAGE_SOURCE / name, *(_PACKAGE_SOURCE / domain / name for domain in _SOURCE_DIRS)):
        if candidate.is_file():
            return candidate.read_bytes()
    raise OSError(name)


_OPERATION = re.compile(r"[0-9a-f]{32}")


class DirectRun:
    def __init__(
        self, surface: Surface, *, run_id=None, attempt_id=None, operation_id=None, jobs_dir=None,
        diagnostics=None, labels=None,
    ):
        self._diagnostics = diagnostics
        operation = operation_id or (diagnostics.occurrence if diagnostics else uuid.uuid4().hex)
        self.base = identity(run_id or operation, attempt_id or 1, f"{surface.step}/{operation}",
                             surface.prefix + operation, surface.version(), labels=labels)
        self._jobs_dir = jobs_dir
        self._paths = [_receipt_root(root) / (operation + ".json") for root in observation_directories(jobs_dir)]
        self._record = {
            **self.base, "schema_version": surface.schema, "implementation_version": self.base["version"],
            "pid": os.getpid(), "external_effect": "not_started", "cost_state": "not_applicable", "steps": [],
            "start": _start_row(self.base, surface),
        }
        if diagnostics is not None:
            self._record["diagnostic_execution"] = diagnostics.execution()
        self.mark("started")

    @property
    def start_row(self) -> dict:
        return self._record["start"]

    @property
    def external_effect(self) -> str:
        return self._record["external_effect"]

    @property
    def producer_exit_code(self) -> int | None:
        return self._record.get("producer_exit_code")

    def child_exited(self, exit_code: int, received: bool) -> None:
        self.mark("producer_exited", producer_exit_code=exit_code,
                  external_effect="response_received" if received else self.external_effect)

    def mark(self, phase: str, **facts) -> None:
        self._record.update(facts)
        if "request_sha256" in facts and "diagnostic_execution" in self._record:
            self._record["diagnostic_execution"]["input_ref"] = facts["request_sha256"]
        self._record["steps"].append({"phase": phase, "at": now_iso()})
        last_error = None
        for path in self._paths:
            try:
                atomic_write_json(path, self._record)
                return
            except (OSError, ValueError, TypeError) as exc:
                last_error = exc
        if last_error is not None:
            warn_diagnostic_unavailable(f"direct run {self.base['evidence_ref']}", last_error,
                                        scope=self.base, diagnostics=self._diagnostics)

    def finish(self, *, outcome, effect, cost, rows, start, file=None, detail_for_all=False):
        delivery = {"rows": rows, "start": start, "detail_for_all": detail_for_all}
        self.mark("finished", external_effect=effect, cost_state=cost, outcome=outcome, delivery=delivery)
        _offer(self._record, file=file, jobs_dir=self._jobs_dir, diagnostics=self._diagnostics)


def _offer(record: dict, *, jobs_dir=None, file=None, diagnostics=None) -> None:
    delivery = record["delivery"]
    detail = record["outcome"].get("diagnostic")
    publish(delivery["rows"], file=file, jobs_dir=jobs_dir, context=delivery["start"], detail=detail,
            recoverable=True, detail_for_all=delivery["detail_for_all"],
            diagnostics=diagnostics, execution=record.get("diagnostic_execution"))


def _receipt_root(outbox: Path) -> Path:
    """Owner receipts are siblings of delivery files, so an outbox failure is independent."""
    return outbox.parent / (outbox.name + "-direct-runs")


def _start_row(base: dict, surface: Surface) -> dict:
    identity_fields = ("owner", "run_id", "attempt_id", "step_id", "evidence_ref", "version")
    return {
        **{field: base[field] for field in identity_fields},
        "schema_version": "feedback-observation/1", "check_id": "action-started",
        "expected": "started", "actual": "started", "disposition": "expected",
        "terminal_check_id": surface.terminal_check,
    }


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(owner_io_path(path).read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or not _OPERATION.fullmatch(path.stem):
        return None
    if not any(value.get("schema_version") == surface.schema
               and value.get("evidence_ref") == surface.prefix + path.stem
               and value.get("step_id") == f"{surface.step}/{path.stem}" for surface in _SURFACES):
        return None
    if (value.get("owner") != "filing-fetch" or not isinstance(value.get("steps"), list)
            or type(value.get("pid")) is not int or value["pid"] <= 0
            or value.get("external_effect") not in ("not_started", "possible", "response_received")
            or value.get("cost_state") not in ("not_applicable", "known", "unknown")
            or not all(isinstance(value.get(field), str) for field in ("run_id", "attempt_id"))):
        return None
    result = value.get("outcome")
    if "outcome" in value and (not isinstance(result, dict) or type(result.get("exit_code")) is not int):
        return None
    return value


def supports_reference(reference: object) -> bool:
    return isinstance(reference, str) and any(reference.startswith(surface.prefix) for surface in _SURFACES)


def _original(reference: str, directories: list[Path], observation=None) -> dict | None:
    operation = reference.rsplit("/", 1)[-1]
    if not supports_reference(reference) or not _OPERATION.fullmatch(operation):
        return None
    candidates = [
        candidate for root in directories
        if (candidate := _read(_receipt_root(root) / (operation + ".json")))
        and candidate["evidence_ref"] == reference
        and (observation is None or _bound(candidate, observation))
    ]
    return max(candidates, key=lambda item: len(item["steps"]), default=None)


def _bound(record: dict, observation: dict) -> bool:
    if caller_coordinates(observation.get("run_id"), observation.get("attempt_id")) != caller_coordinates(
        record["run_id"], record["attempt_id"],
    ):
        return False
    if observation.get("step_id") == record["step_id"]:
        return True
    rows = (record.get("delivery") or {}).get("rows", [])
    return any(row.get("parent_step_id") == record["step_id"]
               and row.get("step_id") == observation.get("step_id")
               and row.get("check_id") == observation.get("check_id") for row in rows)


def _view(record: dict | None) -> dict:
    if record is None:
        return {"state": "unknown"}
    result = {key: value for key, value in record.items() if key not in ("pid", "delivery", "start", "diagnostic_execution")}
    result["run_id"], result["attempt_id"] = caller_coordinates(record["run_id"], record["attempt_id"])
    if "outcome" in result:
        state = "done"
    else:
        state = "pending" if pid_is_alive(record["pid"]) else "unknown"
        result["outcome"] = None
        if state == "unknown":
            if result["external_effect"] == "not_started":
                # A failed phase write cannot prove the dead process stayed before dispatch.
                result["external_effect"] = "unknown"
            result["cost_state"] = "unknown"
    return {"state": state, "result": result}


def lookup_direct_run(
    directories: list[Path], *, reference=None, run_id=None, attempt_id=None, surface=None,
) -> dict:
    """A public query can use either the returned reference or the caller's original coordinates."""
    if reference is not None:
        if surface is not None and not reference.startswith(surface.prefix):
            return {"state": "unknown"}
        return _view(_original(reference, directories))
    coordinates = caller_coordinates(run_id, attempt_id)
    records = [record for record in _durable_runs(directories).values()
               if caller_coordinates(record["run_id"], record["attempt_id"]) == coordinates
               and (surface is None or record["schema_version"] == surface.schema)]
    if len(records) > 1:
        return {"state": "ambiguous", "references": sorted(item["evidence_ref"] for item in records)}
    return _view(next(iter(records), None))


def _durable_runs(directories: list[Path]) -> dict[str, dict]:
    records: dict[str, dict] = {}
    for root in directories:
        try:
            candidates = list(owner_io_path(_receipt_root(root)).glob("*.json"))
        except OSError:
            continue
        for path in candidates:
            record = _read(path)
            if record is None:
                continue
            key = record["evidence_ref"]
            if key not in records or len(record["steps"]) > len(records[key]["steps"]):
                records[key] = record
    return records


def reconcile_direct_run(reference: str, directories: list[Path], observation: dict) -> dict:
    original = _original(reference, directories, observation)
    answer = _view(original)
    trace = answer.get("result")
    if answer["state"] == "pending" or not trace:
        return {"state": answer["state"]}
    outcome = trace["outcome"]
    status = "interrupted" if outcome is None else "succeeded" if outcome["exit_code"] == 0 else "failed"
    cost = trace["cost_state"]
    return {"state": "done", "result": {
        "status": "cost_unknown" if cost == "unknown" else "known",
        "job_status": status, "cost_state": cost, "evidence_ref": reference,
        "native_attempt": trace["attempt_id"], "trace": trace,
        "new_provider_requests": 0, "new_downloads": 0, "new_cost_usd": "0.00",
    }}


def flush_direct_observations(jobs_dir: Path | None, *, routing: FeedbackRouting | None = None) -> list[bool]:
    """Publish only recorded owner starts and outcomes. This module has no acquisition port."""
    results = []
    for record in _durable_runs(observation_directories(jobs_dir, routing=routing)).values():
        if isinstance(record.get("delivery"), dict) and isinstance(record.get("outcome"), dict):
            result = _reoffer(record, jobs_dir, routing=routing)
            if result is not None:
                results.append(result)
        else:
            surface = next(item for item in _SURFACES if item.schema == record["schema_version"])
            start = _start_row(record, surface)
            if not start_was_offered(start, jobs_dir, routing=routing) and not terminal_was_offered(
                start, jobs_dir, routing=routing,
            ):
                results.append(publish([start], jobs_dir=jobs_dir, recoverable=True, routing=routing))
    return results


def _reoffer(record: dict, jobs_dir: Path | None, *, routing: FeedbackRouting | None = None) -> bool | None:
    delivery = record["delivery"]
    detail = record["outcome"].get("diagnostic")
    scopes: dict[str, dict] = {}
    for row in delivery["rows"]:
        scopes.setdefault(row["step_id"], row)
    missing = {
        step for step, row in scopes.items()
        if not terminal_was_offered(row, jobs_dir, detail=detail if step == record["step_id"] else None,
                                    routing=routing)
    }
    if not missing:
        return None
    return publish([row for row in delivery["rows"] if row["step_id"] in missing],
                   jobs_dir=jobs_dir, context=delivery["start"],
                   detail=detail if record["step_id"] in missing else None,
                   recoverable=True, detail_for_all=delivery["detail_for_all"],
                   execution=record.get("diagnostic_execution"), routing=routing)
