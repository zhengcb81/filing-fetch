"""Read-only status recovery and bounded document reading for scheduled slots."""

from __future__ import annotations

from secrets import token_hex

from filing_fetch.refresh.ff_refresh_contracts import OwnerUnavailable, ReadingResumeRefused
from filing_fetch.refresh.ff_refresh_policy import READ_FINISHED, work_scope
from filing_fetch.domain.refresh_sources import member_scope, source_reference, source_reference_key

from .refresh_ports import RefreshReadOwner, ResumeExistingRead
from .refresh_progress import RefreshProgress, tick_tail_grace_seconds


class ScheduledReading:
    """Recover original request identities before asking the reading owner to run."""

    def __init__(
        self, progress: RefreshProgress, owner: RefreshReadOwner, *,
        max_documents: int, limits: dict, tick_seconds: float,
        resume_read: ResumeExistingRead | None = None,
        max_item_attempts: int = 3,
        retry_cooldown_seconds: float = 900.0,
    ) -> None:
        self.__progress = progress
        self.__owner = owner
        self.__resume_read = resume_read
        self.__reads_left = max_documents
        self.__limits = limits
        self.__tick_seconds = float(tick_seconds)
        self.__max_item_attempts = max(1, int(max_item_attempts))
        self.__retry_cooldown_seconds = max(0.0, float(retry_cooldown_seconds))

    def _min_read_seconds(self, *, local: bool) -> float:
        del local
        return tick_tail_grace_seconds(self.__tick_seconds, self.__limits["timeout_seconds"])

    def _retry_ready(self, work: dict) -> bool:
        if work.get("read_retry_run") != self.__progress.run["run_id"]:
            return True
        return self.__progress.retry_ready(work.get("read_next_retry_at"))

    def _has_local_retries_left(self, group: list[dict]) -> bool:
        run_id = self.__progress.run["run_id"]
        return any(
            (int(work.get("read_attempts") or 0) if work.get("read_retry_run") == run_id else 0) + 1
            < self.__max_item_attempts
            for work in group
        )

    def _schedule_local_retry(self, work: dict) -> bool:
        run_id = self.__progress.run["run_id"]
        if work.get("read_retry_run") != run_id:
            work["read_retry_run"] = run_id
            work["read_attempts"] = 0
        work["read_attempts"] = int(work.get("read_attempts") or 0) + 1
        if work["read_attempts"] < self.__max_item_attempts:
            work["read_next_retry_at"] = self.__progress.utc_after(self.__retry_cooldown_seconds)
            return True
        work["read_attempt"] = run_id
        work.pop("read_next_retry_at", None)
        return False

    def _yield_before_unadmitted_batch(
        self, batch: dict, *, local: bool, interrupted: bool, prior_attempt: bool,
        paid_recovery: bool, status_only: bool,
    ) -> bool:
        return (
            batch.get("dispatch_admitted") is False
            and not interrupted
            and not prior_attempt
            and not paid_recovery
            and not status_only
            and self.__progress.remaining_seconds() < self._min_read_seconds(local=local)
        )

    def run_stage(self) -> bool:
        run = self.__progress.run
        unresolved = [work for work in run["work"].values() if work["acquire_state"] == "ready"
                      and work.get("read_state") not in READ_FINISHED
                      and work.get("read_attempt") != run["run_id"]]
        if not unresolved:
            return self.__progress.advance("finalizing")
        eligible = [work for work in unresolved if self._retry_ready(work)]
        if not eligible:
            return False
        if self.__reads_left == 0:
            return False
        # A suspended paid group must retain its original ID. A suspended
        # local group cannot bind a new alias back into an obsolete batch.
        saved_groups = {
            source_reference_key(work["source_ref"]): batch for work in run["suspended"].values()
            if (batch := work.get("reading_batch")) is not None and batch["request"]["reading_level"] == "summary"
        }
        saved_groups.update({source_reference_key(work["source_ref"]): batch for work in eligible
                             if (batch := work.get("reading_batch")) is not None})
        for work in eligible:
            if work.get("reading_batch") is None:
                batch = saved_groups.get(source_reference_key(work["source_ref"]))
                if batch is not None:
                    work["reading_batch"] = batch
        active = run["reading_batch"]
        if active is None:
            saved = eligible[0].get("reading_batch")
            if saved is None:
                level = run["settings"]["reading_level"]
                if self.__progress.remaining_seconds() < self._min_read_seconds(local=(level == "local")):
                    return False
                saved = self._new_read_batch(eligible)
            else:
                saved_request = saved["request"]
                saved_keys = {source_reference_key(source) for source in saved_request["sources"]}
                saved_local = saved_request["reading_level"] == "local"
                saved_group = [
                    work for work in eligible
                    if (work.get("reading_batch") == saved or work.get("reading_batch") is None)
                    and source_reference_key(work["source_ref"]) in saved_keys
                ]
                saved_interrupted = (run.get("active_action") or {}).get("reference") == saved_request["run_id"]
                saved_prior_attempt = any(work.get("read_attempt") for work in saved_group)
                saved_paid_recovery = not saved_local and (
                    saved.get("dispatch_admitted") is not False or saved_interrupted or saved_prior_attempt
                )
                saved_status_only = not saved_local and not self._same_read_range(saved)
                if self._yield_before_unadmitted_batch(
                    saved, local=saved_local, interrupted=saved_interrupted,
                    prior_attempt=saved_prior_attempt, paid_recovery=saved_paid_recovery,
                    status_only=saved_status_only,
                ):
                    return False
            run["reading_batch"] = active = saved
            group_keys = {source_reference_key(source) for source in active["request"]["sources"]}
            for work in eligible:
                if (work.get("reading_batch") is None
                        and source_reference_key(work["source_ref"]) in group_keys):
                    work["reading_batch"] = active
            self.__progress.save()
        request = active["request"]
        keys = {source_reference_key(source) for source in request["sources"]}
        local = request["reading_level"] == "local"
        same_scope = self._same_read_range(active)
        if not same_scope:
            self.__progress.record("reading_scope_changed")
        group = [work for work in eligible if work.get("reading_batch") == active
                 and source_reference_key(work["source_ref"]) in keys]
        if local and not same_scope:
            for work in group:
                work["reading_batch"] = None
            run["reading_batch"] = None
            self.__progress.save()
            return True
        interrupted = (run.get("active_action") or {}).get("reference") == request["run_id"]
        prior_attempt = any(work.get("read_attempt") for work in group)
        # Paid summary recovery keeps read_status / resume_read / cost-unknown
        # guards; free local reading skips multi-RPC recovery and re-runs directly.
        paid_recovery = not local and (
            active.get("dispatch_admitted") is not False or interrupted or prior_attempt
        )
        status_only = not local and not same_scope
        if self._yield_before_unadmitted_batch(
            active, local=local, interrupted=interrupted, prior_attempt=prior_attempt,
            paid_recovery=paid_recovery, status_only=status_only,
        ):
            return False
        if paid_recovery:
            self.__progress.mark_read_cost_unknown(request["run_id"])
        try:
            items = self._read_owner_receipt(
                active, keys, local=local, status_only=status_only,
                check_status=not local and (interrupted or prior_attempt or paid_recovery),
                paid_recovery=paid_recovery,
            )
        except OwnerUnavailable as exc:
            if self.__progress.remaining_seconds() <= 0:
                self.__progress.record(exc.reason, error=exc)
                if not local:
                    # A later tick must read back the same admitted paid owner run.
                    # Discarding it here could delay recovery until the next slot.
                    self.__progress.checkpoint()
                else:
                    run["reading_batch"] = None
                    self.__progress.save()
                return False
            if local and self._has_local_retries_left(group):
                self.__progress.record(exc.reason)
            else:
                self.__progress.record(exc.reason, error=exc)
            items = {}
        # Discovery and backlog can hold different work rows for one exact
        # original. Keep every row's result while counting the source once,
        # including when an alias was already completed before a restart.
        counted = {source_reference_key(work["source_ref"])
                   for work in (*run["work"].values(), *run["suspended"].values())
                   if work.get("read_attempt") == run["run_id"] and work.get("read_state") in READ_FINISHED}
        any_finished = False
        deferred_works: list[dict] = []
        for work in group:
            key = source_reference_key(work["source_ref"])
            item = items.get(key, {})
            status = self._read_state(item)
            retryable_local_failure = local and status == "failed" and item.get("retryable") is True
            if status is not None and not retryable_local_failure:
                work["read_attempt"] = run["run_id"]
                work.pop("read_next_retry_at", None)
                work.update(read_state=status, result_ref=item.get("result_ref"))
                any_finished = True
                if key not in counted:
                    run["counts"][status] += 1
                    counted.add(key)
                self.__progress.record(*(self.__progress.owner_reasons(item) or (["reading_failed"] if status == "failed" else [])),
                             partial=status == "failed", item=key, stage="reading")
            else:
                work["read_state"] = "deferred"
                deferred_works.append(work)
                if local and self._schedule_local_retry(work):
                    self.__progress.record(*self.__progress.owner_reasons(item), "reading_pending")
                else:
                    work["read_attempt"] = run["run_id"]
                    work.pop("read_next_retry_at", None)
                    self.__progress.record(*self.__progress.owner_reasons(item), "reading_pending", partial=True, item=key, stage="reading")
        if local and any_finished and deferred_works:
            for work in deferred_works:
                work["reading_batch"] = None
        run["reading_batch"] = None
        self.__progress.save()
        return True

    def _read_owner_receipt(self, batch, keys, *, local, status_only, check_status, paid_recovery):
        request = batch["request"]

        def timeout() -> float:
            return self.__progress.timeout(self.__limits["timeout_seconds"])

        def items_of(response: dict) -> dict:
            self.__progress.observe_usage("reading_runs", request["run_id"], response.get("usage"))
            self.__progress.record(*self.__progress.owner_reasons(response))
            items = {}
            for item in response["items"]:
                ref = source_reference(item.get("source_ref")) if isinstance(item, dict) else None
                if ref is not None and source_reference_key(ref) in keys:
                    items[source_reference_key(ref)] = item
            return items

        def read_status() -> dict:
            return items_of(self.__owner.read_status(request["run_id"], timeout=timeout()))

        if status_only:
            return read_status()
        recovered = {}
        if check_status:
            try:
                recovered = read_status()
            except OwnerUnavailable as exc:
                self.__progress.record(exc.reason, error=exc)
            else:
                if all(self._read_state(recovered.get(key, {})) is not None for key in keys):
                    return recovered
        dispatch = self.__resume_read if paid_recovery else self.__owner.read
        if dispatch is None:
            return recovered
        timeout()
        if request["reading_level"] == "summary" and not paid_recovery:
            self._mark_dispatch_admitted(batch)
            self.__progress.mark_read_cost_unknown(request["run_id"])
        self.__progress.admit("reading", request["run_id"])
        if not paid_recovery:
            self.__reads_left = max(0, self.__reads_left - len(keys))
        try:
            response = dispatch(request, timeout=timeout())
            if response is None:
                return recovered
            if paid_recovery:
                self.__reads_left = max(0, self.__reads_left - len(keys))
            return {**recovered, **items_of(response)}
        except ReadingResumeRefused as exc:
            self.__progress.record(exc.reason, error=exc)
            return recovered
        except OwnerUnavailable as exc:
            if local:
                raise
            if paid_recovery:
                self.__reads_left = max(0, self.__reads_left - len(keys))
            self.__progress.record(exc.reason, error=exc)
            try:
                return {**recovered, **read_status()}
            except OwnerUnavailable as status_error:
                if not recovered or self.__progress.remaining_seconds() <= 0:
                    raise
                self.__progress.record(status_error.reason, error=status_error)
                return recovered

    def _mark_dispatch_admitted(self, active: dict) -> None:
        active["dispatch_admitted"] = True
        run = self.__progress.run
        # JSON recovery can have made distinct copies of one frozen batch.
        # Carry admission with every alias before _supersede can move it.
        for work in (*run["work"].values(), *run["suspended"].values()):
            batch = work.get("reading_batch")
            if batch is not None and batch.get("request") == active["request"]:
                batch["dispatch_admitted"] = True

    def _read_state(self, item: dict) -> str | None:
        status = item.get("state")
        if status in ("read", "summarized") and not item.get("result_ref"):
            self.__progress.record("reading_result_reference_missing")
            return None
        return status if isinstance(status, str) and status in READ_FINISHED else None

    def _new_read_batch(self, eligible: list[dict]) -> dict:
        pending = [work for work in eligible if work.get("reading_batch") is None]
        unique = {source_reference_key(work["source_ref"]): work["source_ref"] for work in pending}
        level = self.__progress.run["settings"]["reading_level"]
        max_sources = min(
            self.__reads_left, self.__limits.get("max_sources", self.__reads_left),
        )
        sources = list(unique.values())[:max_sources]
        keys = {source_reference_key(ref) for ref in sources}
        return {
            "request": {
                "schema_version": "cwp-incremental-read-request/1",
                # Independent state directories can have the same clock,
                # slot revision and sources. Freeze this ID before dispatch.
                "run_id": "sr-read-" + token_hex(12),
                "reading_level": level, "sources": sources,
                "limits": {**self.__limits, "max_sources": len(sources)},
            },
            "dispatch_admitted": False,
            "listing_scopes": [work["listing_scope"] for work in pending if source_reference_key(work["source_ref"]) in keys],
            "scope": work_scope(self.__progress.run["settings"]),
        }

    def _same_read_range(self, active: dict) -> bool:
        allowed = {member_scope(member) for member in self.__progress.run["members"]}
        return (active["scope"] == work_scope(self.__progress.run["settings"])
                and all(tuple(member) in allowed for member in active["listing_scopes"]))
