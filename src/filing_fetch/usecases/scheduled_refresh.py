"""One resumable scheduled refresh. Only the owner ports perform side effects."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, cast
from filing_fetch.refresh.ff_refresh_contracts import Deployment, OwnerUnavailable, stable_key
from filing_fetch.refresh.ff_refresh_policy import due_slot, slot_consumed, work_scope
from filing_fetch.domain.filing_protocol import CWP_TRANSCRIPT_DOCUMENT_KIND
from filing_fetch.domain.refresh_sources import member_scope, source_reference, source_reference_key

from .refresh_ports import RefreshObservation, RefreshOwners, RefreshState, ResumeExistingRead
from .refresh_progress import AdmissionStopped, RefreshProgress, tick_tail_grace_seconds
from .refresh_reading import READ_FINISHED, ScheduledReading


def _subtract_days(base: date, days: int) -> date:
    ordinal = min(date.max.toordinal(), max(1, base.toordinal() - days))
    return date.fromordinal(ordinal)


def _filing_kinds(settings: dict) -> list[str]:
    return [
        kind for kind in settings["document_kinds"]
        if kind not in (CWP_TRANSCRIPT_DOCUMENT_KIND, "earnings_transcript")
    ]


def _reading_kinds(settings: dict) -> list[str]:
    kinds = _filing_kinds(settings)
    if settings["transcripts_enabled"]:
        kinds.append(CWP_TRANSCRIPT_DOCUMENT_KIND)
    return kinds


def _period(candidate: dict) -> tuple[int | None, int | None]:
    period = candidate.get("fiscal_period")
    if not isinstance(period, dict):
        return None, None
    year, quarter = period.get("fiscal_year"), period.get("fiscal_quarter")
    return (year if type(year) is int else None, quarter if type(quarter) is int else None)


def _published_date(candidate: dict) -> str | None:
    published = candidate.get("published_at")
    if isinstance(published, str):
        try:
            return date.fromisoformat(published[:10]).isoformat()
        except ValueError:
            pass
    return None


def _is_unresolved_paid_work(work: dict) -> bool:
    if not isinstance(work, dict) or work.get("read_state") in READ_FINISHED:
        return False
    batch = work.get("reading_batch")
    if not isinstance(batch, dict):
        return False
    request = batch.get("request")
    if not isinstance(request, dict) or request.get("reading_level") == "local":
        return False
    return batch.get("dispatch_admitted") is not False or bool(work.get("read_attempt"))


class _Refresh:
    def __init__(
        self, store: RefreshState, ports: RefreshOwners, options: Deployment,
        run: dict, now: datetime, feedback: RefreshObservation, resume_read: ResumeExistingRead | None,
    ) -> None:
        self.store = store
        self.ports = ports
        self.options = options
        self.run = run
        self.progress = RefreshProgress(store, feedback, run, now, options.tick_seconds)
        self.reading = ScheduledReading(
            self.progress, ports, max_documents=options.reading_documents,
            limits=options.reading, tick_seconds=options.tick_seconds, resume_read=resume_read,
            max_item_attempts=options.max_item_attempts,
            retry_cooldown_seconds=options.retry_cooldown_seconds,
        )
        self.pages_left = options.metadata_pages
        self.acquires_left = options.acquisitions

    def run_stages(self) -> None:
        stages = {
            "discovering": self._discover, "backlog": self._backlog,
            "acquiring": self._acquire, "reading": self.reading.run_stage, "finalizing": self._finish,
        }
        while self.progress.remaining_seconds() > 0:
            settings = self.store.load()["settings"]
            if not settings["enabled"]:
                break
            if work_scope(settings) != work_scope(self.run["settings"]):
                self._supersede()
                break
            try:
                again = stages[self.run["state"]]()
            except AdmissionStopped:
                break
            except OwnerUnavailable as exc:
                self.progress.record(exc.reason, error=exc)
                self.progress.save()
                break
            if not again:
                break

    @staticmethod
    def _reconcile_roster_members(run: dict, page: dict, *, snapshot_changed: bool) -> None:
        """Apply incremental roster diffs by entity/listing without discarding collected progress."""
        active_members = page.get("active_members")
        active_ids = page.get("active_entity_ids")
        if isinstance(active_members, list) and all(
            isinstance(entry, dict) and isinstance(entry.get("entity_id"), str) for entry in active_members
        ):
            pinned_scopes: set[tuple[str, str]] = set()
            unpinned_entities: set[str] = set()
            for entry in active_members:
                listing = entry.get("listing_id")
                if isinstance(listing, str) and listing:
                    pinned_scopes.add((entry["entity_id"], listing))
                else:
                    unpinned_entities.add(entry["entity_id"])
            run["members"] = [
                member for member in run["members"]
                if member_scope(member) in pinned_scopes or member.get("entity_id") in unpinned_entities
            ]
        elif isinstance(active_ids, list) and all(isinstance(eid, str) for eid in active_ids):
            active_set = set(active_ids)
            run["members"] = [
                member for member in run["members"]
                if member.get("entity_id") in active_set
            ]
        elif snapshot_changed and page.get("next_cursor") is None:
            incoming_scopes = {member_scope(member) for member in page["items"]}
            run["members"] = [
                member for member in run["members"]
                if member_scope(member) in incoming_scopes
            ]

        index_by_scope = {member_scope(member): idx for idx, member in enumerate(run["members"])}
        for member in page["items"]:
            scope = member_scope(member)
            if scope in index_by_scope:
                run["members"][index_by_scope[scope]] = member
            else:
                index_by_scope[scope] = len(run["members"])
                run["members"].append(member)

    def _roster(self) -> bool:
        if self.pages_left == 0:
            return False
        self.pages_left -= 1
        run = self.run
        snapshot, cursor = run["roster_snapshot_id"], run["roster_cursor"]
        roster_timeout = self.progress.timeout(self.options.discovery["timeout_seconds"])
        try:
            if getattr(self.ports, "supports_incremental_roster", False):
                page = cast(Any, self.ports).roster(
                    run["settings"]["roster"], cursor, snapshot,
                    timeout=roster_timeout, known_members=list(run["members"]),
                )
            else:
                page = self.ports.roster(
                    run["settings"]["roster"], cursor, snapshot, timeout=roster_timeout,
                )
        except OwnerUnavailable as exc:
            if exc.reason == "roster_snapshot_changed":
                # Keep already-resolved members so the next attempt can reconcile
                # incrementally instead of discarding collected progress.
                run.update(roster_snapshot_id=None, roster_cursor=None, roster_complete=True)
            raise
        next_cursor = page.get("next_cursor")
        snapshot_changed = snapshot is not None and snapshot != page["snapshot_id"]
        if not snapshot_changed and next_cursor is not None and next_cursor == cursor:
            run.update(roster_snapshot_id=None, roster_cursor=None, roster_complete=True)
            raise OwnerUnavailable("roster_snapshot_changed")
        reasons = self.progress.owner_reasons(page)
        if "roster_complete" not in run:
            run["roster_complete"] = snapshot is None and cursor is None
        if reasons:
            run["roster_complete"] = False
        self._reconcile_roster_members(run, page, snapshot_changed=snapshot_changed)
        run.update(roster_snapshot_id=page["snapshot_id"], roster_cursor=next_cursor)
        if next_cursor is None:
            selected = {member_scope(member) for member in run["members"]}
            ordered = run["work"]
            run["work"] = {}
            for key, work in ordered.items():
                if tuple(work["listing_scope"]) in selected and self._enabled_kind(work):
                    run["work"][key] = work
                else:
                    run["suspended"][key] = work
            if run["suspended"]:
                self.progress.record("pending_outside_current_scope")
        self.progress.record(*reasons, partial=bool(reasons))
        self.progress.save()
        return True

    def _enabled_kind(self, work: dict) -> bool:
        settings = self.run["settings"]
        if work["kind"] == "transcript.acquire":
            return settings["transcripts_enabled"]
        return set(work["document_kinds"]) <= set(_reading_kinds(settings))

    def _min_discover_seconds(self) -> float:
        return tick_tail_grace_seconds(self.options.tick_seconds, self.options.discovery["timeout_seconds"])

    def _discover(self) -> bool:
        run = self.run
        if run["roster_snapshot_id"] is None or run["roster_cursor"] is not None:
            return self._roster()
        if run["discovery_index"] == len(run["members"]):
            settings = run["settings"]
            return self.progress.advance("backlog" if settings["backlog_enabled"] and
                                 settings["reading_level"] != "off" else "acquiring")
        if self.pages_left == 0:
            return False
        member = run["members"][run["discovery_index"]]
        settings = run["settings"]
        kinds = _filing_kinds(settings)
        if not kinds:
            self._next_member()
            self.progress.save()
            return True
        if self.progress.remaining_seconds() < self._min_discover_seconds():
            return False
        self.pages_left -= 1
        groups, group_index = self._current_discovery_groups(member, kinds)
        if group_index >= len(groups):
            self._next_member()
            self.progress.save()
            return True
        group = groups[group_index]
        group_kinds = group["document_kinds"]
        since = group["since_date"]
        scope_keys_by_kind = {
            kind: stable_key([*member_scope(member), member["market"], kind])
            for kind in group_kinds
        }
        cursor = run["discovery_cursor"]
        request = {
            "schema_version": "cwp-incremental-discovery-request/1",
            "identity": member, "source_market": member["market"], "document_kinds": group_kinds,
            "since_date": since, "as_of_date": run["as_of_date"], "cursor": cursor,
            "limits": self.options.discovery,
        }
        request["request_id"] = "sr-discover-" + stable_key(request)[:28]
        try:
            self.progress.admit("discovery", request["request_id"])
            page = self.ports.discover(request, timeout=self.progress.timeout(self.options.discovery["timeout_seconds"]))
        except OwnerUnavailable as exc:
            if exc.reason == "scheduled_tick_deadline":
                self.progress.record(exc.reason, error=exc)
                self.progress.save()
                return False
            # Other discovery groups, companies and already-present originals can still progress.
            self.progress.record(exc.reason, partial=True, error=exc)
            self._next_discovery_group(len(groups))
            self.progress.save()
            return True
        usage = page.get("usage") or {}
        for counter, field in (("metadata_requests", "http_requests"), ("metadata_bytes", "response_bytes")):
            if type(usage.get(field)) is int and usage[field] >= 0:
                run["usage"][counter] += usage[field]
            else:
                run["usage"]["metadata_usage_incomplete"] = True
        failed_kinds = set(run.get("discovery_failed_kinds") or ())
        if "discovery_failed_kinds" not in run and not run.get("discovery_complete", True):
            failed_kinds.update(group_kinds)
        kind_coverage = page.get("kind_coverage")
        if page["coverage"] == "unavailable":
            failed_kinds.update(group_kinds)
        elif isinstance(kind_coverage, dict) and kind_coverage:
            if page["coverage"] != "complete" and all(
                kind_coverage.get(kind) == "complete" for kind in group_kinds
            ):
                failed_kinds.update(group_kinds)
            else:
                for kind in group_kinds:
                    if kind_coverage.get(kind) != "complete":
                        failed_kinds.add(kind)
        elif page["coverage"] != "complete":
            failed_kinds.update(group_kinds)
        for candidate in page["candidates"]:
            ok, failed_kind = self._add_candidate(member, group_kinds, since, candidate)
            if not ok:
                if failed_kind is not None:
                    failed_kinds.add(failed_kind)
                else:
                    failed_kinds.update(group_kinds)
        run["discovery_failed_kinds"] = sorted(failed_kinds)
        # A continuation is independent of coverage. A later complete page
        # cannot erase an explicitly incomplete earlier page from this scope.
        run["discovery_complete"] &= not failed_kinds and page["coverage"] == "complete"
        next_cursor = page.get("next_cursor")
        self.progress.record(*self.progress.owner_reasons(page))
        watermark = None
        if next_cursor is None or next_cursor in run["discovery_cursors"]:
            if next_cursor is None:
                succeeded_keys = [
                    scope_keys_by_kind[kind]
                    for kind in group_kinds
                    if kind not in failed_kinds
                ]
                if succeeded_keys:
                    watermark = dict.fromkeys(succeeded_keys, run["as_of_date"])
            if not (run["discovery_complete"] and next_cursor is None and page["coverage"] == "complete"):
                self.progress.record("discovery_partial", partial=True)
            self._next_discovery_group(len(groups))
        else:
            run["discovery_cursor"] = next_cursor
            run["discovery_cursors"].append(next_cursor)
        self.progress.save(watermarks=watermark)
        return True

    def _since_date_for_kind(
        self, kind: str, scope_key: str, watermarks: dict[str, str], as_of: date,
    ) -> date:
        if scope_key in watermarks:
            since = _subtract_days(date.fromisoformat(watermarks[scope_key]), self.options.overlap_days)
        else:
            days = self.options.lookback_days_by_kind.get(kind, self.options.lookback_days)
            since = _subtract_days(as_of, days)
        return min(as_of, since)

    def _legacy_since_date(self, member: dict, kinds: list[str]) -> str:
        watermarks = self.store.load()["watermarks"]
        as_of = date.fromisoformat(self.run["as_of_date"])
        dates = [
            _subtract_days(date.fromisoformat(watermarks[key]), self.options.overlap_days)
            if key in watermarks else _subtract_days(as_of, self.options.lookback_days)
            for key in (stable_key([*member_scope(member), member["market"], kind]) for kind in kinds)
        ]
        return min(as_of, *dates).isoformat()

    def _discovery_groups(self, member: dict, kinds: list[str]) -> list[dict]:
        watermarks = self.store.load()["watermarks"]
        as_of = date.fromisoformat(self.run["as_of_date"])
        grouped: dict[str, list[str]] = {}
        for kind in kinds:
            scope_key = stable_key([*member_scope(member), member["market"], kind])
            since = self._since_date_for_kind(kind, scope_key, watermarks, as_of).isoformat()
            grouped.setdefault(since, []).append(kind)
        return [{"since_date": since, "document_kinds": group_kinds} for since, group_kinds in grouped.items()]

    def _current_discovery_groups(self, member: dict, kinds: list[str]) -> tuple[list[dict], int]:
        run = self.run
        groups = run.get("discovery_groups")
        group_index = run.get("discovery_group_index", 0)
        if type(group_index) is not int or group_index < 0:
            group_index = 0
        if not isinstance(groups, list) or not groups:
            if run.get("discovery_cursor") is not None:
                groups = [{"since_date": self._legacy_since_date(member, kinds), "document_kinds": list(kinds)}]
            else:
                groups = self._discovery_groups(member, kinds)
            group_index = 0
            run["discovery_groups"] = groups
            run["discovery_group_index"] = group_index
        return groups, group_index

    def _reset_discovery_page_state(self) -> None:
        self.run["discovery_cursor"] = None
        self.run["discovery_complete"] = True
        self.run["discovery_cursors"] = []
        self.run["discovery_failed_kinds"] = []

    def _next_discovery_group(self, total_groups: int) -> None:
        next_group = self.run.get("discovery_group_index", 0) + 1
        if next_group < total_groups:
            self.run["discovery_group_index"] = next_group
            self._reset_discovery_page_state()
        else:
            self._next_member()

    def _next_member(self) -> None:
        self.run["discovery_index"] += 1
        self.run["discovery_group_index"] = 0
        self.run["discovery_groups"] = None
        self._reset_discovery_page_state()

    def _add_candidate(self, identity: dict, kinds: list[str], since: str, candidate: dict) -> tuple[bool, str | None]:
        if not isinstance(candidate, dict):
            self.progress.record("discovery_candidate_scope_unverified")
            return False, None
        bound_scope = candidate.get("identity")
        if bound_scope is not None and (not isinstance(bound_scope, dict) or any(
            bound_scope.get(field) != identity[field] for field in ("entity_id", "listing_id")
        )):
            self.progress.record("discovery_candidate_scope_unverified")
            return False, None
        accession, provider, kind = (candidate.get(field) for field in (
            "provider_document_id", "provider", "document_kind",
        ))
        if (not isinstance(accession, str) or not accession or not isinstance(provider, str)
                or not provider or candidate.get("source_market") != identity["market"]
                or kind not in kinds):
            self.progress.record("discovery_candidate_scope_unverified")
            return False, None
        published = _published_date(candidate)
        if published is None:
            self.progress.record("discovery_publication_unverified")
            return False, kind
        if not since <= published <= self.run["as_of_date"]:
            return True, None
        year, quarter = _period(candidate)
        ref = source_reference(candidate.get("source_ref"))
        scope = [*member_scope(identity), identity["market"]]
        request = self._filing_request(identity, candidate, year, quarter)
        revision = candidate.get("revision_id") if ref is not None else None
        key = stable_key(["filing", *scope, provider, accession, revision])
        self._queue(key, "filing.acquire", request, ref, member_scope(identity), [kind])
        call_period = kind == "quarterly_report" or candidate.get("transcript_period_verified") is True
        if (self.run["settings"]["transcripts_enabled"] and call_period
                and year is not None and quarter in (1, 2, 3, 4)):
            key = stable_key(["transcript", *scope, year, quarter])
            request = {
                "schema_version": "ff-transcript-request/1", "identity": identity,
                "as_of_date": self.run["as_of_date"], "fiscal_year": year, "fiscal_quarter": quarter,
                "intent": "fetch_if_missing", "acquisition_limits": self.options.acquisition,
            }
            self._queue(key, "transcript.acquire", request, None, member_scope(identity), [])
        return True, None

    def _filing_request(self, identity: dict, candidate: dict, year: int | None,
                        quarter: int | None) -> dict:
        request = {
            "schema_version": "2.0", "company_query": identity["ticker"], "market": identity["market"],
            "as_of_date": self.run["as_of_date"], "document_kind": candidate["document_kind"],
            "provider": candidate["provider"], "provider_document_id": candidate["provider_document_id"],
            "filing_intent": "fetch_if_missing", "acquisition_limits": self.options.acquisition,
            "mode": "exact" if year is not None else "latest_as_of",
        }
        if identity.get("exchange"):
            request["exchange"] = identity["exchange"]
        if year is not None:
            request["fiscal_year"] = year
        if quarter in (1, 2, 3, 4) and candidate["document_kind"] == "quarterly_report":
            request["fiscal_period"] = f"Q{quarter}"
        return request

    def _queue(self, key: str, kind: str | None, request: dict | None, ref: dict | None,
               scope: tuple[str, str], document_kinds: list[str]) -> None:
        work = self.run["work"]
        existing = work.get(key)
        if existing is not None:
            # A later discovered verified ref can satisfy unloaded work. An
            # already attempted acquisition still reconciles its native job.
            if (ref is not None and not existing.get("acquire_run")
                    and not existing.get("owner_job_id") and existing["acquire_state"] == "pending"):
                existing.update(source_ref=ref, acquire_state="ready")
                self.run["counts"]["reused"] += 1
            return
        work[key] = {"kind": kind, "request": request, "source_ref": ref, "listing_scope": list(scope),
                     "document_kinds": document_kinds,
                     "acquire_state": "ready" if ref is not None else "pending"}
        if kind is not None:
            self.run["counts"]["candidates"] += 1
        if ref is not None:
            self.run["counts"]["reused"] += 1

    def _backlog(self) -> bool:
        run = self.run
        if run["backlog_index"] == len(run["members"]):
            return self.progress.advance("acquiring")
        kinds = _reading_kinds(run["settings"])
        if not kinds:
            return self.progress.advance("acquiring")
        if self.pages_left == 0:
            return False
        self.pages_left -= 1
        member = run["members"][run["backlog_index"]]
        cursor = run["backlog_cursor"]
        try:
            result = self.ports.backlog({
                "schema_version": "cwp-incremental-backlog-request/1",
                "identity": member, "reading_level": run["settings"]["reading_level"],
                "document_kinds": kinds,
                "since_date": _subtract_days(
                    date.fromisoformat(run["as_of_date"]), self.options.lookback_days,
                ).isoformat(),
                "as_of_date": run["as_of_date"], "cursor": cursor,
                "limits": self.options.reading,
            }, timeout=self.progress.timeout(self.options.reading["timeout_seconds"]))
            incomplete = result.get("coverage") in ("partial", "unavailable")
            self.progress.record(*self.progress.owner_reasons(result), partial=incomplete)
            refs_in_work = {source_reference_key(work["source_ref"]) for work in run["work"].values()
                            if work["source_ref"] is not None}
            for value in result["sources"]:
                ref = source_reference(value)
                if ref is None:
                    self.progress.record("backlog_source_unverified", partial=True)
                elif source_reference_key(ref) not in refs_in_work:
                    self._queue("backlog-" + source_reference_key(ref), None, None, ref, member_scope(member), kinds)
            next_cursor = result.get("next_cursor")
        except OwnerUnavailable as exc:
            self.progress.record(exc.reason, partial=True, error=exc)
            next_cursor = None
        if next_cursor is None or next_cursor in run["backlog_cursors"]:
            if next_cursor is not None:
                self.progress.record("backlog_cursor_repeated", partial=True)
            run["backlog_index"] += 1
            run["backlog_cursors"] = []
            next_cursor = None
        else:
            run["backlog_cursors"].append(next_cursor)
        run["backlog_cursor"] = next_cursor
        self.progress.save()
        return True

    def _min_acquire_seconds(self) -> float:
        return tick_tail_grace_seconds(self.options.tick_seconds, self.options.acquisition["timeout_seconds"])

    def _acquire_retry_ready(self, work: dict) -> bool:
        if work.get("acquire_retry_run") != self.run["run_id"]:
            return True
        return self.progress.retry_ready(work.get("acquire_next_retry_at"))

    def _schedule_acquire_retry(self, work: dict) -> bool:
        """Increment per-run attempt count; return True when another retry in this slot is allowed."""
        run_id = self.run["run_id"]
        if work.get("acquire_retry_run") != run_id:
            work["acquire_retry_run"] = run_id
            work["acquire_attempts"] = 0
        work["acquire_attempts"] = int(work.get("acquire_attempts") or 0) + 1
        if work["acquire_attempts"] < self.options.max_item_attempts:
            work["acquire_next_retry_at"] = self.progress.utc_after(self.options.retry_cooldown_seconds)
            work.pop("acquire_run", None)
            return True
        work["acquire_run"] = run_id
        work.pop("acquire_next_retry_at", None)
        return False

    def _acquire(self) -> bool:
        run = self.run
        unresolved = [
            (key, work) for key, work in run["work"].items()
            if work["acquire_state"] == "pending" and work.get("acquire_run") != run["run_id"]
        ]
        if not unresolved:
            if run["settings"]["reading_level"] == "off":
                return self.progress.advance("finalizing")
            return self.progress.advance("reading")
        pending = next(
            ((key, work) for key, work in unresolved if self._acquire_retry_ready(work)),
            None,
        )
        if pending is None:
            return False
        if self.acquires_left == 0:
            return False
        if self.progress.remaining_seconds() < self._min_acquire_seconds():
            return False
        self.acquires_left -= 1
        key, work = pending
        # Work and its native idempotency key are already durable before this call.
        try:
            self.progress.admit("acquisition", "sr-source-" + key)
            job = self.ports.acquire("sr-source-" + key, work["kind"], work["request"],
                                     timeout=self.progress.timeout(self.options.acquisition["timeout_seconds"]),
                                     run_id=run["run_id"])
        except OwnerUnavailable as exc:
            if self._schedule_acquire_retry(work):
                self.progress.record(exc.reason)
            else:
                self.progress.record(exc.reason, partial=True, error=exc)
            self.progress.save()
            return True
        work["owner_job_id"] = job["owner_job_id"]
        cost = job.get("cost")
        self.progress.observe_usage("acquisition_jobs", job["owner_job_id"], {
            "cost_state": job.get("cost_state"),
            "cost_usd": cost.get("value") if isinstance(cost, dict) else None,
        })
        result = job.get("result") or {}
        ref = source_reference(result.get("source_ref"))
        if job["status"] == "succeeded" and ref is not None:
            done = "downloaded" if result.get("downloads") and not job.get("reused_job") else "reused"
            run["counts"][done] += 1
            work["acquire_run"] = run["run_id"]
            work.pop("acquire_next_retry_at", None)
            work.update(source_ref=ref, acquire_state="ready")
        elif job["status"] in ("failed", "cancelled", "succeeded"):
            raw_error = job.get("error")
            error_info: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
            reason = error_info.get("code") or result.get("reason") or "acquisition_failed"
            safe_retry = bool(job.get("safe_retry"))
            transient = safe_retry and error_info.get("retryable") is not False
            if transient and self._schedule_acquire_retry(work):
                work["acquire_state"] = "pending"
                self.progress.record(reason)
            else:
                work["acquire_run"] = run["run_id"]
                work.pop("acquire_next_retry_at", None)
                run["counts"]["failed"] += 1
                work["acquire_state"] = "pending" if safe_retry else "failed"
                self.progress.record(reason, partial=True, item=key, stage="acquisition")
        else:
            work["acquire_run"] = run["run_id"]
            work.pop("acquire_next_retry_at", None)
            self.progress.record("acquisition_pending" if ref is None else "acquisition_unconfirmed", partial=True)
        self.progress.save()
        return True

    def _retained_suspended(self) -> dict:
        run = self.run
        suspended = run["suspended"]
        if not suspended:
            return {}
        if not (
            run.get("roster_complete") is True
            and run.get("roster_snapshot_id") is not None
            and run.get("roster_cursor") is None
        ):
            return dict(suspended)
        return {
            key: work for key, work in suspended.items()
            if _is_unresolved_paid_work(work)
        }

    def _supersede(self) -> None:
        run = self.run
        self.progress.record("settings_scope_changed")
        run["state"] = "superseded"
        remaining = {key: work for key, work in run["work"].items() if work["acquire_state"] == "pending"
                     or work["acquire_state"] == "ready" and work.get("read_state") not in READ_FINISHED}
        retained = self._retained_suspended()
        run["counts"]["pending"] = len(remaining) + len(retained)
        self.progress.finish({**retained, **remaining})

    def _finish(self) -> bool:
        run = self.run
        pending = {
            key: work for key, work in run["work"].items()
            if work["acquire_state"] == "pending" or work.get("read_state") == "deferred"
        }
        retained = self._retained_suspended()
        run["counts"]["pending"] = len(pending)
        run["state"] = "partial" if pending or run["partial"] else "completed"
        self.progress.finish({**retained, **pending})
        return False


def run_tick(
    store: RefreshState, ports: RefreshOwners, options: Deployment, *,
    now: datetime, feedback: RefreshObservation, resume_read: ResumeExistingRead | None = None,
) -> None:
    """Continue one owned slot using only its declared capabilities."""
    state = store.load()
    if not state["settings"]["enabled"]:
        return
    slot = due_slot(state["settings"]["cadence"], now)
    if state["current"] is None and slot_consumed(state["last_slot"], slot, state["settings"]):
        return
    with store.execution():
        current = store.begin(slot, state["revision"], now)
        if current is not None:
            _Refresh(store, ports, options, current, now, feedback, resume_read).run_stages()
