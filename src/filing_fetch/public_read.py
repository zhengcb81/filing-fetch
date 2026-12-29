"""Versioned read-only public facade for filing-fetch owner state.

Trusted local callers (the Dashboard) may read durable job views, the
scheduled-refresh status and existing reused financial statements in-process
instead of starting a fresh owner CLI subprocess for each read.  Every method
delegates to an existing public read owner and never writes, downloads,
submits a job, configures a schedule, or calls an LLM:

* :class:`~filing_fetch.jobs.ff_job_store.JobStore` with ``initialize=False``
  and ``load_checked(fix=False)``;
* :class:`~filing_fetch.refresh.ff_refresh_store.RefreshStore` and the public
  policy/deployment helpers for the schedule status;
* in-process :class:`company_wiki.public_read.CatalogReadClient` delegation
  from the configured ``company-wiki`` checkout (verified by checkout
  containment) for strictly ``intent="reuse_only"`` statement reads, with a
  strictly ``reuse_only`` fallback to
  :func:`~filing_fetch.statements.ff_financial_statements.fetch_statements`
  when ``company_wiki.public_read`` is not importable in this interpreter.

The client holds no connection and no module-level mutable state; each call
opens the owner's own read-only handles.  Writes and job execution stay in
their isolated owner process/CLI.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import importlib
import math
import os
from pathlib import Path
from typing import Any

from filing_fetch.domain.settings import FFSettings
from filing_fetch.jobs.ff_job_contracts import (
    build_job_view,
    validate_owner_job_id,
)
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.refresh.ff_refresh_deployment import load_deployment
from filing_fetch.refresh.ff_refresh_policy import (
    STATUS_SCHEMA,
    due_slot,
    slot_consumed,
    utc_text,
)
from filing_fetch.refresh.ff_refresh_store import RefreshStore, summarize_run
from filing_fetch.refresh.ff_scheduled_windows import query_next_check_at
from filing_fetch.statements.ff_financial_statements import fetch_statements
from filing_fetch.statements.ff_statement_usecase import (
    ERROR_STATUSES,
    RESPONSE_STATUSES,
    STATEMENTS_RESPONSE_SCHEMA_VERSION,
    validate_request,
)
from filing_fetch.transport.ff_configuration import (
    load_connection_root,
    load_env_company_wiki_root,
    validate_company_wiki_root,
)
from filing_fetch.transport.ff_errors import FilingFetchError

__all__ = ["FilingFetchReadClient"]


def _load_cwp_read_client(wiki_root: Path) -> Any | None:
    """Return ``company_wiki.public_read.CatalogReadClient`` if contained in ``wiki_root``."""
    try:
        resolved_root = wiki_root.resolve(strict=True)
    except (OSError, ValueError):
        return None
    try:
        module = importlib.import_module("company_wiki.public_read")
    except ImportError:
        return None
    if getattr(module, "__name__", None) != "company_wiki.public_read":
        return None
    module_file = getattr(module, "__file__", None)
    if not isinstance(module_file, str) or not module_file:
        return None
    try:
        if not Path(module_file).resolve().is_relative_to(resolved_root):
            return None
    except (OSError, ValueError):
        return None
    client_cls = getattr(module, "CatalogReadClient", None)
    return client_cls if callable(client_cls) else None


def _validate_statement_response(envelope: object) -> dict[str, Any]:
    """Validate the wire envelope returned by an in-process statement reader."""
    if not isinstance(envelope, dict):
        raise FilingFetchError(
            "company-wiki financial statements response must be an object",
            code="upstream_error",
        )
    if envelope.get("schema_version") != STATEMENTS_RESPONSE_SCHEMA_VERSION:
        raise FilingFetchError(
            f"response schema_version must be {STATEMENTS_RESPONSE_SCHEMA_VERSION}",
            code="upstream_error",
        )
    status = envelope.get("status")
    if status not in RESPONSE_STATUSES and status not in ERROR_STATUSES:
        raise FilingFetchError(
            f"unknown response status: {status!r}",
            code="upstream_error",
        )
    return envelope


class FilingFetchReadClient:
    """Read-only facade over one filing-fetch owner root."""

    __slots__ = (
        "_owner_root",
        "_jobs_dir",
        "_config_path",
        "_config_explicit",
        "_refresh_config",
        "_wiki_root",
    )

    def __init__(
        self,
        owner_root: str | Path,
        *,
        jobs_dir: str | Path | None = None,
        config_path: str | Path | None = None,
        refresh_config: str | Path | None = None,
        wiki_root: str | Path | None = None,
    ) -> None:
        if not isinstance(owner_root, (str, Path)) or not str(owner_root).strip():
            raise ValueError("owner_root must be a non-empty path")
        if wiki_root is not None and (
            not isinstance(wiki_root, (str, Path)) or not str(wiki_root).strip()
        ):
            raise ValueError("wiki_root must be a non-empty path or None")
        root = Path(owner_root).expanduser().resolve()
        self._owner_root = root
        self._jobs_dir = (
            Path(jobs_dir).expanduser().resolve()
            if jobs_dir is not None
            else root / ".ff_jobs"
        )
        self._config_explicit = config_path is not None
        self._config_path = (
            Path(config_path).expanduser().resolve()
            if config_path is not None
            else root / "config" / "company_wiki.json"
        )
        self._refresh_config = (
            Path(refresh_config).expanduser().resolve()
            if refresh_config is not None
            else self._config_path.with_name("scheduled_refresh.json")
        )
        self._wiki_root = (
            Path(wiki_root).expanduser().resolve()
            if wiki_root is not None
            else None
        )

    # -- jobs ---------------------------------------------------------------

    def list_jobs(
        self, cursor: str | None = None, limit: int = 50,
    ) -> dict[str, Any]:
        """Bounded durable job page, ordered by ``owner_job_id``."""
        if cursor is not None and not isinstance(cursor, str):
            raise ValueError("cursor must be text or None")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be an integer")
        bounded = max(1, min(100, limit))
        store = JobStore(self._jobs_dir, initialize=False)
        items: list[dict[str, Any]] = []
        next_cursor: str | None = None
        all_ids = list(store.iter_job_ids())
        for owner_job_id in all_ids:
            if cursor is not None and owner_job_id <= cursor:
                continue
            record = store.load(owner_job_id)
            if record is None:
                continue
            if len(items) >= bounded:
                next_cursor = items[-1]["owner_job_id"] if items else cursor
                break
            items.append(build_job_view(record))
        snapshot = hashlib.sha256(
            "\n".join(all_ids).encode("utf-8")
        ).hexdigest()[:16]
        return {
            "schema_version": "ff-job/1",
            "command": "list_jobs",
            "status": "ok",
            "items": items,
            "page": {
                "next_cursor": next_cursor,
                "snapshot_id": f"ffjobs-{snapshot}",
                "total": len(all_ids),
                "total_status": "exact",
            },
        }

    def get_job(self, owner_job_id: str) -> dict[str, Any]:
        """Authoritative cross-process status view for one job."""
        validate_owner_job_id(owner_job_id)
        store = JobStore(self._jobs_dir, initialize=False)
        record, _ = store.load_checked(owner_job_id, fix=False)
        return {
            "schema_version": "ff-job/1",
            "command": "get_status",
            "status": "ok",
            "owner_job_id": record.get("owner_job_id"),
            "job": build_job_view(record),
        }

    # -- schedule ------------------------------------------------------------

    def scheduled_refresh_status(
        self, *, now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute the public ``ff-scheduled-refresh-status/1`` read view."""
        store = RefreshStore(self._jobs_dir)
        deployment_path: Path | None = self._refresh_config
        moment = datetime.now(timezone.utc) if now is None else now
        state = store.load()
        settings = state["settings"]
        configured = deployment_path is not None and deployment_path.is_file()
        enabled = settings["enabled"]
        host_state = "disabled" if not enabled else "not_configured"
        reasons: list[str] = []
        limits = None
        next_due = None
        host = store.host_receipt() or {}
        registered = host.get("registered") is True
        task_name = host.get("task_name")
        next_check = None
        if registered and isinstance(task_name, str) and os.name == "nt":
            next_check = query_next_check_at(task_name)
        if enabled:
            slot = due_slot(settings["cadence"], moment)
            last = state["last_slot"]
            next_due = utc_text(
                slot.next_at if slot_consumed(last, slot, settings) else slot.due_at
            )
            if not configured:
                reasons.append("schedule_deployment_missing")
        if configured and deployment_path is not None:
            try:
                limits = load_deployment(deployment_path).status_limits()
                host_state = (
                    "registered" if registered else "manual"
                ) if enabled else "disabled"
                if enabled and not registered:
                    reasons.append("scheduler_installation_not_observed")
            except ValueError:
                reasons.append("schedule_deployment_invalid")
        return {
            "schema_version": STATUS_SCHEMA,
            "settings": settings,
            "revision": state["revision"],
            "scheduler": {
                "state": host_state,
                "registered": registered,
                "task_name": task_name,
                "next_check_at": next_check,
            },
            "next_due_at": next_due,
            "current_run": (
                summarize_run(state["current"])
                if state["current"] is not None else None
            ),
            "last_run": state["last_run"],
            "effective_limits": limits,
            "reason_codes": reasons,
        }

    # -- statements ----------------------------------------------------------

    def _resolve_wiki_root(self) -> Path | None:
        if self._wiki_root is not None:
            return validate_company_wiki_root(self._wiki_root)
        if self._config_path.is_file():
            endpoint = load_connection_root(
                self._config_path, skill_root=self._owner_root,
            )
            return endpoint if isinstance(endpoint, Path) else None
        if not self._config_explicit:
            return load_env_company_wiki_root(skill_root=self._owner_root)
        return None

    def query_statements(
        self,
        request: Mapping[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Read existing reused statements through the public CWP read owner.

        The caller supplies a ``financial-statements-request/1`` mapping with
        ``intent="reuse_only"`` or omitted ``intent`` (which defaults safely to
        ``"reuse_only"``).  Explicit non-reuse intents (including ``None``,
        ``""``, ``"fetch_if_missing"``, or ``"refresh"``) are rejected before
        config resolution, transport, or subprocess creation.  When the
        configured ``company-wiki`` checkout provides an importable
        ``company_wiki.public_read.CatalogReadClient`` contained within that
        checkout root, the query runs directly in-process with zero
        subprocesses; otherwise it falls back to ``fetch_statements`` with the
        validated ``reuse_only`` request.
        """
        if not isinstance(request, Mapping):
            raise ValueError("statements request must be a mapping")
        if timeout_seconds is not None and (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        payload = dict(request)
        if "intent" not in payload:
            payload["intent"] = "reuse_only"
        elif payload["intent"] != "reuse_only":
            raise ValueError(
                "FilingFetchReadClient.query_statements is read-only and "
                "requires intent='reuse_only'"
            )
        validate_request(payload)

        wiki_root = self._resolve_wiki_root()
        if wiki_root is not None:
            client_cls = _load_cwp_read_client(wiki_root)
            if client_cls is not None:
                cwp_config = wiki_root / "config" / "source_catalog.yaml"
                envelope = client_cls(cwp_config).query_statements(payload)
                return _validate_statement_response(envelope)

        fallback_config: Path | None = self._config_path
        fallback_settings: FFSettings | None = None
        if self._wiki_root is not None or (
            not self._config_explicit
            and not self._config_path.is_file()
            and wiki_root is not None
        ):
            fallback_config = None
            fallback_settings = replace(
                FFSettings.from_env(include_paths=False),
                company_wiki_root=wiki_root,
            )
        return fetch_statements(
            config_path=fallback_config,
            request=payload,
            timeout_seconds=timeout_seconds,
            settings=fallback_settings,
        )
