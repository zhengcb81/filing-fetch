"""Durable on-disk job store for the ff-job/1 façade.

Layout under ``--jobs-dir`` (default ``<skill_root>/.ff_jobs``):

    jobs/<owner_job_id>.json        full durable record (atomic replace + fsync)
    index/idem/<sha256(key)>.json   idempotency pointer {"owner_job_id", "request_hash"}
    index/idem/.submit.lock         OS lock for submission publication
    locks/<owner_job_id>.lock       OS lock for job mutation
    logs/<owner_job_id>.log         optional rotating runner diagnostics

Cross-process discipline:

- Reads never block: every read is a single atomic file read.
- Mutations hold the per-job OS lock. A process exit releases its lock
  without deleting the stable lock file or a new owner's claim.
- Cancel is a queued-only state transition under the same lock (the engine is
  one bounded subprocess call with no interruption point); no separate flag
  protocol exists.
- ``status=running`` is written atomically together with ``owner_pid`` and
  ``run_deadline_at``; any reader that finds a running job whose pid is dead
  or whose deadline plus a grace has passed flips it to ``unknown`` /
  ``status_known=false`` (G-m8-FF-04). No terminal state is ever invented.

PID liveness diagnoses interrupted records. The file lock protects writes
even when pid reuse or stale metadata obscures that observation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
import uuid
import warnings
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from filing_fetch.jobs.ff_job_contracts import (
    FFJobError,
    FF_JOB_SCHEMA_VERSION,
    RECOVERY_CAPABILITY,
    RUN_STALENESS_GRACE_SECONDS,
    job_intent,
    job_spend_intent,
    validate_idempotency_key,
    validate_owner_job_id,
)
from filing_fetch.transport.ff_process_tree import pid_is_alive
from filing_fetch.transport.ff_persistence import (
    FileLock as _JobLock,
    LockBusy,
    acquire_file_lock,
    atomic_write_json as _atomic_write_json,
    now_iso as now_iso,
    owner_io_path,
)

from filing_fetch.transport.ff_runtime_log import append_locked_log


_LOGGER = logging.getLogger("filing_fetch.job_store")
_MAX_EVENTS = 50
# Bound contention for the short owner-local submission transaction.
_IDEM_BUSY_TIMEOUT_SECONDS = 5.0
_JOB_INDEX_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS job_index (
    run_id TEXT NOT NULL,
    owner_job_id TEXT NOT NULL,
    dispatch_kind TEXT NOT NULL,
    PRIMARY KEY (run_id, owner_job_id, dispatch_kind)
);
CREATE INDEX IF NOT EXISTS idx_job_index_run_id ON job_index (run_id);
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _sqlite_ro_uri(path: Path) -> str:
    plain = str(path)
    if plain.startswith("\\\\?\\UNC\\"):
        plain = "\\\\" + plain[8:]
    elif plain.startswith("\\\\?\\"):
        plain = plain[4:]
    return Path(plain).resolve().as_uri() + "?mode=ro"


def _index_rows_for_record(record: dict) -> list[tuple[str, str, str]]:
    owner_job_id = record.get("owner_job_id")
    if not isinstance(owner_job_id, str) or not owner_job_id:
        return []
    rows: list[tuple[str, str, str]] = []
    command_id = record.get("command_id")
    if isinstance(command_id, str) and command_id:
        rows.append((command_id, owner_job_id, "command"))
    actions = record.get("actions")
    if isinstance(actions, list):
        marker = f"-retry-{owner_job_id}"
        for action in actions:
            if not isinstance(action, dict) or action.get("action") != "retry":
                continue
            idem = action.get("idempotency_key")
            if not isinstance(idem, str):
                continue
            if idem.endswith(marker):
                run_id = idem[:-len(marker)]
            else:
                pos = idem.find(marker + "-")
                run_id = idem[:pos] if pos > 0 else ""
            if run_id:
                rows.append((run_id, owner_job_id, "retry"))
    return rows


def _acquire_file_lock(path: Path, timeout_seconds: float, busy: str) -> "_JobLock":
    try:
        return acquire_file_lock(path, timeout_seconds)
    except LockBusy as exc:
        raise FFJobError(busy, code="request_error") from exc


def _canonical_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_json(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


class JobStore:
    """All durable job state access; the only module that touches job files."""

    def __init__(self, jobs_dir: Path, *, initialize: bool = True) -> None:
        self.jobs_dir = jobs_dir
        storage = owner_io_path(jobs_dir)
        self.jobs = storage / "jobs"
        self.idem_index = storage / "index" / "idem"
        self.job_index_db = storage / "index" / "job_index.sqlite3"
        self.locks = storage / "locks"
        self.logs_dir = storage / "logs"
        if initialize:
            for directory in (self.jobs, self.idem_index, self.locks):
                directory.mkdir(parents=True, exist_ok=True)

    # -- paths --------------------------------------------------------------

    def _job_path(self, owner_job_id: str) -> Path:
        return self.jobs / f"{validate_owner_job_id(owner_job_id)}.json"

    def _lock_path(self, owner_job_id: str) -> Path:
        return self.locks / f"{validate_owner_job_id(owner_job_id)}.lock"

    def _log_path(self, owner_job_id: str) -> Path:
        return self.logs_dir / f"{validate_owner_job_id(owner_job_id)}.log"

    def _idem_path(self, idempotency_key: str) -> Path:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return self.idem_index / f"{digest}.json"

    # -- creation / reads ---------------------------------------------------

    def create_job(self, body: dict, *, command_id: str) -> tuple[dict, bool]:
        """Persist one submission. Same idempotency_key + same canonical
        request returns the existing job untouched (``replayed=True``); the
        same key with a different request is a named conflict, never a
        silent second acquisition (G-m8-FF-03).

        Hold the submission lock until the pointer and complete job are
        published. A later submit can repair a pointer left by a dead writer.
        """
        request_hash = _canonical_hash({"kind": body["kind"], "request": body["request"]})
        key = body["idempotency_key"]
        pointer_path = self._idem_path(key)
        with _acquire_file_lock(self.idem_index / ".submit.lock", _IDEM_BUSY_TIMEOUT_SECONDS,
                                "job submission is busy; retry the submission"):
            existing = self._idempotency_lookup(key, request_hash)
            if existing is not None:
                return existing, True
            owner_job_id = f"ffjob-{uuid.uuid4().hex[:12]}"
            created = now_iso()
            record = {
                "schema_version": FF_JOB_SCHEMA_VERSION,
                "owner_job_id": owner_job_id,
                "command_id": command_id,
                "kind": body["kind"],
                "idempotency_key": body["idempotency_key"],
                "request_hash": request_hash,
                "request": body["request"],
                "intent": job_intent(body["kind"], body["request"]),
                "status": "queued",
                "status_known": True,
                "created_at": created,
                "updated_at": created,
                "started_at": None,
                "run_deadline_at": None,
                "owner_pid": None,
                "heartbeat_at": None,
                "attempts": 0,
                "execution_count": 0,
                "cancel_requested": False,
                "provider_phase_reached": False,
                "spend_evidence": {
                    "provider_started": None,
                    "usage_complete": None,
                    "download_events": None,
                },
                "error": None,
                "cost": None,
                "cost_state": "not_applicable",
                "result": None,
                "recovery_capability": RECOVERY_CAPABILITY,
                "actions": [],
                "events": [{"at": created, "event": "submitted"}],
            }
            _atomic_write_json(
                pointer_path, {"owner_job_id": owner_job_id, "request_hash": request_hash},
            )
            _atomic_write_json(self._job_path(owner_job_id), record)
            self._update_job_index(record)
            return record, False

    def find_submission(self, key: str) -> dict | None:
        """Return an existing owner job for this key without taking the lock.

        FF-G07: this is a read. Every write publishes by atomic replace, so a
        reader observes either the previous complete file or the new complete
        file — never a partial one. Taking the exclusive submission lock here
        made a read-only lookup contend with (and fail against) an unrelated
        submitter, without buying any consistency.
        """
        validate_idempotency_key(key)
        pointer = _read_json(self._idem_path(key))
        job_id = pointer.get("owner_job_id") if isinstance(pointer, dict) else None
        if isinstance(job_id, str):
            prior = self._bound_record(job_id)
            if prior is not None and prior.get("idempotency_key") == key:
                return prior
        # A missing or damaged pointer is repaired by the next submit; the
        # lookup itself answers from the records and writes nothing.
        return self._scan_for_key(key)

    def _bound_record(self, job_id: str) -> dict | None:
        """Read the record the index binds to one key, refusing to guess.

        FF-G07 distinguishes two different unreadable files. A record the index
        names for *this* key is unknown prior spend: minting a second job would
        re-dispatch a paid attempt, so it stays a named refusal until the
        caller reconciles or restores that record. Only records that belong to
        other keys are quarantined and skipped.
        """
        try:
            path = self._job_path(job_id)
        except FFJobError:
            path = None
        record = None
        if path is not None:
            try:
                record = self.load(job_id)
            except FFJobError:
                record = None
        if record is None and path is not None and path.exists():
            raise FFJobError(
                "the job bound to this idempotency_key is unreadable; "
                "restore or move that record before resubmitting",
                code="request_error",
            )
        return record

    def _idempotency_lookup(self, key: str, request_hash: str | None) -> dict | None:
        """Read or repair a key under the submission lock."""
        pointer_path = self._idem_path(key)
        pointer = _read_json(pointer_path)
        if pointer is None and not pointer_path.exists():
            return None
        job_id = pointer.get("owner_job_id") if pointer else None
        prior = self._bound_record(job_id) if isinstance(job_id, str) else None
        if prior is None or prior.get("idempotency_key") != key:
            prior = self._scan_for_key(key)
            if prior is not None:
                _atomic_write_json(pointer_path, {
                    "owner_job_id": prior["owner_job_id"], "request_hash": prior["request_hash"],
                })
        if prior is not None and request_hash is not None and prior.get("request_hash") != request_hash:
            raise FFJobError(
                "idempotency_key already bound to a different request", code="request_error",
            )
        return prior

    def _scan_for_key(self, key: str) -> dict | None:
        """Find the one stored job that owns ``key`` in its records.

        FF-G07: a single unreadable historical ``ffjob-*.json`` is quarantined
        with a warning and skipped. One damaged old file must never make every
        unrelated submission look unreadable, so the scan reports and goes on;
        a key's own unreadable record is refused by ``_bound_record`` instead,
        and genuinely contradictory ownership of one key stays an error.
        """
        match = None
        for job_id in self.iter_job_ids():
            try:
                job = self.load(job_id)
            except FFJobError:
                # A mis-named historical file is one more unreadable record.
                job = None
            if job is None:
                self._quarantine(job_id)
                continue
            if job.get("idempotency_key") == key:
                if match is not None:
                    raise FFJobError(
                        "idempotency_key already has multiple stored jobs", code="request_error",
                    )
                match = job
        return match

    def _quarantine(self, owner_job_id: str) -> None:
        """Report one unreadable job record without letting it block the store."""
        warnings.warn(
            f"quarantined unreadable job record {owner_job_id}: "
            "the file is skipped and left untouched",
            RuntimeWarning,
        )

    def load(self, owner_job_id: str) -> dict | None:
        return _read_json(self._job_path(owner_job_id))

    def iter_job_ids(self) -> Iterator[str]:
        for path in sorted(self.jobs.glob("ffjob-*.json")):
            yield path.stem

    def _jobs_dir_mtime_ns(self) -> int | None:
        try:
            return self.jobs.stat().st_mtime_ns
        except OSError:
            return None

    def _update_job_index(self, record: dict) -> None:
        """Maintain the WAL SQLite job_index keyed by command_id / retry run_id."""
        try:
            self.job_index_db.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.job_index_db), timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.executescript(_JOB_INDEX_SCHEMA_SQL)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    backfilled = conn.execute(
                        "SELECT value FROM index_meta WHERE key = 'backfilled'"
                    ).fetchone()
                    if backfilled is None or backfilled[0] != "1":
                        for job_id in self.iter_job_ids():
                            existing = _read_json(self.jobs / f"{job_id}.json")
                            if isinstance(existing, dict) and existing.get("owner_job_id") == job_id:
                                existing_rows = _index_rows_for_record(existing)
                                if existing_rows:
                                    conn.executemany(
                                        "INSERT OR IGNORE INTO job_index (run_id, owner_job_id, dispatch_kind) "
                                        "VALUES (?, ?, ?)",
                                        existing_rows,
                                    )
                        conn.execute(
                            "INSERT INTO index_meta (key, value) VALUES ('backfilled', '1') "
                            "ON CONFLICT(key) DO UPDATE SET value = '1'"
                        )
                    rows = _index_rows_for_record(record)
                    if rows:
                        conn.executemany(
                            "INSERT OR IGNORE INTO job_index (run_id, owner_job_id, dispatch_kind) "
                            "VALUES (?, ?, ?)",
                            rows,
                        )
                    mtime_ns = self._jobs_dir_mtime_ns()
                    if mtime_ns is not None:
                        conn.execute(
                            "INSERT INTO index_meta (key, value) VALUES ('jobs_dir_mtime_ns', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = CASE "
                            "WHEN CAST(excluded.value AS INTEGER) > CAST(index_meta.value AS INTEGER) "
                            "THEN excluded.value ELSE index_meta.value END",
                            (str(mtime_ns),),
                        )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            _LOGGER.debug("job_index update skipped: %s", type(exc).__name__)

    def iter_job_ids_for_run(self, run_id: str) -> list[str] | None:
        """O(1) indexed lookup of job IDs attached to one run_id, or None to fall back."""
        if not isinstance(run_id, str) or not run_id or not self.job_index_db.exists():
            return None
        try:
            try:
                conn = sqlite3.connect(str(self.job_index_db), timeout=5.0, isolation_level=None)
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.OperationalError:
                conn = sqlite3.connect(
                    _sqlite_ro_uri(self.job_index_db), uri=True, timeout=5.0, isolation_level=None,
                )
                conn.execute("PRAGMA busy_timeout=5000")
            try:
                meta = dict(conn.execute("SELECT key, value FROM index_meta").fetchall())
                if meta.get("backfilled") != "1":
                    return None
                current_mtime = self._jobs_dir_mtime_ns()
                stored_mtime = meta.get("jobs_dir_mtime_ns")
                if current_mtime is not None and stored_mtime != str(current_mtime):
                    return None
                rows = conn.execute(
                    "SELECT DISTINCT owner_job_id FROM job_index WHERE run_id = ? ORDER BY owner_job_id",
                    (run_id,),
                ).fetchall()
                return [row[0] for row in rows]
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return None

    # -- liveness (G-m8-FF-04) ----------------------------------------------

    def run_lost(self, record: dict, *, now: float | None = None) -> str | None:
        """Return why a running job must be reported unknown, or None.

        The rule is declared, never inferred: the owning pid is dead, or the
        runner's own declared deadline plus the grace has passed. A live,
        within-budget runner stays ``running`` — the bounded engine finishes
        or times out on its own.
        """
        if record.get("status") != "running":
            return None
        pid = record.get("owner_pid")
        now_monotonic_basis = now if now is not None else time.time()
        deadline = record.get("run_deadline_at")
        expired = isinstance(deadline, str) and self._past(deadline, now_monotonic_basis)
        if not isinstance(pid, int) or not pid_is_alive(pid):
            return "owner_pid_dead"
        if expired:
            return "run_deadline_exceeded"
        return None

    @staticmethod
    def _past(iso_deadline: str, now: float) -> bool:
        try:
            moment = datetime.fromisoformat(iso_deadline.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return True
        return now > moment + RUN_STALENESS_GRACE_SECONDS

    def _unknown_view(self, record: dict, reason: str) -> dict:
        updated = dict(record)
        updated["status"] = "unknown"
        updated["status_known"] = False
        updated["error"] = {
            "code": "run_lost",
            "message": f"the owning run process was lost ({reason}); reconcile to re-check owner state",
            "owner": "filing-fetch",
            "retryable": False,
            "next_actions": ["reconcile"],
            "correlation_id": record.get("owner_job_id", ""),
        }
        # Liveness checks do not supply a traceback. Retain the native
        # liveness result observed by recovery on this original attempt.
        updated["failure_detail"] = {
            "schema_version": "ff-failure-detail/1",
            "reason": "run_lost",
            "process_loss": reason,
            "causes": [],
        }
        updated["cost"] = None
        spend_intent = job_spend_intent(updated["kind"], updated["request"])
        updated["cost_state"] = "unknown" if spend_intent != "reuse_only" else "not_applicable"
        return updated

    def _mark_unknown(self, record: dict, reason: str) -> dict:
        updated = self._unknown_view(record, reason)
        stamp = now_iso()
        updated["updated_at"] = stamp
        updated["events"] = [*record.get("events", []), {"at": stamp, "event": "run_lost",
                                                         "detail": {"reason": reason}}][-_MAX_EVENTS:]
        return updated

    def load_checked(self, owner_job_id: str, *, fix: bool) -> tuple[dict, bool]:
        """Load a record and evaluate run liveness. ``fix=True`` persists an
        unknown transition under the lock. Pure reads project the same current
        status without rewriting timestamps, history or feedback."""
        record = self.load(owner_job_id)
        if record is None:
            raise FFJobError(f"unknown owner_job_id: {owner_job_id}", code="request_error")
        reason = self.run_lost(record)
        if reason is None:
            return record, False
        if not fix:
            return self._unknown_view(record, reason), False
        try:
            with self.lock(owner_job_id, timeout_seconds=2.0):
                current = self.load(owner_job_id)
                if current is None:
                    return record, False
                reason = self.run_lost(current)
                if reason is not None:
                    current = self._mark_unknown(current, reason)
                    _atomic_write_json(self._job_path(owner_job_id), current)
                    self._update_job_index(current)
                    return current, True
                return current, False
        except FFJobError:
            # Lock busy (a live runner owns it): report as stored; the runner
            # is still inside its own bounded budget and will finish the state.
            return record, False

    # -- mutation -----------------------------------------------------------

    def lock(self, owner_job_id: str, *, timeout_seconds: float = 5.0) -> "_LockContext":
        return _LockContext(self, owner_job_id, timeout_seconds)

    def mutate(
        self,
        owner_job_id: str,
        mutator: Callable[[dict], dict],
        *,
        timeout_seconds: float = 5.0,
    ) -> dict:
        """One locked read-modify-write cycle. The mutator returns the new
        record; the store stamps ``updated_at`` and appends nothing else."""
        with self.lock(owner_job_id, timeout_seconds=timeout_seconds):
            record = self.load(owner_job_id)
            if record is None:
                raise FFJobError(f"unknown owner_job_id: {owner_job_id}", code="request_error")
            return self.write_locked(mutator(record))

    def write_locked(self, record: dict) -> dict:
        """Persist one record; the caller must already hold the job's lock."""
        owner_job_id = record.get("owner_job_id")
        record["updated_at"] = now_iso()
        _atomic_write_json(self._job_path(str(owner_job_id)), record)
        self._update_job_index(record)
        return record

    def acquire_lock(self, owner_job_id: str, timeout_seconds: float) -> _JobLock:
        return _acquire_file_lock(
            self._lock_path(owner_job_id), timeout_seconds, f"job {owner_job_id} is busy in another process",
        )

    # -- audit log ----------------------------------------------------------

    def append_log(self, owner_job_id: str, entry: dict) -> None:
        append_locked_log(self._log_path(owner_job_id), {"at": now_iso(), **entry})

    def read_log(self, owner_job_id: str) -> list[str]:
        try:
            return self._log_path(owner_job_id).read_text(encoding="utf-8").splitlines()
        except OSError:
            return []


class _LockContext:
    def __init__(self, store: JobStore, owner_job_id: str, timeout_seconds: float) -> None:
        self._store = store
        self._owner_job_id = owner_job_id
        self._timeout = timeout_seconds
        self._handle: _JobLock | None = None

    def __enter__(self) -> None:
        self._handle = self._store.acquire_lock(self._owner_job_id, self._timeout)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._handle is not None:
            self._handle.release()
            self._handle = None


__all__ = ["JobStore", "now_iso"]
