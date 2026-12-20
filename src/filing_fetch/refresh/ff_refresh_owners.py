"""Public roster, acquisition and reading ports used by one scheduled tick."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import time
from urllib.parse import urlencode, urlsplit

from filing_fetch.transport.ff_company_wiki_connection import WikiConnection, WikiEndpoint, command_for, connection_cwd, connection_environment
from filing_fetch.transport.ff_owner_paths import config_owner_base
from filing_fetch.transport.ff_configuration import load_connection_root
from filing_fetch.transport.ff_deployment_files import read_json_object
from filing_fetch.jobs.ff_job_contracts import FF_JOB_SCHEMA_VERSION, allowed_actions_for, validate_submit_body
from filing_fetch.jobs.ff_job_runner import act, run_job
from filing_fetch.jobs.ff_job_observation import load_observed_job
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.transport.ff_process_transport import MAX_JSON_OUTPUT_BYTES, TransportError, run_bounded_json
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.refresh.ff_refresh_contracts import Deployment, IdentityDeployment as IdentityDeployment, OwnerUnavailable, ReadingResumeRefused
from filing_fetch.refresh.ff_refresh_contracts import stable_key as stable_key
from filing_fetch.refresh.ff_refresh_deployment import load_deployment as load_deployment, trusted_origin


def _safe_reason(value: object, default: str) -> str:
    if isinstance(value, str) and value and all(char.isascii() and (char.isalnum() or char in "_-.") for char in value):
        return value
    return default


def _read_origin(origin: str, path: str, query: dict, timeout: float) -> dict:
    """Read one owner origin, HTTPS when configured with TLS.

    FF-G08: the operator may configure an HTTPS origin or a trusted intranet
    one. The same trusted-origin rule that admits it in the deployment file
    decides the transport here, so a configured origin never becomes
    unreachable at read time.
    """
    try:
        normalized = trusted_origin(origin)
    except ValueError as exc:
        raise OwnerUnavailable("roster_origin_invalid") from exc
    parts = urlsplit(normalized)
    host, port = parts.hostname, parts.port
    if host is None:
        # trusted_origin() admits only absolute origins, so this is unreachable
        # for configured values; keeping it explicit means the connection is
        # never constructed with a host the operator did not configure.
        raise OwnerUnavailable("roster_origin_invalid")
    deadline = time.monotonic() + timeout
    connection_class = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_class(host, port, timeout=timeout)
    try:
        connection.request("GET", f"{path}?{urlencode(query)}", headers={"Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise OwnerUnavailable("roster_unavailable")
        chunks = bytearray()
        while len(chunks) <= MAX_JSON_OUTPUT_BYTES:
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise OwnerUnavailable("roster_timeout")
            if connection.sock is not None:
                connection.sock.settimeout(seconds)
            data = response.read1(min(65536, MAX_JSON_OUTPUT_BYTES + 1 - len(chunks)))
            if not data:
                result = json.loads(chunks)
                if isinstance(result, dict) and result.get("ok") is True and isinstance(result.get("data"), dict):
                    return result["data"]
                break
            chunks.extend(data)
    except (OSError, UnicodeError, ValueError, http.client.HTTPException) as exc:
        raise OwnerUnavailable("roster_unavailable") from exc
    finally:
        connection.close()
    raise OwnerUnavailable("roster_response_unavailable")


def _listing(entity_id: str, row: dict) -> dict | None:
    market, listing_id, ticker = (row.get(name) for name in ("market", "listing_id", "ticker"))
    exchange = row.get("exchange_raw") or row.get("exchange") or row.get("exchange_mic")
    issuer_link_id = row.get("issuer_link_id")
    if (row.get("entity_id", entity_id) != entity_id or market not in ("CN", "HK", "US")
            or any(not isinstance(value, str) or not value.strip() for value in (listing_id, ticker))):
        return None
    scope = {"entity_id": entity_id, "listing_id": listing_id, "market": market, "ticker": ticker}
    for name, value in (("exchange", exchange), ("issuer_link_id", issuer_link_id)):
        if isinstance(value, str) and value.strip():
            scope[name] = value
    return scope


class OwnerPorts:
    supports_incremental_roster = True

    def __init__(self, config_path: Path, jobs_dir: Path, deployment: Deployment) -> None:
        self.config_path = config_path
        self._jobs_dir = jobs_dir
        self.deployment = deployment
        self._universe: tuple[str, dict] | None = None

    @staticmethod
    def _member_sort_key(member: dict) -> tuple[str, str]:
        listing = member.get("listing_id")
        return member["entity_id"], listing if isinstance(listing, str) else ""

    @staticmethod
    def _known_member_lookup(
        known_members: list[dict] | None,
    ) -> tuple[dict[tuple[str, str], dict], dict[str, dict]]:
        by_scope: dict[tuple[str, str], dict] = {}
        by_entity: dict[str, dict] = {}
        entity_counts: dict[str, int] = {}
        for item in known_members or ():
            if not isinstance(item, dict):
                continue
            eid = item.get("entity_id")
            lid = item.get("listing_id")
            if isinstance(eid, str) and isinstance(lid, str):
                by_scope[(eid, lid)] = item
                entity_counts[eid] = entity_counts.get(eid, 0) + 1
                by_entity[eid] = item
        unique_by_entity = {eid: item for eid, item in by_entity.items() if entity_counts.get(eid) == 1}
        return by_scope, unique_by_entity

    @staticmethod
    def _is_known_member(
        member: dict,
        by_scope: dict[tuple[str, str], dict],
        unique_by_entity: dict[str, dict],
    ) -> bool:
        eid = member["entity_id"]
        lid = member.get("listing_id")
        if isinstance(lid, str) and lid:
            return (eid, lid) in by_scope
        return eid in unique_by_entity

    @classmethod
    def _slice_after_cursor(cls, active: list[dict], cursor: str | None) -> list[dict]:
        if cursor is None:
            return active
        if cursor.startswith("key:"):
            try:
                raw_key = json.loads(cursor[4:])
            except ValueError as exc:
                raise OwnerUnavailable("roster_cursor_invalid") from exc
            if (isinstance(raw_key, list) and len(raw_key) == 2
                    and isinstance(raw_key[0], str) and isinstance(raw_key[1], str)):
                marker = (raw_key[0], raw_key[1])
                return [member for member in active if cls._member_sort_key(member) > marker]
            raise OwnerUnavailable("roster_cursor_invalid")
        try:
            start = int(cursor)
        except ValueError as exc:
            raise OwnerUnavailable("roster_cursor_invalid") from exc
        if start < 0:
            raise OwnerUnavailable("roster_cursor_invalid")
        return active[start:]

    def roster(
        self,
        scope: dict,
        cursor: str | None,
        snapshot: str | None,
        *,
        timeout: float,
        known_members: list[dict] | None = None,
    ) -> dict:
        if scope["mode"] == "pinned":
            return self._pinned_roster(scope["roster_ref"])
        origin = self.deployment.universe_origin
        if origin is None:
            raise OwnerUnavailable("roster_origin_not_configured")
        universe_id = scope["universe_id"]
        until = time.monotonic() + timeout
        if cursor is None or self._universe is None or self._universe[0] != universe_id:
            self._universe = (universe_id, _read_origin(
                origin, "/api/product/universe", {"universe_id": universe_id}, timeout,
            ))
        native = self._universe[1]
        universe, members = native.get("universe"), native.get("members")
        if (not isinstance(universe, dict) or universe.get("universe_id") != universe_id
                or not isinstance(members, list) or native.get("member_count") != len(members)):
            raise OwnerUnavailable("roster_scope_unverified")
        active = [member for member in members
                  if isinstance(member, dict) and member.get("membership_status") == "active"]
        if any(not isinstance(member.get("entity_id"), str) for member in active):
            raise OwnerUnavailable("roster_scope_unverified")
        active.sort(key=self._member_sort_key)
        revision = stable_key({"universe": universe_id, "members": active})
        snapshot_changed = snapshot is not None and revision != snapshot
        by_scope, unique_by_entity = self._known_member_lookup(known_members)
        # On a mid-pagination snapshot shift, scan from the beginning of the new active set
        # while skipping already-resolved members so we pick up additions anywhere in sort
        # order without re-resolving collected progress.
        pending = active if snapshot_changed else self._slice_after_cursor(active, cursor)
        to_resolve = [
            member for member in pending
            if not self._is_known_member(member, by_scope, unique_by_entity)
        ]
        subset = to_resolve[:20]
        items = []
        reasons = []
        for member in subset:
            remaining = until - time.monotonic()
            if remaining <= 0:
                raise OwnerUnavailable("roster_timeout")
            entity_id = member["entity_id"]
            try:
                listing = self._resolve_listing(origin, entity_id, member.get("listing_id"), remaining)
            except OwnerUnavailable as exc:
                if exc.reason not in reasons:
                    reasons.append(exc.reason)
            else:
                items.append(listing)
        if len(to_resolve) > len(subset):
            last = subset[-1]
            next_cursor: str | None = "key:" + json.dumps(
                list(self._member_sort_key(last)), ensure_ascii=False, separators=(",", ":"),
            )
        else:
            next_cursor = None
        active_members = [
            {"entity_id": member["entity_id"],
             **({"listing_id": member["listing_id"]} if isinstance(member.get("listing_id"), str) else {})}
            for member in active
        ]
        active_entity_ids = list(dict.fromkeys(member["entity_id"] for member in active))
        return {
            "snapshot_id": revision,
            "items": items,
            "next_cursor": next_cursor,
            "active_entity_ids": active_entity_ids,
            "active_members": active_members,
            "reason_codes": reasons,
        }

    def _resolve_listing(self, origin: str, entity_id: str, listing_id: str | None, timeout: float) -> dict:
        deployment = self.deployment.identity
        if deployment is None:
            data = _read_origin(origin, "/api/product/entity", {"id": entity_id}, timeout)
        else:
            command = [deployment.python, "-B", str(deployment.root / "dashboard_identity_bridge_cli.py"),
                       "resolve", "--entity-id", entity_id, "--root", str(deployment.workspace)]
            if listing_id is not None:
                command.extend(("--listing-id", listing_id))
            try:
                stdout, _, _ = run_bounded_json(command, timeout_seconds=timeout, cwd=str(deployment.root))
                data = json.loads(stdout)
            except (OSError, TransportError, ValueError, UnicodeError) as exc:
                raise OwnerUnavailable("roster_identity_unavailable") from exc
            if (not isinstance(data, dict) or data.get("authority") != "stockwiki"
                    or data.get("resolution_status") != "resolved"):
                raise OwnerUnavailable("roster_listing_required")
        entity = data.get("entity")
        if not isinstance(entity, dict) or entity.get("entity_id") != entity_id:
            raise OwnerUnavailable("roster_identity_unavailable")
        selected_id = listing_id or entity.get("selected_listing_id")
        rows = data.get("listings") or entity.get("listings")
        if not isinstance(rows, list):
            raise OwnerUnavailable("roster_listing_required")
        verified = [_listing(entity_id, row) for row in rows
                    if isinstance(row, dict) and row.get("listing_status") == "active"]
        matching = [row for row in verified if row is not None
                    and (selected_id is None or row["listing_id"] == selected_id)]
        if len(matching) != 1:
            raise OwnerUnavailable("roster_listing_required")
        return matching[0]

    def _pinned_roster(self, reference: str) -> dict:
        path = self.deployment.pinned_rosters
        if path is None:
            raise OwnerUnavailable("pinned_rosters_not_configured")
        try:
            payload = read_json_object(path, label="pinned schedule rosters")
        except FilingFetchError as exc:
            raise OwnerUnavailable("pinned_rosters_unavailable") from exc
        records = payload.get("rosters")
        row = records.get(reference) if isinstance(records, dict) else None
        if not isinstance(row, dict) or not isinstance(row.get("snapshot_id"), str):
            raise OwnerUnavailable("pinned_roster_not_found")
        rows = row.get("items")
        if not isinstance(rows, list):
            raise OwnerUnavailable("roster_scope_unverified")
        members = [
            _listing(entity_id, item) if isinstance(item, dict)
            and isinstance(entity_id := item.get("entity_id"), str) else None
            for item in rows
        ]
        if any(item is None for item in members):
            raise OwnerUnavailable("roster_scope_unverified")
        return {"snapshot_id": row["snapshot_id"], "items": members, "next_cursor": None, "reason_codes": []}

    def _cwp(
        self, operation: str, schema: str, request: dict, timeout: float, *, endpoint: WikiEndpoint | None = None,
    ) -> dict:
        try:
            if endpoint is None:
                endpoint = load_connection_root(self.config_path, skill_root=config_owner_base(self.config_path))
            stdout, stderr, code = run_bounded_json(
                command_for(endpoint, operation), timeout_seconds=timeout, cwd=str(connection_cwd(endpoint)),
                input_bytes=json.dumps(request, ensure_ascii=False).encode("utf-8"),
                env=connection_environment(endpoint), allow_nonzero_exit=True,
            )
            result = json.loads(stdout if code == 0 or stdout.strip() else stderr)
        except (TransportError, FilingFetchError, OSError, UnicodeError, ValueError) as exc:
            raise OwnerUnavailable(f"{operation}_unavailable") from exc
        if not isinstance(result, dict):
            raise OwnerUnavailable(f"{operation}_incompatible")
        if code != 0:
            error = result.get("error")
            reason = error.get("code") if isinstance(error, dict) else error
            raise OwnerUnavailable(_safe_reason(reason, f"{operation}_unavailable"))
        if result.get("schema_version") != schema:
            raise OwnerUnavailable(f"{operation}_incompatible")
        return result

    def discover(self, request: dict, *, timeout: float) -> dict:
        result = self._cwp("incremental_discover", "cwp-incremental-discovery/1",
                           request, timeout)
        if result.get("request_id") != request["request_id"]:
            raise OwnerUnavailable("discovery_request_mismatch")
        scope = result.get("scope")
        if not isinstance(scope, dict):
            raise OwnerUnavailable("discovery_scope_mismatch")
        identity = scope.get("identity", scope)
        if (not isinstance(identity, dict) or any(
            identity.get(field) != request["identity"][field] for field in ("entity_id", "listing_id")
        ) or scope.get("source_market") != request["source_market"]):
            raise OwnerUnavailable("discovery_scope_mismatch")
        if not isinstance(result.get("candidates"), list) or result.get("coverage") not in (
            "complete", "partial", "unavailable",
        ):
            raise OwnerUnavailable("incremental_discover_incompatible")
        return result

    def backlog(self, request: dict, *, timeout: float) -> dict:
        result = self._cwp("incremental_backlog", "cwp-incremental-backlog/1", request, timeout)
        cursor = result.get("next_cursor")
        if not isinstance(result.get("sources"), list) or (cursor is not None and not isinstance(cursor, str)):
            raise OwnerUnavailable("incremental_backlog_incompatible")
        return result

    def read(self, request: dict, *, timeout: float) -> dict:
        result = self._cwp("incremental_read", "cwp-incremental-read/1", request, timeout)
        return self._bound_read(result, request["run_id"])

    def read_status(self, run_id: str, *, timeout: float) -> dict:
        result = self._cwp("incremental_read_status", "cwp-incremental-read/1", {
            "schema_version": "cwp-incremental-read-status-request/1", "run_id": run_id,
        }, timeout)
        return self._bound_read(result, run_id)


    def resume_read(self, request: dict, *, timeout: float) -> dict | None:
        """Use only the independently configured compare-before-create owner operation."""
        try:
            endpoint = load_connection_root(self.config_path, skill_root=config_owner_base(self.config_path))
        except (FilingFetchError, ValueError, OSError) as exc:
            raise OwnerUnavailable("reading_resume_unavailable") from exc
        operation = "incremental_read_resume"
        if not isinstance(endpoint, WikiConnection) or operation not in endpoint.commands:
            return None
        response = self._cwp(operation, "cwp-incremental-read/1", {
            "schema_version": "cwp-incremental-read-resume-request/1", "request": request,
        }, timeout, endpoint=endpoint)
        result = self._bound_read(response, request["run_id"])
        if result.get("reading_level") != request["reading_level"]:
            raise OwnerUnavailable("reading_resume_scope_mismatch")
        status = result.get("resume_status")
        if status in ("not_found", "scope_mismatch", "ledger_unavailable"):
            raise ReadingResumeRefused(f"reading_resume_{status}")
        if status != "resumed":
            raise OwnerUnavailable("reading_resume_incompatible")
        return result

    @staticmethod
    def _bound_read(result: dict, run_id: str) -> dict:
        if result.get("run_id") != run_id or not isinstance(result.get("items"), list):
            raise OwnerUnavailable("reading_run_mismatch")
        return result

    def acquire(self, key: str, kind: str, request: dict, *, timeout: float, run_id: str) -> dict:
        jobs = JobStore(self._jobs_dir)
        try:
            job = jobs.find_submission(key)
            if job is None:
                body = validate_submit_body({
                    "schema_version": FF_JOB_SCHEMA_VERSION, "command_id": run_id,
                    "kind": kind, "idempotency_key": key, "request": request,
                })
                job, _ = jobs.create_job(body, command_id=run_id)
            job_id = job["owner_job_id"]
            job = load_observed_job(jobs, job_id)
            executed_now = False
            base_retry_key = f"{run_id}-retry-{job_id}"
            used_retry_keys = {
                event.get("idempotency_key")
                for event in job.get("actions", [])
                if isinstance(event, dict) and event.get("action") == "retry"
            }
            retry_key = (
                base_retry_key
                if base_retry_key not in used_retry_keys
                else f"{base_retry_key}-{job.get('attempts', 0)}"
            )
            if job["status"] == "failed" and "retry" in allowed_actions_for(job):
                job, _ = act(jobs, job_id, action="retry", idempotency_key=retry_key)
            if job["status"] == "queued":
                job, executed_now = run_job(jobs, job_id, config_path=self.config_path, timeout_seconds=timeout)
            elif "reconcile" in allowed_actions_for(job):
                job, _ = act(
                    jobs, job_id, action="reconcile", idempotency_key=f"sr-reconcile-{job_id}",
                    config_path=self.config_path, timeout_seconds=timeout,
                )
            attributed = executed_now or job["command_id"] == run_id or any(
                event.get("action") == "retry"
                and isinstance(idem := event.get("idempotency_key"), str)
                and (idem == base_retry_key or idem.startswith(base_retry_key + "-"))
                for event in job.get("actions", [])
                if isinstance(event, dict)
            )
            return {**job, "reused_job": not attributed,
                    "safe_retry": job["status"] == "failed" and "retry" in allowed_actions_for(job)}
        except FilingFetchError as exc:
            raise OwnerUnavailable(_safe_reason(exc.code, "acquisition_unavailable")) from exc
