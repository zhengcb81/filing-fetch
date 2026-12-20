"""Unit and integration tests for Batch 1 (over-gating cleanup) and Batch 2 (WAL SQLite & job_index)."""

from __future__ import annotations

from datetime import timedelta
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.jobs.ff_job_contracts import (
    FF_JOB_SCHEMA_VERSION,
    FFJobError,
    allowed_actions_for,
    declared_free_source,
    retry_eligible,
)
from filing_fetch.jobs.ff_job_runner import act, run_job
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.transport.ff_persistence import atomic_write_json
from filing_fetch.transport.ff_provider_cause import condition_cause
from filing_fetch.refresh.ff_refresh_contracts import Deployment, OwnerUnavailable
from filing_fetch.refresh.ff_refresh_feedback import refresh_feedback_identity
from filing_fetch.refresh.ff_refresh_owners import OwnerPorts
from filing_fetch.refresh.ff_refresh_policy import due_slot
from filing_fetch.refresh.ff_refresh_runner import run_tick
from filing_fetch.refresh.ff_refresh_store import COUNTS, RefreshStore
from filing_fetch.usecases.scheduled_reconcile import lookup_refresh_observation
from test_refresh_runner import IDENTITY, SOURCE, TIME, Owners, _settings
from test_scheduled_refresh import SCRIPT


_FREE_FILING_REQUEST = {
    "schema_version": "2.0",
    "company_query": "Apple Inc.",
    "document_kind": "annual_report",
    "fiscal_year": 2025,
    "as_of_date": "2026-07-18",
    "filing_intent": "fetch_if_missing",
    "mode": "exact",
    "acquisition_limits": {"max_bytes": 20_000_000, "timeout_seconds": 120, "max_cost_usd": "0.00"},
}

_PAID_FILING_REQUEST = {
    **_FREE_FILING_REQUEST,
    "acquisition_limits": {"max_bytes": 20_000_000, "timeout_seconds": 120, "max_cost_usd": "0.50"},
}

_CANDIDATE_HANDLE = {
    "request_id": "req-1",
    "document_id": "doc-1",
    "source_id": "src-1",
    "title": "Annual Report",
    "published_date": "2025-10-01",
    "content_sha256": "a" * 64,
    "snapshot_sha256": "a" * 64,
    "byte_size": 10,
    "mime_type": "application/pdf",
    "capture_ready": True,
    "document_kind": "annual_report",
    "fiscal_year": 2025,
    "resolution_outcome": "downloaded_new",
    "download_events": 1,
    "source_ref": {
        "schema_version": "2.0",
        "document_id": "doc-1",
        "source_id": "src-1",
        "content_sha256": "a" * 64,
        "byte_size": 10,
        "mime_type": "application/pdf",
    },
}


def _submit_job(store: JobStore, *, kind: str, request: dict, key: str, command_id: str = "cmd-1") -> dict:
    record, _ = store.create_job(
        {
            "schema_version": FF_JOB_SCHEMA_VERSION,
            "command_id": command_id,
            "kind": kind,
            "idempotency_key": key,
            "request": request,
        },
        command_id=command_id,
    )
    return record


# ---------------------------------------------------------------------------
# Batch 1.1: Free-source status="unknown" retry trap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["producer_deadline_exceeded", "producer_transport_failure"])
def test_free_source_transport_timeout_lands_failed_and_allows_retry(tmp_path, reason):
    store = JobStore(tmp_path / "jobs")
    record = _submit_job(store, kind="filing.acquire", request=dict(_FREE_FILING_REQUEST), key=f"free-{reason}")
    code, cause = condition_cause("ensure", reason)

    with patch(
        "filing_fetch.composition.resolve_filing",
        side_effect=FilingFetchError("interrupted free ensure", code=code, upstream_cause=cause),
    ):
        failed, executed = run_job(store, record["owner_job_id"], config_path=None, timeout_seconds=60)

    assert executed is True
    assert declared_free_source(failed) is True
    assert failed["status"] == "failed"
    assert failed["status_known"] is True
    assert failed["error"]["retryable"] is True
    assert allowed_actions_for(failed) == ["retry"]

    queued, replayed = act(store, record["owner_job_id"], action="retry", idempotency_key="retry-1")
    assert replayed is False and queued["status"] == "queued"

    envelope = {
        "schema_version": "2.0",
        "status": "source_candidate",
        "filing": {
            "resolution_outcome": "downloaded_new",
            "download_events": 1,
            "source_ref": _CANDIDATE_HANDLE["source_ref"],
        },
        "acquisition_observation": {
            "schema_version": "acquisition-observation/1",
            "usage_scope": "operation",
            "outcome": "downloaded_new",
            "provider_started": True,
            "usage_complete": True,
            "wire_usage_complete": True,
            "http_exchanges_complete": True,
            "wire_body_bytes": 10,
            "entity_body_bytes": 10,
            "http_exchanges": 1,
            "cost_usd": "0.00",
            "http_observation": None,
        },
    }
    with patch("filing_fetch.jobs.ff_job_engines.run_filing", return_value=(envelope, {"calls": 1, "downloads": 1})):
        succeeded, executed2 = run_job(store, record["owner_job_id"], config_path=None, timeout_seconds=60)
    assert executed2 is True
    assert succeeded["status"] == "succeeded"
    assert succeeded["attempts"] == 2


def test_free_source_transcript_incomplete_receipt_lands_failed_retryable(tmp_path):
    store = JobStore(tmp_path / "jobs")
    request = {
        "schema_version": "ff-transcript-request/1",
        "identity": IDENTITY,
        "as_of_date": "2026-11-23",
        "fiscal_year": 2026,
        "fiscal_quarter": 3,
        "intent": "fetch_if_missing",
        "acquisition_limits": {"max_bytes": 1_000_000, "timeout_seconds": 30, "max_cost_usd": "0.00"},
    }
    record = _submit_job(store, kind="transcript.acquire", request=request, key="free-tr")
    envelope = {
        "status": "provider_timeout",
        "reason": "provider_timeout",
        "retryable": True,
        "provider_started": True,
        "provider_usage_complete": False,
    }
    with patch("filing_fetch.jobs.ff_job_engines.fetch_standalone_transcript", return_value=envelope):
        failed, _ = run_job(store, record["owner_job_id"], config_path=None, timeout_seconds=60)
    assert failed["status"] == "failed"
    assert failed["status_known"] is True
    assert failed["error"]["retryable"] is True
    assert allowed_actions_for(failed) == ["retry"]


def test_paid_job_incomplete_receipt_still_lands_unknown_and_blocks_retry(tmp_path):
    store = JobStore(tmp_path / "jobs")
    record = _submit_job(store, kind="filing.acquire", request=dict(_PAID_FILING_REQUEST), key="paid-timeout")
    code, cause = condition_cause("ensure", "producer_deadline_exceeded")

    with patch(
        "filing_fetch.composition.resolve_filing",
        side_effect=FilingFetchError("interrupted paid ensure", code=code, upstream_cause=cause),
    ):
        landed, _ = run_job(store, record["owner_job_id"], config_path=None, timeout_seconds=60)

    assert declared_free_source(landed) is False
    assert landed["status"] == "unknown"
    assert landed["status_known"] is False
    assert landed["error"]["retryable"] is False
    assert allowed_actions_for(landed) == ["reconcile"]
    with pytest.raises(FFJobError):
        act(store, record["owner_job_id"], action="retry", idempotency_key="r-paid")


@pytest.mark.parametrize("companion", [
    {"intent": "fetch_if_missing", "fiscal_year": 2025, "fiscal_quarter": 4,
     "acquisition_limits": {"max_bytes": 1000, "timeout_seconds": 30, "max_cost_usd": "0.10"}},
    {"intent": "fetch_if_missing", "fiscal_year": 2025, "fiscal_quarter": 4},
])
def test_free_filing_with_paid_or_uncapped_companion_is_not_declared_free(companion):
    record = {
        "kind": "filing.acquire",
        "attempts": 1,
        "request": {**_FREE_FILING_REQUEST, "companion_transcript": companion},
        "spend_evidence": {"provider_started": True, "usage_complete": False, "download_events": None},
    }
    assert declared_free_source(record) is False
    assert retry_eligible(record) is False


# ---------------------------------------------------------------------------
# Batch 1.2: Stacked throughput caps & bounded per-item retry
# ---------------------------------------------------------------------------


def test_deployment_defaults_aligned_with_30min_cadence_and_1800s_watchdog():
    options = Deployment()
    assert options.tick_seconds == 1200
    assert options.acquisitions == 32
    assert options.reading_documents == 24
    assert options.max_item_attempts == 3
    assert options.retry_cooldown_seconds == 900.0
    limits = options.status_limits()
    assert limits["tick_seconds"] == 1200
    assert limits["acquisitions"] == 32
    assert limits["reading_documents"] == 24


def test_local_reading_without_max_sources_uses_full_reading_documents_budget(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(transcripts_enabled=False), None)
    siblings = [{**SOURCE, "document_id": f"bulk-{idx}"} for idx in range(11)]

    class BulkLocalOwners(Owners):
        def discover(self, request, *, timeout):
            page = super().discover(request, timeout=timeout)
            page["candidates"] = page["candidates"][:1]
            return page

        def backlog(self, request, *, timeout):
            return {"sources": siblings, "next_cursor": None, "coverage": "complete"}

    owners = BulkLocalOwners()
    run_tick(store, owners, Deployment(), now=TIME)
    # All 12 documents (1 discovered + 11 backlog) batch in 1 local read call without the old cap of 8.
    assert [len(req["sources"]) for req in owners.read_calls] == [12]
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["read"] == 12


def test_tail_grace_allows_work_above_15s_and_yields_below_15s(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="summary", transcripts_enabled=False, backlog_enabled=False), None)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    refs = [{**SOURCE, "document_id": f"grace-{idx}", "source_id": f"src-{idx}"} for idx in range(3)]
    observed: list[tuple[str, float]] = []

    class GraceOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": ref["document_id"],
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"], "source_ref": ref,
                } for ref in refs],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            doc_id = request["sources"][0]["document_id"]
            observed.append((doc_id, timeout))
            if len(observed) == 1:
                # 1140s elapsed out of 1200s -> 60s left (previously yielded under 180s / 35%!).
                clock.now += 1140.0
            elif len(observed) == 2:
                # 1190s elapsed -> 10s left (< 15s fixed tail grace -> must yield).
                clock.now += 50.0
            return {
                "run_id": request["run_id"],
                "items": [{"source_ref": ref, "state": "summarized", "result_ref": f"sum-{doc_id}"}
                          for ref in request["sources"]],
                "usage": {"cost_state": "settled", "cost_usd": "0.01", "model_requests": 1},
                "reason_codes": [],
            }

    owners = GraceOwners()
    options = Deployment(tick_seconds=1200, reading={"timeout_seconds": 300, "max_sources": 1})
    run_tick(store, owners, options, now=TIME)
    # Both grace-0 (full 300s) and grace-1 (60s left >= 15s) ran; grace-2 yielded cleanly at 10s left.
    assert observed == [("grace-0", 300.0), ("grace-1", 60.0)]
    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "reading" and mid["partial"] is False


def test_transient_acquire_failure_retries_on_subsequent_30min_ticks_within_same_slot(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    acquire_calls = 0

    class FlakyAcquireOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "flaky-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"],
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            nonlocal acquire_calls
            acquire_calls += 1
            if acquire_calls < 3:
                return {
                    "owner_job_id": "ffjob-111111111111",
                    "status": "failed",
                    "cost_state": "unknown",
                    "safe_retry": True,
                    "error": {"code": "upstream_error", "retryable": True},
                    "result": None,
                }
            return {
                "owner_job_id": "ffjob-111111111111",
                "status": "succeeded",
                "cost_state": "known",
                "cost": {"value": "0.00"},
                "safe_retry": False,
                "result": {"source_ref": SOURCE, "downloads": 1},
            }

    owners = FlakyAcquireOwners()
    options = Deployment()

    # Tick 1 at 09:00: fails transiently -> cooldown until 09:15, run stays open.
    run_tick(store, owners, options, now=TIME)
    state1 = store.load()
    assert acquire_calls == 1
    assert state1["current"] is not None and state1["last_run"] is None
    initial_run_id = state1["current"]["run_id"]

    # Tick at 09:10 (before 15-min cooldown): yields without re-attempting.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=10))
    assert acquire_calls == 1

    # Tick 2 at 09:30 (same slot!): retries and fails transiently (attempt 2/3).
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    assert acquire_calls == 2
    assert store.load()["current"]["run_id"] == initial_run_id

    # Tick 3 at 10:00 (same slot!): retries (attempt 3/3) and succeeds!
    run_tick(store, owners, options, now=TIME + timedelta(minutes=60))
    assert acquire_calls == 3
    final = store.load()
    assert final["current"] is None
    assert final["last_run"]["run_id"] == initial_run_id
    assert final["last_run"]["state"] == "completed"
    assert final["last_run"]["counts"]["downloaded"] == 1
    assert final["last_run"]["counts"]["failed"] == 0


def test_transient_acquire_exhausts_max_item_attempts_and_closes_partial(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    calls = 0

    class AlwaysDownOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "down-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"],
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            nonlocal calls
            calls += 1
            raise OwnerUnavailable("provider_down")

    owners = AlwaysDownOwners()
    run_tick(store, owners, Deployment(), now=TIME)
    run_tick(store, owners, Deployment(), now=TIME + timedelta(minutes=30))
    assert calls == 2 and store.load()["current"] is not None

    run_tick(store, owners, Deployment(), now=TIME + timedelta(minutes=60))
    assert calls == 3
    done = store.load()
    assert done["current"] is None
    assert done["last_run"]["state"] == "partial"
    assert len(done["pending"]) == 1


def test_non_retryable_acquire_error_does_not_spin_multiple_attempts(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    calls = 0

    class NotFoundOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "missing-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"],
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            nonlocal calls
            calls += 1
            return {
                "owner_job_id": "ffjob-222222222222",
                "status": "failed",
                "cost_state": "known",
                "cost": {"value": "0.00"},
                "safe_retry": True,
                "error": {"code": "not_found", "retryable": False},
                "result": None,
            }

    run_tick(store, NotFoundOwners(), Deployment(), now=TIME)
    assert calls == 1
    done = store.load()
    assert done["current"] is None
    assert done["last_run"]["state"] == "partial"
    assert done["last_run"]["counts"]["failed"] == 1


def test_owner_ports_acquire_multi_retry_within_same_run_id_uses_distinct_retry_keys(tmp_path):
    jobs_dir = tmp_path / "jobs"
    ports = OwnerPorts(tmp_path / "config.json", jobs_dir, Deployment())
    run_id = "sr-20261123T073000Z-1234567890"
    code, cause = condition_cause("ensure", "producer_deadline_exceeded")
    attempt_num = 0
    success_envelope = {
        "schema_version": "2.0",
        "status": "source_candidate",
        "filing": {
            "resolution_outcome": "downloaded_new",
            "download_events": 1,
            "source_ref": _CANDIDATE_HANDLE["source_ref"],
        },
        "acquisition_observation": {
            "schema_version": "acquisition-observation/1",
            "usage_scope": "operation",
            "outcome": "downloaded_new",
            "provider_started": True,
            "usage_complete": True,
            "wire_usage_complete": True,
            "http_exchanges_complete": True,
            "wire_body_bytes": 10,
            "entity_body_bytes": 10,
            "http_exchanges": 1,
            "cost_usd": "0.00",
            "http_observation": None,
        },
    }

    def fake_run_filing(*args, **kwargs):
        nonlocal attempt_num
        attempt_num += 1
        if attempt_num < 3:
            raise FilingFetchError("transient timeout", code=code, upstream_cause=cause)
        return success_envelope, {"calls": 1, "downloads": 1}

    with patch("filing_fetch.jobs.ff_job_engines.run_filing", side_effect=fake_run_filing):
        first = ports.acquire("sr-source-multi", "filing.acquire", dict(_FREE_FILING_REQUEST), timeout=30, run_id=run_id)
        assert first["status"] == "failed" and first["safe_retry"] is True
        second = ports.acquire("sr-source-multi", "filing.acquire", dict(_FREE_FILING_REQUEST), timeout=30, run_id=run_id)
        assert second["status"] == "failed" and second["safe_retry"] is True
        third = ports.acquire("sr-source-multi", "filing.acquire", dict(_FREE_FILING_REQUEST), timeout=30, run_id=run_id)
        assert third["status"] == "succeeded" and third["attempts"] == 3
        assert third["owner_job_id"] == first["owner_job_id"]


def test_transient_local_read_failure_waits_cooldown_then_retries_in_same_slot(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="local", transcripts_enabled=False, backlog_enabled=False), None)
    attempts = 0

    class FlakyLocalReadOwners(Owners):
        def discover(self, request, *, timeout):
            page = super().discover(request, timeout=timeout)
            page["candidates"] = page["candidates"][:1]
            return page

        def read(self, request, *, timeout):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OwnerUnavailable("incremental_read_unavailable")
            return super().read(request, timeout=timeout)

    owners = FlakyLocalReadOwners()
    run_tick(store, owners, Deployment(), now=TIME)
    initial_run_id = store.load()["current"]["run_id"]
    assert attempts == 1 and store.load()["last_run"] is None

    # Inside 15-min cooldown: yields without retrying.
    run_tick(store, owners, Deployment(), now=TIME + timedelta(minutes=10))
    assert attempts == 1

    # After cooldown (next 30-min tick in SAME slot): retries and finishes completed.
    run_tick(store, owners, Deployment(), now=TIME + timedelta(minutes=30))
    assert attempts == 2
    done = store.load()
    assert done["current"] is None
    assert done["last_run"]["run_id"] == initial_run_id
    assert done["last_run"]["state"] == "completed"
    assert done["last_run"]["counts"]["read"] == 1


# ---------------------------------------------------------------------------
# Batch 1.3: Incremental roster reconciliation
# ---------------------------------------------------------------------------


def test_incremental_roster_reconciliation_preserves_resolved_members_when_entities_join_or_leave(
    tmp_path, monkeypatch,
):
    universe_members = [
        {"entity_id": f"E{idx:02d}", "membership_status": "active"} for idx in range(1, 26)
    ]
    resolved_calls: list[str] = []

    def fake_read_origin(origin, path, query, timeout):
        assert path == "/api/product/universe"
        return {
            "universe": {"universe_id": "tracked"},
            "member_count": len(universe_members),
            "members": list(universe_members),
        }

    def fake_resolve(self, origin, entity_id, listing_id, timeout):
        resolved_calls.append(entity_id)
        return {
            "entity_id": entity_id,
            "listing_id": listing_id or f"L-{entity_id}",
            "market": "US",
            "ticker": entity_id,
        }

    monkeypatch.setattr("filing_fetch.refresh.ff_refresh_owners._read_origin", fake_read_origin)
    monkeypatch.setattr(OwnerPorts, "_resolve_listing", fake_resolve)

    store = RefreshStore(tmp_path / "jobs")
    store.configure(
        _settings(
            roster={"mode": "universe", "universe_id": "tracked"},
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    options = Deployment(universe_origin="http://127.0.0.1:8766", metadata_pages=1)

    class DiscoverStubPorts(OwnerPorts):
        def discover(self, request, *, timeout):
            return {
                "candidates": [], "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 0, "response_bytes": 0}, "reason_codes": [],
            }

    # Tick 1: resolves page 1 (E01..E20) and pauses due to metadata_pages=1.
    run_tick(store, DiscoverStubPorts(tmp_path / "c.json", tmp_path / "jobs", options), options, now=TIME)
    mid = store.load()["current"]
    assert mid is not None
    assert [m["entity_id"] for m in mid["members"]] == [f"E{idx:02d}" for idx in range(1, 21)]
    assert resolved_calls == [f"E{idx:02d}" for idx in range(1, 21)]

    # Mutate universe mid-pagination: remove E05, add E00 (before cursor) and E26 (after cursor).
    universe_members[:] = [
        {"entity_id": "E00", "membership_status": "active"},
        *[m for m in universe_members if m["entity_id"] != "E05"],
        {"entity_id": "E26", "membership_status": "active"},
    ]

    # Tick 2: reconciles incrementally without wiping or re-resolving E01..E04, E06..E20!
    options2 = Deployment(universe_origin="http://127.0.0.1:8766", metadata_pages=64)
    run_tick(
        store,
        DiscoverStubPorts(tmp_path / "c.json", tmp_path / "jobs", options2),
        options2,
        now=TIME + timedelta(minutes=30),
    )
    # Only the 7 unresolved/added entities (E00, E21..E26) were resolved on Tick 2.
    assert resolved_calls[20:] == ["E00", "E21", "E22", "E23", "E24", "E25", "E26"]
    done = store.load()
    assert done["current"] is None and done["last_run"]["state"] == "completed"
    # Verify final watermarked members exclude E05 and include E00 + E26 (26 total).
    assert len(done["watermarks"]) == 26


def test_incremental_roster_reconciliation_updates_changed_listing_id_without_wiping(tmp_path, monkeypatch):
    universe_members = [
        {"entity_id": f"E{idx:02d}", "listing_id": f"L{idx:02d}", "membership_status": "active"}
        for idx in range(1, 23)
    ]
    resolved_calls: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        "filing_fetch.refresh.ff_refresh_owners._read_origin",
        lambda origin, path, query, timeout: {
            "universe": {"universe_id": "tracked"},
            "member_count": len(universe_members),
            "members": list(universe_members),
        },
    )

    def fake_resolve(self, origin, entity_id, listing_id, timeout):
        resolved_calls.append((entity_id, listing_id))
        return {"entity_id": entity_id, "listing_id": listing_id, "market": "US", "ticker": entity_id}

    monkeypatch.setattr(OwnerPorts, "_resolve_listing", fake_resolve)
    options = Deployment(universe_origin="http://127.0.0.1:8766")
    ports1 = OwnerPorts(tmp_path / "c.json", tmp_path / "jobs", options)
    page1 = ports1.roster({"mode": "universe", "universe_id": "tracked"}, None, None, timeout=10)
    assert len(page1["items"]) == 20 and page1["next_cursor"] is not None

    # Change listing_id of E02 while E01, E03..E20 stay unchanged.
    universe_members[1] = {"entity_id": "E02", "listing_id": "L02-NEW", "membership_status": "active"}
    ports2 = OwnerPorts(tmp_path / "c.json", tmp_path / "jobs", options)
    page2 = ports2.roster(
        {"mode": "universe", "universe_id": "tracked"},
        page1["next_cursor"],
        page1["snapshot_id"],
        timeout=10,
        known_members=page1["items"],
    )
    assert page2["next_cursor"] is None
    assert resolved_calls[20:] == [("E02", "L02-NEW"), ("E21", "L21"), ("E22", "L22")]
    assert [item["listing_id"] for item in page2["items"]] == ["L02-NEW", "L21", "L22"]


# ---------------------------------------------------------------------------
# Batch 2.4: WAL SQLite refresh store & O(1) indexed job reconciliation
# ---------------------------------------------------------------------------


def test_refresh_store_migrates_legacy_state_json_to_wal_sqlite_and_preserves_contract(tmp_path):
    jobs = tmp_path / "jobs"
    store = RefreshStore(jobs)
    legacy = {
        "revision": 3,
        "settings": _settings(),
        "current": None,
        "last_run": {
            "run_id": "sr-20261116T073000Z-1a2b3c4d5e",
            "slot_id": "daily:2026-11-16",
            "roster_snapshot_id": "snap-legacy",
            "started_at": "2026-11-16T07:30:00Z",
            "updated_at": "2026-11-16T07:35:00Z",
            "state": "completed",
            "counts": dict.fromkeys(COUNTS, 0),
            "usage": {"metadata_requests": 2, "metadata_bytes": 100, "owner_cost_unknown": 0},
            "reason_codes": [],
        },
        "last_slot": {"slot_id": "daily:2026-11-16", "due_at": "2026-11-16T07:30:00Z", "scope": {}},
        "watermarks": {"wm-1": "2026-11-16", "wm-2": "2026-11-15"},
        "pending": {"p-1": {"kind": "filing.acquire", "acquire_state": "pending", "listing_scope": ["a", "b"]}},
    }
    atomic_write_json(store._state_file, legacy)

    # Pure read does NOT create refresh_state.sqlite3.
    assert store.load() == legacy
    assert not store._db_file.exists()

    # First write migrates transparently into WAL SQLite and retires state.json.
    updated_settings = _settings(reading_level="off")
    after = store.configure(updated_settings, expected_revision=3)
    assert after["revision"] == 4
    assert after["settings"] == updated_settings
    assert after["watermarks"] == legacy["watermarks"]
    assert after["pending"] == legacy["pending"]
    assert after["last_run"] == legacy["last_run"]
    assert store._db_file.exists()
    assert not store._state_file.exists()
    assert (store.root / "state.json.migrated").exists()

    # Verify WAL journal mode is active on refresh_state.sqlite3.
    conn = sqlite3.connect(str(store._db_file))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    assert mode.lower() == "wal"

    # Public CLI status returns exact Dashboard contract shape over WAL SQLite.
    cli = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--jobs-dir", str(jobs), "status"],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert cli.returncode == 0, cli.stderr
    payload = json.loads(cli.stdout)
    assert payload["schema_version"] == "ff-scheduled-refresh-status/1"
    assert payload["revision"] == 4
    assert payload["last_run"] == legacy["last_run"]


def test_refresh_store_admit_and_checkpoint_update_only_dirty_rows_in_wal_sqlite(tmp_path):
    store = RefreshStore(tmp_path / "jobs")
    settings = _settings(reading_level="off")
    store.configure(settings, None)
    slot = due_slot(settings["cadence"], TIME)

    with store.execution():
        run = store.begin(slot, store.load()["revision"], TIME)
        assert run is not None
        run["members"] = [
            {"entity_id": f"E{i:03d}", "listing_id": f"L{i:03d}", "market": "US", "ticker": f"T{i:03d}"}
            for i in range(40)
        ]
        run["work"] = {
            f"w-{i:03d}": {"kind": "filing.acquire", "acquire_state": "pending", "listing_scope": [f"E{i:03d}", f"L{i:03d}"]}
            for i in range(50)
        }
        store.checkpoint(run, watermarks={f"wm-{i:03d}": "2026-11-20" for i in range(50)})
        assert not store._state_file.exists()

        conn = store._tx_conn
        assert conn is not None
        before_admit = conn.total_changes
        assert store.admit(run, "acquisition", "sr-source-w-000", "2026-11-23T09:00:05Z") is True
        # admit() only updates current_run (1 row) + write_seq meta (1 row) = 2 changes, not O(N)!
        assert conn.total_changes - before_admit <= 2

        before_checkpoint = conn.total_changes
        run["work"]["w-000"]["acquire_state"] = "ready"
        store.checkpoint(run, watermarks={"wm-000": "2026-11-23"})
        # checkpoint() updates current_run (1) + 1 dirty current_work row + 1 watermark + write_seq = 4 changes!
        assert conn.total_changes - before_checkpoint <= 4

    reloaded = store.load()
    assert reloaded["current"]["work"]["w-000"]["acquire_state"] == "ready"
    assert len(reloaded["current"]["work"]) == 50
    assert len(reloaded["current"]["members"]) == 40
    assert reloaded["watermarks"]["wm-000"] == "2026-11-23"
    assert len(reloaded["watermarks"]) == 50


def test_job_store_index_makes_scheduled_reconcile_o1_without_scanning_historical_jobs(tmp_path):
    root = tmp_path / "state"
    job_store = JobStore(root)
    target_run = "sr-20261123T073000Z-abcdef0123"
    other_run = "sr-20261116T073000Z-1111111111"

    # Seed 60 unrelated historical jobs in JobStore.
    for idx in range(60):
        _submit_job(job_store, kind="filing.acquire", request=dict(_FREE_FILING_REQUEST),
                    key=f"hist-{idx}", command_id=other_run)

    # Seed 1 listed job, 1 unlisted job, and 1 multi-retried job bound to target_run.
    listed_job = _submit_job(job_store, kind="filing.acquire", request=dict(_FREE_FILING_REQUEST),
                             key="listed", command_id=target_run)
    unlisted_job = _submit_job(job_store, kind="filing.acquire", request=dict(_FREE_FILING_REQUEST),
                               key="unlisted", command_id=target_run)
    retried_job = _submit_job(job_store, kind="filing.acquire", request=dict(_FREE_FILING_REQUEST),
                              key="retried", command_id=other_run)

    def mark_known_zero(rec: dict) -> dict:
        rec.update(
            status="failed", status_known=True, attempts=1, execution_count=1,
            cost={"value": "0.00", "currency": "USD", "unit": "USD", "scale": None,
                  "period_start": None, "period_end": None, "period_kind": None,
                  "fiscal_year": None, "basis": "engine_zero_evidence", "scenario": None,
                  "actual_or_forecast": "actual", "analysis_subject_id": None},
            cost_state="known",
            spend_evidence={"provider_started": False, "usage_complete": True, "download_events": 0},
        )
        return rec

    job_store.mutate(listed_job["owner_job_id"], mark_known_zero)
    job_store.mutate(unlisted_job["owner_job_id"], mark_known_zero)
    job_store.mutate(
        retried_job["owner_job_id"],
        lambda rec: {
            **mark_known_zero(rec),
            "actions": [
                {"action": "retry", "at": "2026-11-23T09:30:00Z",
                 "idempotency_key": f"{target_run}-retry-{retried_job['owner_job_id']}-2"},
            ],
        },
    )

    indexed = job_store.iter_job_ids_for_run(target_run)
    assert indexed == sorted([
        listed_job["owner_job_id"], unlisted_job["owner_job_id"], retried_job["owner_job_id"],
    ])

    # Write finished slot receipt that lists only listed_job and retried_job (missing unlisted_job).
    receipt = {
        "run_id": target_run,
        "slot_id": "daily:2026-11-23",
        "roster_snapshot_id": "snap-1",
        "started_at": "2026-11-23T07:30:00Z",
        "updated_at": "2026-11-23T07:40:00Z",
        "state": "partial",
        "counts": {**dict.fromkeys(COUNTS, 0), "candidates": 3, "failed": 2},
        "usage": {
            "metadata_requests": 1, "metadata_bytes": 100, "owner_cost_unknown": 0,
            "acquisition_jobs": {
                listed_job["owner_job_id"]: {"cost_state": "known", "cost_usd": "0.00"},
                retried_job["owner_job_id"]: {"cost_state": "known", "cost_usd": "0.00"},
            },
        },
        "reason_codes": ["upstream_error"],
    }
    runs_dir = root / "scheduled" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(runs_dir / f"{target_run}.json", receipt)

    # Spy on JobStore: iter_job_ids MUST NOT be called; ONLY the 3 target_run jobs may be loaded!
    loaded_ids: list[str] = []

    class SpyJobStore(JobStore):
        def iter_job_ids(self):
            raise AssertionError("O(1) job_index should prevent full JobStore directory scans")

        def load(self, owner_job_id: str) -> dict | None:
            loaded_ids.append(owner_job_id)
            return super().load(owner_job_id)

    observation = {
        "run_id": target_run,
        "attempt_id": "scheduled",
        "step_id": target_run,
        "check_id": "refresh-usage",
        "evidence_ref": f"ff-scheduled-refresh/1/{target_run}",
    }
    reply = lookup_refresh_observation(
        observation,
        [root],
        open_runs=RefreshStore,
        open_jobs=lambda path: SpyJobStore(path, initialize=False),
        identify=refresh_feedback_identity,
    )
    assert reply["state"] == "done"
    assert reply["result"]["status"] == "cost_unknown"
    assert set(loaded_ids) == {
        listed_job["owner_job_id"], unlisted_job["owner_job_id"], retried_job["owner_job_id"],
    }
    dispatches = {row["id"]: row["dispatch"] for row in reply["result"]["items"]}
    assert dispatches == {
        listed_job["owner_job_id"]: "original",
        retried_job["owner_job_id"]: "retry",
        unlisted_job["owner_job_id"]: "unlisted",
    }

    # Out-of-band raw JSON file written directly to jobs/ invalidates mtime check and falls back safely.
    ghost_id = "ffjob-deadbeef1234"
    (root / "jobs" / f"{ghost_id}.json").write_text(
        json.dumps({"owner_job_id": ghost_id, "command_id": target_run, "actions": []}),
        encoding="utf-8",
    )
    assert JobStore(root, initialize=False).iter_job_ids_for_run(target_run) is None
