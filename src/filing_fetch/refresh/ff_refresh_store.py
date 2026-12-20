"""Filing-fetch schedule metadata backed by WAL SQLite. Native document jobs stay in JobStore."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

from filing_fetch.transport.ff_runtime_feedback import ATTEMPT_ENV, RUN_ENV, implementation_version
from filing_fetch.transport.ff_runtime_log import safe_identity
from filing_fetch.transport.ff_persistence import acquire_file_lock, atomic_write_json, owner_io_path, read_atomic_text
from filing_fetch.refresh.ff_refresh_policy import (
    TERMINAL_RUN_STATES,
    Slot,
    active_pending_count,
    default_settings,
    slot_consumed,
    utc_text,
    work_scope,
)


class ConfigConflict(ValueError):
    """A newer settings change would be overwritten."""


class RefreshStateError(RuntimeError):
    """The owner cannot safely read or update the original refresh state."""


_RUNNER_VERSION = implementation_version(__file__, "ff-scheduled-refresh/1")
COUNTS = ("candidates", "reused", "downloaded", "read", "summarized", "skipped", "pending", "failed")
_REQUIRED_STATE_KEYS = frozenset({
    "revision", "settings", "current", "last_run", "last_slot", "watermarks", "pending",
})
_CURRENT_SEPARATE_KEYS = frozenset({"members", "work", "suspended", "active_action"})
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watermarks (
    scope_key TEXT PRIMARY KEY,
    watermark_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_work (
    work_key TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL,
    work_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS current_run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    run_id TEXT NOT NULL,
    header_json TEXT NOT NULL,
    active_action_json TEXT,
    updated_at TEXT NOT NULL,
    pending_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS current_members (
    member_key TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL,
    member_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS current_work (
    bucket TEXT NOT NULL,
    work_key TEXT NOT NULL,
    sort_order INTEGER NOT NULL,
    work_json TEXT NOT NULL,
    PRIMARY KEY (bucket, work_key)
);
CREATE INDEX IF NOT EXISTS idx_current_work_bucket_order
    ON current_work (bucket, sort_order);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _default_state() -> dict[str, Any]:
    return {
        "revision": 0, "settings": default_settings(), "current": None, "last_run": None,
        "last_slot": None, "watermarks": {}, "pending": {},
    }


def _member_key(member: object, index: int, seen: set[str]) -> str:
    if isinstance(member, dict):
        eid = member.get("entity_id")
        lid = member.get("listing_id")
        if isinstance(eid, str) and isinstance(lid, str):
            base = f"{eid}\x00{lid}"
        else:
            base = f"__idx__\x00{index}"
    else:
        base = f"__idx__\x00{index}"
    key = base
    if key in seen:
        key = f"{base}\x00{index}"
    seen.add(key)
    return key


def _sqlite_ro_uri(path: Path) -> str:
    plain = str(path)
    if plain.startswith("\\\\?\\UNC\\"):
        plain = "\\\\" + plain[8:]
    elif plain.startswith("\\\\?\\"):
        plain = plain[4:]
    return Path(plain).resolve().as_uri() + "?mode=ro"


def _retire_file(source: Path, target: Path) -> None:
    deadline = time.monotonic() + 0.7
    while True:
        try:
            os.replace(source, target)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            remaining = deadline - time.monotonic()
            if (os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33)
                    or remaining <= 0):
                raise
            time.sleep(min(0.05, remaining))


def summarize_run(run: dict) -> dict:
    summary = {field: run[field] for field in (
        "run_id", "slot_id", "roster_snapshot_id", "started_at", "updated_at", "state",
        "counts", "usage", "reason_codes",
    )}
    counts = run.get("counts")
    if isinstance(counts, dict):
        counts_copy = dict(counts)
        if run.get("state") not in TERMINAL_RUN_STATES and isinstance(run.get("work"), dict):
            counts_copy["pending"] = active_pending_count(run)
        summary["counts"] = counts_copy
    if run.get("feedback_identity"):
        summary["feedback_identity"] = run["feedback_identity"]
    if run.get("failures"):
        summary["failures"] = run["failures"]
    if run.get("active_action") is not None:
        summary["active_action"] = run["active_action"]
    return summary


class RefreshStore:
    def __init__(self, jobs_dir: Path) -> None:
        self.root = owner_io_path(jobs_dir) / "scheduled"
        self._state_file = self.root / "state.json"
        self._db_file = self.root / "refresh_state.sqlite3"
        self._history = self.root / "runs"
        self._in_execution = False
        self._tx_conn: sqlite3.Connection | None = None
        self._synced_run_id: str | None = None
        self._synced_write_seq: int | None = None
        self._synced_members: dict[str, tuple[int, str]] = {}
        self._synced_work: dict[tuple[str, str], tuple[int, str]] = {}

    def _invalidate_sync_cache(self) -> None:
        self._synced_run_id = None
        self._synced_write_seq = None
        self._synced_members.clear()
        self._synced_work.clear()

    def host_receipt(self) -> dict | None:
        try:
            receipt = json.loads(read_atomic_text(self.root / "windows-task.json"))
        except (OSError, UnicodeError, ValueError):
            # Diagnostic data does not decide whether a manual tick may run.
            return None
        return receipt if isinstance(receipt, dict) else None

    def record_host(self, receipt: dict) -> None:
        atomic_write_json(self.root / "windows-task.json", receipt)

    # -- SQLite connection & migration helpers ------------------------------

    def _read_json_state(self) -> dict:
        try:
            state = json.loads(read_atomic_text(self._state_file))
        except FileNotFoundError:
            return _default_state()
        except (OSError, UnicodeError, ValueError) as exc:
            raise RefreshStateError("scheduled refresh state is unreadable") from exc
        if not isinstance(state, dict) or not _REQUIRED_STATE_KEYS <= state.keys():
            raise RefreshStateError("scheduled refresh state is unreadable")
        return state

    def _open_db_rw(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_file), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_SCHEMA_SQL)
            return conn
        except BaseException:
            conn.close()
            raise

    def _open_db_ro(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self._db_file), timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except sqlite3.OperationalError:
            conn = sqlite3.connect(_sqlite_ro_uri(self._db_file), uri=True, timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=5000")
            return conn

    def _acquire_write_conn(self) -> tuple[sqlite3.Connection, bool]:
        if self._in_execution:
            if self._tx_conn is None:
                self._tx_conn = self._open_db_rw()
            return self._tx_conn, False
        return self._open_db_rw(), True

    @staticmethod
    def _read_meta(conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute("SELECT key, value_json FROM meta").fetchall()
        return {key: json.loads(value_json) for key, value_json in rows}

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, values: dict[str, Any]) -> None:
        conn.executemany(
            "INSERT INTO meta (key, value_json) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
            [(key, _dumps(val)) for key, val in values.items()],
        )

    @staticmethod
    def _bump_write_seq(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value_json FROM meta WHERE key = 'write_seq'").fetchone()
        current = int(json.loads(row[0])) if row is not None else 0
        nxt = current + 1
        conn.execute(
            "INSERT INTO meta (key, value_json) VALUES ('write_seq', ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
            (_dumps(nxt),),
        )
        return nxt

    @staticmethod
    def _read_write_seq(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value_json FROM meta WHERE key = 'write_seq'").fetchone()
        return int(json.loads(row[0])) if row is not None else 0

    @staticmethod
    def _pack_current_header(run: dict) -> tuple[str, str | None, str, int]:
        header = {k: v for k, v in run.items() if k not in _CURRENT_SEPARATE_KEYS}
        active_action_json = _dumps(run["active_action"]) if "active_action" in run else None
        updated_at = str(run.get("updated_at") or "")
        counts = run.get("counts")
        pending_count = 0
        if isinstance(counts, dict) and type(counts.get("pending")) is int:
            pending_count = counts["pending"]
        return _dumps(header), active_action_json, updated_at, pending_count

    @staticmethod
    def _unpack_current_row(
        conn: sqlite3.Connection,
        row: tuple[str, str, str | None, str, int],
    ) -> dict:
        _, header_json, active_action_json, updated_at, pending_count = row
        current = json.loads(header_json)
        if not isinstance(current, dict):
            raise RefreshStateError("scheduled refresh state is unreadable")
        current["updated_at"] = updated_at
        if active_action_json is not None:
            current["active_action"] = json.loads(active_action_json)
        counts = current.get("counts")
        if (current.get("state") not in TERMINAL_RUN_STATES and isinstance(counts, dict)
                and "pending" in counts):
            counts["pending"] = pending_count
        current["members"] = [
            json.loads(item_json)
            for (item_json,) in conn.execute(
                "SELECT member_json FROM current_members ORDER BY sort_order"
            ).fetchall()
        ]
        work: dict[str, Any] = {}
        suspended: dict[str, Any] = {}
        for bucket, work_key, work_json in conn.execute(
            "SELECT bucket, work_key, work_json FROM current_work ORDER BY bucket, sort_order"
        ).fetchall():
            target = work if bucket == "work" else suspended
            target[work_key] = json.loads(work_json)
        current["work"] = work
        current["suspended"] = suspended
        return current

    def _write_current_full_tx(self, conn: sqlite3.Connection, run: dict | None) -> None:
        conn.execute("DELETE FROM current_run")
        conn.execute("DELETE FROM current_members")
        conn.execute("DELETE FROM current_work")
        self._invalidate_sync_cache()
        if run is None:
            return
        header_json, active_action_json, updated_at, pending_count = self._pack_current_header(run)
        conn.execute(
            "INSERT INTO current_run (id, run_id, header_json, active_action_json, updated_at, pending_count) "
            "VALUES (1, ?, ?, ?, ?, ?)",
            (run["run_id"], header_json, active_action_json, updated_at, pending_count),
        )
        seen_members: set[str] = set()
        member_rows: list[tuple[str, int, str]] = []
        new_synced_members: dict[str, tuple[int, str]] = {}
        for idx, member in enumerate(run.get("members") or ()):
            mkey = _member_key(member, idx, seen_members)
            mjson = _dumps(member)
            member_rows.append((mkey, idx, mjson))
            new_synced_members[mkey] = (idx, mjson)
        if member_rows:
            conn.executemany(
                "INSERT INTO current_members (member_key, sort_order, member_json) VALUES (?, ?, ?)",
                member_rows,
            )
        work_rows: list[tuple[str, str, int, str]] = []
        new_synced_work: dict[tuple[str, str], tuple[int, str]] = {}
        for bucket in ("work", "suspended"):
            mapping = run.get(bucket) or {}
            if isinstance(mapping, dict):
                for idx, (wkey, item) in enumerate(mapping.items()):
                    wjson = _dumps(item)
                    work_rows.append((bucket, wkey, idx, wjson))
                    new_synced_work[(bucket, wkey)] = (idx, wjson)
        if work_rows:
            conn.executemany(
                "INSERT INTO current_work (bucket, work_key, sort_order, work_json) VALUES (?, ?, ?, ?)",
                work_rows,
            )
        self._synced_run_id = run["run_id"]
        self._synced_members = new_synced_members
        self._synced_work = new_synced_work

    def _sync_current_incremental_tx(self, conn: sqlite3.Connection, run: dict) -> None:
        """Persist only the changed rows of current_run, current_members, and current_work."""
        header_json, active_action_json, updated_at, pending_count = self._pack_current_header(run)
        conn.execute(
            "UPDATE current_run "
            "SET header_json = ?, active_action_json = ?, updated_at = ?, pending_count = ? "
            "WHERE id = 1 AND run_id = ?",
            (header_json, active_action_json, updated_at, pending_count, run["run_id"]),
        )
        db_seq = self._read_write_seq(conn)
        cache_valid = (
            self._synced_run_id == run["run_id"]
            and self._synced_write_seq == db_seq
        )
        if not cache_valid:
            self._synced_members = {
                mkey: (sort_order, mjson)
                for mkey, sort_order, mjson in conn.execute(
                    "SELECT member_key, sort_order, member_json FROM current_members"
                ).fetchall()
            }
            self._synced_work = {
                (bucket, wkey): (sort_order, wjson)
                for bucket, wkey, sort_order, wjson in conn.execute(
                    "SELECT bucket, work_key, sort_order, work_json FROM current_work"
                ).fetchall()
            }
            self._synced_run_id = run["run_id"]

        # Diff current_members
        seen_members: set[str] = set()
        next_members: dict[str, tuple[int, str]] = {}
        upsert_members: list[tuple[str, int, str]] = []
        for idx, member in enumerate(run.get("members") or ()):
            mkey = _member_key(member, idx, seen_members)
            mjson = _dumps(member)
            entry = (idx, mjson)
            next_members[mkey] = entry
            if self._synced_members.get(mkey) != entry:
                upsert_members.append((mkey, idx, mjson))
        removed_members = [(mkey,) for mkey in self._synced_members.keys() - next_members.keys()]
        if removed_members:
            conn.executemany("DELETE FROM current_members WHERE member_key = ?", removed_members)
        if upsert_members:
            conn.executemany(
                "INSERT INTO current_members (member_key, sort_order, member_json) VALUES (?, ?, ?) "
                "ON CONFLICT(member_key) DO UPDATE SET sort_order = excluded.sort_order, "
                "member_json = excluded.member_json",
                upsert_members,
            )
        self._synced_members = next_members

        # Diff current_work ('work' + 'suspended')
        next_work: dict[tuple[str, str], tuple[int, str]] = {}
        upsert_work: list[tuple[str, str, int, str]] = []
        for bucket in ("work", "suspended"):
            mapping = run.get(bucket) or {}
            if isinstance(mapping, dict):
                for idx, (wkey, item) in enumerate(mapping.items()):
                    wjson = _dumps(item)
                    entry = (idx, wjson)
                    composite = (bucket, wkey)
                    next_work[composite] = entry
                    if self._synced_work.get(composite) != entry:
                        upsert_work.append((bucket, wkey, idx, wjson))
        removed_work = list(self._synced_work.keys() - next_work.keys())
        if removed_work:
            conn.executemany("DELETE FROM current_work WHERE bucket = ? AND work_key = ?", removed_work)
        if upsert_work:
            conn.executemany(
                "INSERT INTO current_work (bucket, work_key, sort_order, work_json) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(bucket, work_key) DO UPDATE SET sort_order = excluded.sort_order, "
                "work_json = excluded.work_json",
                upsert_work,
            )
        self._synced_work = next_work

    @staticmethod
    def _upsert_watermarks_tx(conn: sqlite3.Connection, watermarks: dict[str, str] | None) -> None:
        if not watermarks:
            return
        conn.executemany(
            "INSERT INTO watermarks (scope_key, watermark_date) VALUES (?, ?) "
            "ON CONFLICT(scope_key) DO UPDATE SET watermark_date = CASE "
            "WHEN excluded.watermark_date > watermarks.watermark_date "
            "THEN excluded.watermark_date ELSE watermarks.watermark_date END",
            list(watermarks.items()),
        )

    @staticmethod
    def _replace_pending_tx(conn: sqlite3.Connection, pending: dict[str, Any]) -> None:
        conn.execute("DELETE FROM pending_work")
        if pending:
            conn.executemany(
                "INSERT INTO pending_work (work_key, sort_order, work_json) VALUES (?, ?, ?)",
                [(key, idx, _dumps(val)) for idx, (key, val) in enumerate(pending.items())],
            )

    def _write_full_state_tx(self, conn: sqlite3.Connection, state: dict[str, Any]) -> None:
        meta_values: dict[str, Any] = {
            "schema_version": 1,
            "revision": state["revision"],
            "settings": state["settings"],
            "last_run": state["last_run"],
            "last_slot": state["last_slot"],
        }
        if "feedback_pending" in state:
            meta_values["feedback_pending"] = state["feedback_pending"]
        else:
            conn.execute("DELETE FROM meta WHERE key = 'feedback_pending'")
        self._set_meta(conn, meta_values)
        conn.execute("DELETE FROM watermarks")
        watermarks = state.get("watermarks") or {}
        if isinstance(watermarks, dict) and watermarks:
            conn.executemany(
                "INSERT INTO watermarks (scope_key, watermark_date) VALUES (?, ?)",
                list(watermarks.items()),
            )
        pending = state.get("pending") or {}
        self._replace_pending_tx(conn, pending if isinstance(pending, dict) else {})
        current = state.get("current")
        self._write_current_full_tx(conn, current if isinstance(current, dict) else None)

    def _ensure_initialized_tx(self, conn: sqlite3.Connection) -> bool:
        """Migrate legacy state.json if present, or seed default rows on a fresh DB."""
        if self._state_file.exists():
            legacy = self._read_json_state()
            self._write_full_state_tx(conn, legacy)
            return True
        has_revision = conn.execute("SELECT 1 FROM meta WHERE key = 'revision'").fetchone()
        if has_revision is None:
            self._write_full_state_tx(conn, _default_state())
        return False

    def _load_from_conn(self, conn: sqlite3.Connection) -> dict:
        try:
            meta = self._read_meta(conn)
            if "revision" not in meta or "settings" not in meta:
                raise RefreshStateError("scheduled refresh state is unreadable")
            watermarks = dict(conn.execute("SELECT scope_key, watermark_date FROM watermarks").fetchall())
            pending = {
                wkey: json.loads(wjson)
                for wkey, wjson in conn.execute(
                    "SELECT work_key, work_json FROM pending_work ORDER BY sort_order"
                ).fetchall()
            }
            current_row = conn.execute(
                "SELECT run_id, header_json, active_action_json, updated_at, pending_count "
                "FROM current_run WHERE id = 1"
            ).fetchone()
            current = self._unpack_current_row(conn, current_row) if current_row is not None else None
        except RefreshStateError:
            raise
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise RefreshStateError("scheduled refresh state is unreadable") from exc
        state: dict[str, Any] = {
            "revision": meta["revision"],
            "settings": meta["settings"],
            "current": current,
            "last_run": meta.get("last_run"),
            "last_slot": meta.get("last_slot"),
            "watermarks": watermarks,
            "pending": pending,
        }
        if "feedback_pending" in meta:
            state["feedback_pending"] = meta["feedback_pending"]
        return state

    def _write_tx(self, operation: Callable[[sqlite3.Connection], Any]) -> Any:
        self.root.mkdir(parents=True, exist_ok=True)
        with acquire_file_lock(self.root / "state.lock", 5):
            try:
                conn, close_after = self._acquire_write_conn()
            except sqlite3.Error as exc:
                raise RefreshStateError("scheduled refresh state is unreadable") from exc
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    migrated = self._ensure_initialized_tx(conn)
                    result = operation(conn)
                    seq = self._bump_write_seq(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    self._invalidate_sync_cache()
                    raise
                if self._synced_run_id is not None:
                    self._synced_write_seq = seq
                if migrated:
                    _retire_file(self._state_file, self.root / "state.json.migrated")
                return result
            except RefreshStateError:
                raise
            except ConfigConflict:
                raise
            except sqlite3.Error as exc:
                raise RefreshStateError("scheduled refresh state is unreadable") from exc
            finally:
                if close_after:
                    conn.close()

    # -- public contract ----------------------------------------------------

    def load(self) -> dict:
        if self._state_file.exists():
            return self._read_json_state()
        if self._tx_conn is not None:
            return self._load_from_conn(self._tx_conn)
        if self._db_file.exists():
            try:
                conn = self._open_db_ro()
            except sqlite3.Error as exc:
                raise RefreshStateError("scheduled refresh state is unreadable") from exc
            try:
                return self._load_from_conn(conn)
            finally:
                conn.close()
        return _default_state()

    @contextmanager
    def execution(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        with acquire_file_lock(self.root / "tick.lock", 0):
            self._in_execution = True
            try:
                yield
            finally:
                self._in_execution = False
                conn = self._tx_conn
                self._tx_conn = None
                self._invalidate_sync_cache()
                if conn is not None:
                    conn.close()

    def configure(self, settings: dict, expected_revision: int | None) -> dict:
        def set_settings(conn: sqlite3.Connection) -> dict:
            meta = self._read_meta(conn)
            if meta["settings"] == settings:
                return self._load_from_conn(conn)
            if expected_revision is not None and expected_revision != meta["revision"]:
                raise ConfigConflict("scheduled refresh settings changed")
            self._set_meta(conn, {"settings": settings, "revision": meta["revision"] + 1})
            return self._load_from_conn(conn)

        return self._write_tx(set_settings)

    def begin(self, slot: Slot, revision: int, now: datetime) -> dict | None:
        def start(conn: sqlite3.Connection) -> dict | None:
            existing = conn.execute(
                "SELECT run_id, header_json, active_action_json, updated_at, pending_count "
                "FROM current_run WHERE id = 1"
            ).fetchone()
            if existing is not None:
                return self._unpack_current_row(conn, existing)
            meta = self._read_meta(conn)
            settings = meta["settings"]
            if not settings["enabled"]:
                return None
            if meta["revision"] != revision:
                return None
            if slot_consumed(meta.get("last_slot"), slot, settings):
                return None
            pending = {
                wkey: json.loads(wjson)
                for wkey, wjson in conn.execute(
                    "SELECT work_key, work_json FROM pending_work ORDER BY sort_order"
                ).fetchall()
            }
            stamp = slot.due_at.strftime("%Y%m%dT%H%M%SZ")
            digest = hashlib.sha256(f"{slot.slot_id}:{revision}".encode()).hexdigest()[:10]
            run_id = f"sr-{stamp}-{digest}"
            source = json.dumps([slot.slot_id, revision, settings], ensure_ascii=True, sort_keys=True)
            current = {
                "diagnostic_execution": {
                    "surface": "scheduled-refresh", "code_version": _RUNNER_VERSION,
                    "input_ref": hashlib.sha256(source.encode("ascii")).hexdigest(),
                },
                "feedback_identity": {"run_id": safe_identity(os.environ.get(RUN_ENV) or run_id),
                                      "attempt_id": safe_identity(os.environ.get(ATTEMPT_ENV) or "scheduled")},
                "run_id": run_id, "slot_id": slot.slot_id,
                "due_at": utc_text(slot.due_at),
                "as_of_date": now.astimezone(ZoneInfo(settings["cadence"]["time_zone"])).date().isoformat(),
                "started_at": utc_text(now), "updated_at": utc_text(now),
                "settings": settings.copy(), "state": "discovering",
                "roster_snapshot_id": None, "roster_cursor": None, "roster_complete": True, "members": [],
                "work": pending.copy(), "suspended": {},
                "discovery_index": 0, "discovery_group_index": 0, "discovery_groups": None,
                "discovery_cursor": None,
                "discovery_complete": True, "discovery_cursors": [],
                "discovery_failed_kinds": [],
                "backlog_index": 0, "backlog_cursor": None, "backlog_cursors": [],
                "reading_batch": None, "partial": False, "counts": dict.fromkeys(COUNTS, 0),
                "usage": {"metadata_requests": 0, "metadata_bytes": 0, "owner_cost_unknown": 0},
                "reason_codes": [],
            }
            current["counts"]["pending"] = active_pending_count(current)
            self._write_current_full_tx(conn, current)
            return current

        return self._write_tx(start)

    def admit(self, run: dict, stage: str, reference: str, when: str) -> bool:
        """Order new external work against config writes with an O(1) WAL row update."""
        def reserve(conn: sqlite3.Connection) -> bool:
            row = conn.execute("SELECT run_id FROM current_run WHERE id = 1").fetchone()
            if row is None or row[0] != run["run_id"]:
                raise RefreshStateError("scheduled refresh run changed during execution")
            settings_row = conn.execute("SELECT value_json FROM meta WHERE key = 'settings'").fetchone()
            if settings_row is None:
                raise RefreshStateError("scheduled refresh state is unreadable")
            configured = json.loads(settings_row[0])
            if not configured["enabled"] or work_scope(configured) != work_scope(run["settings"]):
                return False
            action = {"stage": stage, "reference": reference, "admitted_at": when}
            run["active_action"] = action
            run["updated_at"] = when
            counts = run.get("counts")
            pending_count = 0
            if (run.get("state") not in TERMINAL_RUN_STATES and isinstance(counts, dict)
                    and "pending" in counts and isinstance(run.get("work"), dict)):
                pending_count = active_pending_count(run)
                counts["pending"] = pending_count
            elif isinstance(counts, dict) and type(counts.get("pending")) is int:
                pending_count = counts["pending"]
            if stage == "reading":
                # Reading admission may flip reading_batch.dispatch_admitted and
                # mark unknown read usage right before calling the owner; persist
                # those deltas durably in the same WAL transaction.
                self._sync_current_incremental_tx(conn, run)
            else:
                conn.execute(
                    "UPDATE current_run SET active_action_json = ?, updated_at = ?, pending_count = ? "
                    "WHERE id = 1 AND run_id = ?",
                    (_dumps(action), when, pending_count, run["run_id"]),
                )
            return True

        return self._write_tx(reserve)

    def checkpoint(self, run: dict, *, watermarks: dict[str, str] | None = None) -> None:
        def save(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT run_id FROM current_run WHERE id = 1").fetchone()
            if row is None or row[0] != run["run_id"]:
                raise RefreshStateError("scheduled refresh run changed during execution")
            self._sync_current_incremental_tx(conn, run)
            self._upsert_watermarks_tx(conn, watermarks)

        self._write_tx(save)

    def finish(self, run: dict, pending: dict) -> None:
        def close(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT run_id FROM current_run WHERE id = 1").fetchone()
            if row is None or row[0] != run["run_id"]:
                raise RefreshStateError("scheduled refresh run changed during execution")
            receipt = summarize_run(run)
            atomic_write_json(self._history / f"{run['run_id']}.json", receipt)
            fp_row = conn.execute("SELECT value_json FROM meta WHERE key = 'feedback_pending'").fetchone()
            feedback_pending = json.loads(fp_row[0]) if fp_row is not None else []
            if not isinstance(feedback_pending, list):
                feedback_pending = []
            if run["run_id"] not in feedback_pending:
                feedback_pending.append(run["run_id"])
            self._set_meta(conn, {
                "last_run": receipt,
                "last_slot": {"slot_id": run["slot_id"], "due_at": run["due_at"],
                              "scope": work_scope(run["settings"])},
                "feedback_pending": feedback_pending,
            })
            self._write_current_full_tx(conn, None)
            self._replace_pending_tx(conn, pending)

        self._write_tx(close)

    def feedback_receipts(self, visible, *, include_retained=False):
        """Read only the outstanding native slots and the receipts already requested by this caller."""
        state = self.load()
        waiting = set(state.get("feedback_pending", []))
        runs = {run["run_id"]: run for run in (*visible, state.get("last_run"), state.get("current"))
                if isinstance(run, dict) and (run.get("feedback_identity") or run.get("failures")
                                              or run.get("state") == "partial")}
        retained = {path.stem for path in self._history.glob("sr-*.json")} if include_retained else set()
        for rid in (waiting | retained) - runs.keys():
            if not isinstance(rid, str) or Path(rid).name != rid or not rid.startswith("sr-"):
                continue
            try:
                run = json.loads((self._history / f"{rid}.json").read_bytes())
            except (OSError, ValueError):
                continue
            if isinstance(run, dict) and run.get("run_id") == rid:
                runs[rid] = run
        return waiting, runs

    def acknowledge_feedback(self, offered):
        def acknowledge(conn: sqlite3.Connection) -> None:
            fp_row = conn.execute("SELECT value_json FROM meta WHERE key = 'feedback_pending'").fetchone()
            before = json.loads(fp_row[0]) if fp_row is not None else []
            if not isinstance(before, list):
                return
            after = [rid for rid in before if rid not in offered]
            if after == before:
                return
            self._set_meta(conn, {"feedback_pending": after})

        self._write_tx(acknowledge)

    @staticmethod
    def _require_active(state: dict, run: dict) -> None:
        if state["current"] is None or state["current"]["run_id"] != run["run_id"]:
            raise RefreshStateError("scheduled refresh run changed during execution")

    def receipt(self, run_id: str) -> dict | None:
        """Read one finished slot by its native ID; no lock, repair, paging or directory is involved."""
        if not re.fullmatch(r"sr-\d{8}T\d{6}Z-[0-9a-f]{10}", run_id):
            return None
        try:
            run = json.loads((self._history / f"{run_id}.json").read_bytes())
        except (OSError, ValueError):
            return None
        return run if isinstance(run, dict) and run.get("run_id") == run_id else None

    def current(self, run_id: str) -> dict | None:
        """Read the unfinished run of the same ID only while the owner still holds it as current."""
        if self._state_file.exists():
            active = self.load()["current"]
            return active if isinstance(active, dict) and active.get("run_id") == run_id else None
        if self._tx_conn is not None:
            row = self._tx_conn.execute(
                "SELECT run_id, header_json, active_action_json, updated_at, pending_count "
                "FROM current_run WHERE id = 1 AND run_id = ?",
                (run_id,),
            ).fetchone()
            return self._unpack_current_row(self._tx_conn, row) if row is not None else None
        if not self._db_file.exists():
            return None
        try:
            conn = self._open_db_ro()
        except sqlite3.Error as exc:
            raise RefreshStateError("scheduled refresh state is unreadable") from exc
        try:
            row = conn.execute(
                "SELECT run_id, header_json, active_action_json, updated_at, pending_count "
                "FROM current_run WHERE id = 1 AND run_id = ?",
                (run_id,),
            ).fetchone()
            return self._unpack_current_row(conn, row) if row is not None else None
        except sqlite3.Error as exc:
            raise RefreshStateError("scheduled refresh state is unreadable") from exc
        finally:
            conn.close()

    def history(self, cursor: str | None, limit: int) -> tuple[list[dict], str | None]:
        paths = sorted(self._history.glob("sr-*.json"), reverse=True)
        if cursor is not None:
            paths = [path for path in paths if path.stem < cursor]
        rows = []
        for path in paths[:limit]:
            try:
                rows.append(json.loads(read_atomic_text(path)))
            except (OSError, UnicodeError, ValueError) as exc:
                raise RefreshStateError("scheduled refresh history is unreadable") from exc
        next_cursor = paths[limit - 1].stem if len(paths) > limit else None
        return rows, next_cursor
