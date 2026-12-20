"""Scheduled slot checkpoints, usage and dispatch deadlines."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import time

from filing_fetch.refresh.ff_refresh_contracts import OwnerUnavailable
from filing_fetch.refresh.ff_refresh_policy import TERMINAL_RUN_STATES, active_pending_count, utc_text

from .refresh_ports import RefreshObservation, RefreshState

TICK_TAIL_GRACE_SECONDS = 15.0


def tick_tail_grace_seconds(tick_seconds: float, timeout_seconds: float) -> float:
    """Small fixed tail grace margin, capped for short sub-minute ticks."""
    return min(TICK_TAIL_GRACE_SECONDS, float(timeout_seconds), float(tick_seconds) * 0.25)


class AdmissionStopped(Exception):
    """A settings change prevented work from being admitted."""


class RefreshProgress:
    """Keep the same slot coordinated across the scheduler's stages."""

    def __init__(
        self, store: RefreshState, feedback: RefreshObservation, run: dict,
        now: datetime, tick_seconds: float,
    ) -> None:
        self.run = run
        self.__store = store
        self.__feedback = feedback
        self.__now = now
        self.__started_monotonic = time.monotonic()
        self.__deadline = self.__started_monotonic + tick_seconds
        self.__unoffered_failures: list[str] = []

    def current_utc(self) -> datetime:
        elapsed = max(0.0, time.monotonic() - self.__started_monotonic)
        return (self.__now + timedelta(seconds=elapsed)).astimezone(timezone.utc)

    def _current_utc_text(self) -> str:
        return utc_text(self.current_utc())

    def utc_after(self, seconds: float) -> str:
        return utc_text(self.current_utc() + timedelta(seconds=max(0.0, float(seconds))))

    def retry_ready(self, next_retry_at: object) -> bool:
        if not isinstance(next_retry_at, str) or not next_retry_at:
            return True
        try:
            target = datetime.fromisoformat(next_retry_at.replace("Z", "+00:00"))
        except ValueError:
            return True
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return self.current_utc() >= target.astimezone(timezone.utc)

    def _sync_live_pending(self) -> None:
        if self.run.get("state") in TERMINAL_RUN_STATES:
            return
        counts = self.run.get("counts")
        if isinstance(counts, dict) and "pending" in counts and isinstance(self.run.get("work"), dict):
            counts["pending"] = active_pending_count(self.run)

    def remaining_seconds(self) -> float:
        return self.__deadline - time.monotonic()

    def finish(self, pending: dict) -> None:
        self.run["updated_at"] = self._current_utc_text()
        self.__store.finish(self.run, pending)
        self.__feedback.offer_terminal(self.run)

    def record(self, *reasons: str, partial: bool = False, error=None, item=None, stage=None) -> None:
        if partial or error is not None:
            action = self.run.get("active_action") or {}
            reference = item or action.get("reference") or self.run["run_id"]
            phase = stage or action.get("stage") or self.run["state"]
            for reason in reasons:
                key = self.__feedback.retain_failure(
                    self.run, reason=reason, reference=reference, stage=phase, error=error,
                )
                if key is not None:
                    self.__unoffered_failures.append(key)
        self.run["reason_codes"] = list(dict.fromkeys([*self.run["reason_codes"], *reasons]))
        self.run["partial"] |= partial

    def owner_reasons(self, result: dict) -> list[str]:
        reasons = result.get("reason_codes")
        return [value for value in reasons if isinstance(value, str)] if isinstance(reasons, list) else []

    def observe_usage(self, kind: str, owner_id: str, reported: object) -> None:
        if not isinstance(reported, dict):
            return
        counts = ("model_requests", "model_attempts", "tokens", "estimated_micro_usd",
                  "unknown_reservations", "unsettled_reservations")
        snapshot: dict[str, int | str] = {
            name: reported[name] for name in counts
            if type(reported.get(name)) is int and reported[name] >= 0
        }
        state = reported.get("cost_state")
        if state in ("known", "settled", "unknown", "not_applicable"):
            snapshot["cost_state"] = state
        amount = reported.get("cost_usd")
        if isinstance(amount, str):
            try:
                dollars = Decimal(amount)
            except InvalidOperation:
                pass
            else:
                if dollars.is_finite() and dollars >= 0:
                    snapshot["cost_usd"] = amount
        if snapshot:
            usage = self.run["usage"]
            # Native values are cumulative snapshots of the same owner run/job.
            usage.setdefault(kind, {}).setdefault(owner_id, {}).update(snapshot)
            usage["owner_cost_unknown"] = sum(
                value.get("cost_state") == "unknown"
                for group in ("acquisition_jobs", "reading_runs")
                for value in usage.get(group, {}).values()
            )

    def mark_read_cost_unknown(self, owner_id: str) -> None:
        existing = self.run["usage"].get("reading_runs", {}).get(owner_id, {})
        if existing.get("cost_state") not in ("known", "settled", "not_applicable"):
            self.observe_usage("reading_runs", owner_id, {"cost_state": "unknown"})

    def checkpoint(self, *, watermarks: dict[str, str] | None = None) -> None:
        self.run["updated_at"] = self._current_utc_text()
        self._sync_live_pending()
        self.__store.checkpoint(self.run, watermarks=watermarks)
        if self.__unoffered_failures:
            self.__feedback.offer_failures(self.run, tuple(self.__unoffered_failures))
            self.__unoffered_failures.clear()

    def save(self, *, watermarks: dict[str, str] | None = None) -> None:
        self.run["active_action"] = None
        self.checkpoint(watermarks=watermarks)

    def admit(self, stage: str, reference: str) -> None:
        if not self.__store.admit(self.run, stage, reference, self._current_utc_text()):
            raise AdmissionStopped()

    def advance(self, stage: str) -> bool:
        self.run["state"] = stage
        self.save()
        return True

    def timeout(self, cap: float) -> float:
        remaining = self.remaining_seconds()
        if remaining <= 0:
            raise OwnerUnavailable("scheduled_tick_deadline")
        return min(cap, remaining)
