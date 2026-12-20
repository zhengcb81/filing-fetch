from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from filing_fetch.refresh.ff_refresh_owners import Deployment, OwnerUnavailable
from filing_fetch.refresh.ff_refresh_runner import run_tick
from filing_fetch.refresh.ff_refresh_store import RefreshStore
from test_scheduled_refresh import configure_body
from filing_fetch.refresh.ff_refresh_policy import due_slot, validate_settings, work_scope


TIME = datetime(2026, 11, 23, 9, tzinfo=timezone.utc)
IDENTITY = {"entity_id": "issuer-1", "listing_id": "listing-1", "market": "US", "ticker": "CONE"}
SOURCE = {"schema_version": "2.0", "document_id": "document-1", "source_id": "source-1",
          "content_sha256": "e" * 64, "byte_size": 10, "mime_type": "application/pdf"}


class LostOwnerReceipt(BaseException):
    pass


class Owners:
    def __init__(self):
        self.roster_calls = []
        self.discovery_calls = []
        self.jobs = {}
        self.read_calls = []
        self.status_calls = []
        self.interrupt_at = None
        self.before_job = None
        self.partial = False

    def roster(self, scope, cursor, snapshot, *, timeout):
        self.roster_calls.append((cursor, snapshot))
        return {"snapshot_id": "owner-snapshot", "items": [] if cursor else [IDENTITY],
                "next_cursor": None if cursor else "cursor-2", "reason_codes": []}

    def discover(self, request, *, timeout):
        self.discovery_calls.append(request)
        extra = {"fiscal_period": {"fiscal_year": 2026, "fiscal_quarter": 3}}
        candidate = {"provider": "sec", "provider_document_id": "known-accession", "source_market": "US",
                     "document_kind": "annual_report", "published_at": "2026-11-20",
                     "transcript_period_verified": True, **extra}
        return {
            "candidates": [
                {**candidate, "source_ref": SOURCE},
                {**candidate, "provider_document_id": "revised-accession"},
            ],
            "coverage": "partial" if self.partial else "complete", "next_cursor": None,
            "usage": {"http_requests": 1, "response_bytes": 35}, "reason_codes": [],
        }

    def backlog(self, request, *, timeout):
        return {"sources": [], "next_cursor": None, "reason_codes": []}

    def acquire(self, key, kind, request, *, timeout, run_id):
        if self.before_job is not None:
            hook, self.before_job = self.before_job, None
            hook()
        if key in self.jobs:
            return self.jobs[key]
        record = {
            "owner_job_id": f"job-{len(self.jobs)}", "status": "succeeded", "cost_state": "known",
            "result": {"source_ref": {**SOURCE, "document_id": key}, "downloads": 1},
            "kind": kind,
        }
        self.jobs[key] = record
        if self.interrupt_at == "acquire":
            self.interrupt_at = None
            raise LostOwnerReceipt
        return record

    def read(self, request, *, timeout):
        self.read_calls.append(request)
        if self.interrupt_at == "read":
            self.interrupt_at = None
            raise LostOwnerReceipt
        return {"items": [
            {"source_ref": ref, "state": "read", "reused": False, "result_ref": "artifact",
             "reason_codes": []} for ref in request["sources"]
        ], "reason_codes": []}

    def read_status(self, run_id, *, timeout):
        self.status_calls.append(run_id)
        raise OwnerUnavailable("reading_status_unavailable")


def _settings(**overrides):
    return validate_settings(configure_body(**overrides)["settings"])


def test_restart_reuses_frozen_roster_native_job_and_read_request(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(), None)
    owners = Owners()
    owners.interrupt_at = "acquire"
    with pytest.raises(LostOwnerReceipt):
        run_tick(store, owners, Deployment(), now=TIME)
    original = store.load()["current"]
    assert len(owners.jobs) == 1 and original["run_id"]
    assert owners.roster_calls == [(None, None), ("cursor-2", "owner-snapshot")]
    owners.interrupt_at = "read"
    with pytest.raises(LostOwnerReceipt):
        run_tick(store, owners, Deployment(), now=TIME)
    run_tick(store, owners, Deployment(), now=TIME)
    done = store.load()["last_run"]
    assert done["run_id"] == original["run_id"] and done["state"] == "completed"
    assert done["counts"]["reused"] == 1 and done["counts"]["downloaded"] == 2
    assert {job["kind"] for job in owners.jobs.values()} == {"filing.acquire", "transcript.acquire"}
    assert len(owners.discovery_calls) == 1 and len(owners.jobs) == 2
    assert owners.read_calls[0] == owners.read_calls[1]
    assert len(owners.read_calls[0]["sources"]) == 3
    assert owners.status_calls == []
    assert len({request["run_id"] for request in owners.read_calls}) == 1
    run_tick(store, owners, Deployment(), now=TIME)
    assert len(owners.jobs) == 2 and len(owners.read_calls) == 2


def test_partial_discovery_does_not_advance_coverage_watermark(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off"), None)
    owners = Owners()
    owners.partial = True
    run_tick(store, owners, Deployment(), now=TIME)
    state = store.load()
    assert state["watermarks"] == {}
    assert state["last_run"]["state"] == "partial" and len(owners.jobs) == 2


def test_live_disable_finishes_the_returned_action_and_does_not_start_another(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(), None)
    owners = Owners()
    owners.before_job = lambda: store.configure(_settings(enabled=False), None)
    run_tick(store, owners, Deployment(), now=TIME)
    saved = store.load()["current"]
    assert saved["counts"]["downloaded"] == 1 and len(owners.jobs) == 1
    run_tick(store, owners, Deployment(), now=TIME)
    assert len(owners.jobs) == 1
    store.configure(_settings(), None)
    run_tick(store, owners, Deployment(), now=TIME)
    assert len(owners.jobs) == 2 and store.load()["last_run"]["run_id"] == saved["run_id"]


def test_owner_outage_defers_roster_without_selecting_another_universe(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(), None)

    class Offline(Owners):
        def roster(self, scope, cursor, snapshot, *, timeout):
            raise OwnerUnavailable("roster_unavailable")

    owners = Offline()
    run_tick(store, owners, Deployment(), now=TIME)
    state = store.load()
    assert state["current"]["roster_snapshot_id"] is None
    assert "roster_unavailable" in state["current"]["reason_codes"]
    assert not owners.discovery_calls and not owners.jobs


def test_partial_intermediate_page_stays_partial_after_a_complete_tail(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off"), None)

    class Paged(Owners):
        def discover(self, request, *, timeout):
            result = super().discover(request, timeout=timeout)
            if request["cursor"] is None:
                result.update(coverage="partial", next_cursor="page-two")
            return result

    owners = Paged()
    run_tick(store, owners, Deployment(), now=TIME)
    assert len(owners.discovery_calls) == 2
    assert store.load()["watermarks"] == {}
    assert store.load()["last_run"]["state"] == "partial"


def test_editing_the_hour_does_not_repeat_the_completed_slot(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off"), None)
    owners = Owners()
    run_tick(store, owners, Deployment(), now=TIME)
    first = store.load()["last_run"]
    store.configure(_settings(reading_level="off", cadence={
        "frequency": "daily", "local_time": "08:00", "time_zone": "Europe/London",
    }), None)
    run_tick(store, owners, Deployment(), now=TIME)
    assert store.load()["last_run"] == first
    assert len(owners.discovery_calls) == 1


def test_disable_while_a_stage_is_about_to_be_admitted_blocks_new_provider_work(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(), None)
    admit = store.admit

    def stop_before_admission(run, stage, reference, when):
        store.configure(_settings(enabled=False), None)
        return admit(run, stage, reference, when)

    monkeypatch.setattr(store, "admit", stop_before_admission)
    owners = Owners()
    run_tick(store, owners, Deployment(), now=TIME)
    assert not owners.discovery_calls and not owners.jobs


def test_changed_scope_does_not_run_unsubmitted_items_from_paused_roster(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(), None)
    changed = {"mode": "universe", "universe_id": "the-new-universe"}

    class TwoScopes(Owners):
        def roster(self, scope, cursor, snapshot, *, timeout):
            if scope == changed:
                return {"snapshot_id": "new-verified-empty", "items": [], "next_cursor": None}
            return super().roster(scope, cursor, snapshot, timeout=timeout)

    owners = TwoScopes()
    owners.before_job = lambda: store.configure(_settings(enabled=False), None)
    run_tick(store, owners, Deployment(), now=TIME)
    previous = store.load()["current"]["run_id"]
    store.configure(_settings(roster=changed, reading_level="off"), None)
    run_tick(store, owners, Deployment(), now=TIME)
    assert store.load()["last_run"]["state"] == "superseded" and len(owners.jobs) == 1
    run_tick(store, owners, Deployment(), now=TIME)
    done = store.load()["last_run"]
    assert done["run_id"] != previous and done["roster_snapshot_id"] == "new-verified-empty"
    assert not owners.read_calls and len(owners.jobs) == 1


def test_paid_read_group_does_not_receive_new_id_or_include_removed_company(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="summary", transcripts_enabled=False,
                              backlog_enabled=False), None)
    second = {**IDENTITY, "entity_id": "issuer-2", "listing_id": "listing-2"}
    extra = {**IDENTITY, "entity_id": "issuer-3", "listing_id": "listing-3"}

    class ReadingOwners(Owners):
        members = [IDENTITY, second]
        lose_reply = True

        def roster(self, scope, cursor, snapshot, *, timeout):
            return {"snapshot_id": "roster-snapshot", "items": self.members, "next_cursor": None}

        def discover(self, request, *, timeout):
            entity = request["identity"]["entity_id"]
            return {
                "coverage": "complete", "next_cursor": None, "usage": {},
                "candidates": [{"provider": "sec", "provider_document_id": entity,
                                "source_market": "US", "document_kind": "annual_report",
                                "published_at": request["as_of_date"],
                                "source_ref": {**SOURCE, "document_id": entity}}],
            }

        def read(self, request, *, timeout):
            if self.lose_reply:
                self.read_calls.append(request)
                raise OwnerUnavailable("original_read_reply_lost")
            return super().read(request, timeout=timeout)

    owners = ReadingOwners()
    run_tick(store, owners, Deployment(), now=TIME)
    original = owners.read_calls[0]
    assert {ref["document_id"] for ref in original["sources"]} == {"issuer-1", "issuer-2"}
    owners.members = [extra, IDENTITY]
    owners.lose_reply = False
    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=1))
    assert owners.status_calls == [original["run_id"], original["run_id"]]
    assert len(owners.read_calls) == 2
    assert [ref["document_id"] for ref in owners.read_calls[-1]["sources"]] == ["issuer-3"]


def test_enabled_transcripts_are_read_from_backlog_without_a_guess_at_the_annual_call(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(document_kinds=["annual_report"]), None)
    call = {**SOURCE, "document_id": "call-doc", "source_id": "call-3", "mime_type": "text/plain"}

    class ReadingOwners(Owners):
        def discover(self, request, *, timeout):
            assert request["document_kinds"] == ["annual_report"]
            page = super().discover(request, timeout=timeout)
            annual = page["candidates"][0]
            annual.pop("transcript_period_verified")
            page["candidates"] = [annual]
            return page

        def backlog(self, request, *, timeout):
            assert request["identity"] == IDENTITY
            assert request["document_kinds"] == ["annual_report", "investor_call_transcript"]
            return {"sources": [call], "next_cursor": None}

    owners = ReadingOwners()
    run_tick(store, owners, Deployment(), now=TIME)
    assert not owners.jobs
    assert [request["sources"] for request in owners.read_calls] == [[SOURCE, call]]
    assert store.load()["last_run"]["counts"]["reused"] == 2


def test_reading_limits_and_cumulative_owner_usage_follow_the_frozen_run(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(transcripts_enabled=False, backlog_enabled=False), None)
    usage = {"model_requests": 1, "model_attempts": 1, "tokens": 80, "cost_usd": "0.02",
             "cost_state": "unknown", "unknown_reservations": 1, "unsettled_reservations": 0}

    class ReadingOwners(Owners):
        def read(self, request, *, timeout):
            response = super().read(request, timeout=timeout)
            response.update(run_id=request["run_id"], usage=usage)
            if len(self.read_calls) == 1:
                response["items"][0].update(state="uncertain", result_ref=None)
            return response

    owners = ReadingOwners()
    limits = Deployment(max_item_attempts=1, reading={"max_sources": 1, "timeout_seconds": 90, "max_tokens": 1000})
    run_tick(store, owners, limits, now=TIME)
    original = owners.read_calls[0]
    assert original["limits"] == {"max_sources": 1, "timeout_seconds": 90, "max_tokens": 1000}
    assert all(len(request["sources"]) == 1 for request in owners.read_calls)
    assert store.load()["last_run"]["usage"]["reading_runs"][original["run_id"]] == usage
    next_limits = Deployment(max_item_attempts=1, reading={"max_sources": 1, "timeout_seconds": 60, "max_tokens": 500})
    run_tick(store, owners, next_limits, now=TIME + timedelta(days=1))
    assert owners.read_calls[2] == original
    assert store.load()["last_run"]["usage"]["reading_runs"][original["run_id"]] == usage


def test_local_reading_uses_full_remaining_timeout_and_respects_configured_max_sources(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(transcripts_enabled=False), None)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    siblings = [{**SOURCE, "document_id": f"doc-{idx}"} for idx in range(13)]
    observed_timeouts = []

    class BatchedLocal(Owners):
        def discover(self, request, *, timeout):
            page = super().discover(request, timeout=timeout)
            page["candidates"] = page["candidates"][:1]
            return page

        def backlog(self, request, *, timeout):
            return {"sources": siblings, "next_cursor": None, "coverage": "complete"}

        def read(self, request, *, timeout):
            observed_timeouts.append(timeout)
            clock.now += 5
            return super().read(request, timeout=timeout)

    owners = BatchedLocal()
    run_tick(
        store,
        owners,
        Deployment(tick_seconds=60, reading_documents=14, reading={"timeout_seconds": 120, "max_sources": 10}),
        now=TIME,
    )
    # Configured reading.max_sources=10 is respected without any hardcoded cap of 8.
    assert [len(request["sources"]) for request in owners.read_calls] == [10, 4]
    assert observed_timeouts == [60.0, 55.0]
    assert owners.status_calls == []
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["read"] == 14


@pytest.mark.parametrize("interruption", [OwnerUnavailable("incremental_read_unavailable"), LostOwnerReceipt()])
def test_local_reading_skips_multi_rpc_status_and_cost_unknown_recovery(tmp_path, interruption):
    store = RefreshStore(tmp_path)
    store.configure(_settings(transcripts_enabled=False, backlog_enabled=False), None)
    resume_calls = []

    class FreeLocal(Owners):
        def read(self, request, *, timeout):
            payload = super().read(request, timeout=timeout)
            if len(self.read_calls) == 1:
                raise interruption
            return {**payload, "usage": {"model_requests": 0, "cost_state": "settled", "cost_usd": "0"}}

        def read_status(self, run_id, *, timeout):
            self.status_calls.append(run_id)
            raise AssertionError("free local reading must not call read_status")

    owners = FreeLocal()
    if isinstance(interruption, LostOwnerReceipt):
        with pytest.raises(LostOwnerReceipt):
            run_tick(store, owners, Deployment(), now=TIME, resume_read=lambda *a, **kw: resume_calls.append(a))
        run_tick(store, owners, Deployment(), now=TIME, resume_read=lambda *a, **kw: resume_calls.append(a))
    else:
        run_tick(store, owners, Deployment(), now=TIME, resume_read=lambda *a, **kw: resume_calls.append(a))
        active = store.load()["current"]
        assert active is not None and active["counts"]["pending"] == 2
        assert active["usage"]["owner_cost_unknown"] == 0
        # Transient local read error retries on the next 30-min tick within the same slot.
        run_tick(store, owners, Deployment(), now=TIME + timedelta(minutes=30),
                 resume_read=lambda *a, **kw: resume_calls.append(a))
    assert len(owners.read_calls) == 2
    assert len(owners.read_calls[0]["sources"]) == 2
    assert owners.status_calls == []
    assert resume_calls == []
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["read"] == 2
    assert done["usage"]["owner_cost_unknown"] == 0


def test_persisted_multi_source_local_batch_executes_directly_without_status_splitting(tmp_path):
    store = RefreshStore(tmp_path)
    settings = _settings(transcripts_enabled=False, backlog_enabled=False)
    store.configure(settings, None)
    run = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    second = {**SOURCE, "document_id": "pending-second-document"}
    listing = [IDENTITY["entity_id"], IDENTITY["listing_id"]]
    frozen = {"request": {"run_id": "sr-read-legacy", "reading_level": "local", "sources": [SOURCE, second],
                          "limits": {"timeout_seconds": 120, "max_sources": 2}},
              "listing_scopes": [listing], "scope": work_scope(settings)}
    run.update(reading_batch=frozen, members=[IDENTITY], state="reading", work={
        ref["document_id"]: {"source_ref": ref, "listing_scope": listing,
                             "acquire_state": "ready", "reading_batch": frozen}
        for ref in (SOURCE, second)
    })
    store.checkpoint(run)

    owners = Owners()
    run_tick(store, owners, Deployment(reading_documents=2), now=TIME)
    assert owners.status_calls == []
    batch_call, = owners.read_calls
    assert batch_call["run_id"] == "sr-read-legacy"
    assert batch_call["sources"] == [SOURCE, second]
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["read"] == 2


@pytest.mark.parametrize(("outcome", "persisted_alias"), [
    ("read", False), ("read", True), ("summarized", False), ("skipped", False), ("failed", False),
])
def test_reading_tallies_exact_source_once_but_updates_every_work_alias(tmp_path, outcome, persisted_alias):
    store = RefreshStore(tmp_path)
    level = "summary" if outcome == "summarized" else "local"
    settings = _settings(reading_level=level, transcripts_enabled=False, backlog_enabled=False)
    store.configure(settings, None)
    run = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    entry = {"source_ref": SOURCE, "listing_scope": [IDENTITY["entity_id"], IDENTITY["listing_id"]],
             "acquire_state": "ready"}
    result_ref = "verified-reading-artifact" if outcome in {"read", "summarized"} else None
    run.update(members=[IDENTITY], state="reading", work={"discovery": dict(entry), "backlog": dict(entry)})
    run["counts"].update(downloaded=1, reused=1, failed=1)
    if persisted_alias:
        run["work"]["discovery"].update(read_state=outcome, result_ref=result_ref, read_attempt=run["run_id"])
        run["counts"][outcome] += 1
    store.checkpoint(run)

    class Receipt(Owners):
        def read(self, request, *, timeout):
            self.read_calls.append(request)
            assert request["sources"] == [SOURCE]
            # Preserve the durable rows for inspection at the next tick.
            store.configure({**settings, "enabled": False}, None)
            return {"items": [{"source_ref": SOURCE, "state": outcome, "result_ref": result_ref}],
                    "usage": {"model_requests": int(level == "summary"), "cost_state": "settled"}}

    owners = Receipt()
    run_tick(store, owners, Deployment(), now=TIME)
    saved = store.load()["current"]
    assert len(owners.read_calls) == 1
    assert all(item["read_state"] == outcome and item["result_ref"] == result_ref
               for item in saved["work"].values())
    assert saved["counts"][outcome] == (2 if outcome == "failed" else 1)
    assert saved["counts"]["downloaded"] == saved["counts"]["reused"] == 1
    assert saved["usage"]["reading_runs"][owners.read_calls[0]["run_id"]]["model_requests"] == int(level == "summary")


@pytest.mark.parametrize("coverage,expected", [("complete", "completed"), ("partial", "partial")])
def test_empty_backlog_preserves_native_coverage(tmp_path, coverage, expected):
    store = RefreshStore(tmp_path)
    store.configure(_settings(transcripts_enabled=False, backlog_enabled=True), None)

    class ReadingOwners(Owners):
        def backlog(self, request, *, timeout):
            return {"sources": [], "next_cursor": None, "coverage": coverage, "reason_codes": []}

    run_tick(store, ReadingOwners(), Deployment(), now=TIME)
    assert store.load()["last_run"]["state"] == expected


def test_scheduler_can_run_durable_tick_without_transport_or_job_runtime(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = r"""
from importlib.abc import MetaPathFinder
from datetime import datetime, timezone
from pathlib import Path
import sys

blocked = {
    "filing_fetch.refresh.ff_refresh_owners", "filing_fetch.jobs.ff_job_feedback",
    "filing_fetch.jobs.ff_job_store", "filing_fetch.jobs.ff_job_runner",
    "filing_fetch.jobs.ff_job_engines", "filing_fetch.transcripts.ff_transcript_entrypoint",
    "filing_fetch.transport.ff_company_wiki_connection",
}
class Isolate(MetaPathFinder):
    def find_spec(self, name, *args):
        if name in blocked:
            raise AssertionError("RUNTIME_IMPORTED:" + name)
        return None
sys.meta_path.insert(0, Isolate())
try:
    import filing_fetch.jobs.ff_job_runner as ff_job_runner
except AssertionError as exc:
    assert str(exc) == "RUNTIME_IMPORTED:filing_fetch.jobs.ff_job_runner"
else:
    raise AssertionError("Job runtime blocker is ineffective")

from filing_fetch.refresh.ff_refresh_runner import run_tick
from filing_fetch.refresh.ff_refresh_contracts import Deployment
from filing_fetch.refresh.ff_refresh_policy import default_settings, validate_settings
from filing_fetch.refresh.ff_refresh_store import RefreshStore

class Roster:
    requests = 0
    def roster(self, scope, cursor, snapshot, *, timeout):
        assert scope["universe_id"] == "isolated-universe" and timeout > 0
        self.requests += 1
        return {"snapshot_id": "fixed-snapshot", "items": [], "next_cursor": None, "reason_codes": []}
    def backlog(self, request, *, timeout):
        raise AssertionError("disabled backlog unexpectedly invoked")

store = RefreshStore(Path(sys.argv[1]) / "state")
settings = default_settings()
settings.update(enabled=True, reading_level="off", backlog_enabled=False)
settings["roster"] = {"mode": "universe", "universe_id": "isolated-universe"}
store.configure(validate_settings(settings), None)
now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
roster = Roster()
run_tick(store, roster, Deployment(), now=now)
saved = store.load()["last_run"]
assert saved["state"] == "completed" and saved["run_id"].startswith("sr-")
run_tick(store, roster, Deployment(), now=now)
assert store.load()["last_run"] == saved and roster.requests == 1
assert not blocked.intersection(sys.modules)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    done = subprocess.run(
        [sys.executable, "-B", "-c", script, str(tmp_path)],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
    )
    assert done.returncode == 0, done.stderr


def test_native_slot_diagnostic_uses_static_version_without_reading_source_tree(tmp_path, monkeypatch):
    from pathlib import Path
    import re

    import filing_fetch.refresh.ff_refresh_store as ff_refresh_store
    from filing_fetch.transport.ff_runtime_feedback import implementation_version

    source = Path(ff_refresh_store.__file__)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("unexpected disk read")))
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: (_ for _ in ()).throw(AssertionError("unexpected tree walk")))

    computed = implementation_version(str(source), "ff-scheduled-refresh/1", related=("ff_scheduled_refresh.py",))
    assert re.fullmatch(r"[0-9a-f]{64}", computed)
    assert ff_refresh_store._RUNNER_VERSION == computed


def test_scheduled_core_has_no_store_transport_or_feedback_import(tmp_path):
    # Execute in a fresh process so another test cannot accidentally preload an owner.
    import os
    from pathlib import Path
    import subprocess
    import sys

    from filing_fetch import __file__ as package_file

    scripts = Path(package_file).resolve().parents[1]
    command = r"""
from contextlib import nullcontext
from datetime import datetime, timezone
from importlib.abc import MetaPathFinder
import sys

blocked = {
    "filing_fetch.refresh.ff_refresh_store", "filing_fetch.refresh.ff_refresh_feedback",
    "filing_fetch.transport.ff_runtime_feedback", "filing_fetch.transport.ff_process_transport",
    "filing_fetch.refresh.ff_refresh_owners", "filing_fetch.jobs.ff_job_runner",
    "filing_fetch.refresh.ff_scheduled_refresh",
}
assert not blocked.intersection(sys.modules)

class DenyOwners(MetaPathFinder):
    def find_spec(self, fullname, *args):
        if fullname in blocked:
            raise AssertionError("HOST_OWNER_IMPORTED:" + fullname)
        return None

sys.meta_path.insert(0, DenyOwners())
from filing_fetch.refresh.ff_refresh_contracts import Deployment
from filing_fetch.refresh.ff_refresh_policy import default_settings
from filing_fetch.usecases.scheduled_refresh import run_tick

settings = default_settings()
settings.update(enabled=True, reading_level="off", backlog_enabled=False)
settings["roster"] = {"mode": "universe", "universe_id": "offline"}
state = {"current": None, "last_slot": None, "settings": settings, "revision": 1}
events = []

class State:
    def load(self):
        return state

    def execution(self):
        return nullcontext()

    def begin(self, slot, revision, now):
        run = dict(settings=settings, run_id="original-slot", state="discovering",
                   roster_snapshot_id=None, roster_cursor=None, members=[], work={}, suspended={},
                   discovery_index=0, reason_codes=[], partial=False, counts={})
        state["current"] = run
        return run

    def checkpoint(self, run, *, watermarks=None):
        assert run is state["current"]

    def finish(self, run, pending):
        assert run is state["current"] and pending == {}
        state["current"] = None
        events.append(("persisted", run["run_id"]))

class Owners:
    def roster(self, scope, cursor, snapshot, *, timeout):
        assert scope["universe_id"] == "offline" and timeout > 0
        return {"snapshot_id": "owned", "items": [], "next_cursor": None}

class Observation:
    def retain_failure(self, *args, **kwargs):
        raise AssertionError("unexpected failure")

    def offer_failures(self, *args, **kwargs):
        raise AssertionError("unexpected failure")

    def offer_terminal(self, run):
        assert state["current"] is None and run["state"] == "completed"
        events.append(("offered", run["run_id"]))

now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
run_tick(State(), Owners(), Deployment(), feedback=Observation(), now=now)
assert not blocked.intersection(sys.modules)
assert events == [("persisted", "original-slot"), ("offered", "original-slot")]
"""
    child = subprocess.run(
        [sys.executable, "-B", "-c", command], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(scripts)}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=20, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert child.returncode == 0, (child.stdout, child.stderr)


def test_scheduled_failure_survives_native_stop_at_first_feedback_offer(tmp_path, monkeypatch):
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    from test_feedback_ordinary_failures import packets

    root = Path(__file__).resolve().parents[1]
    scripts = root / "scripts"
    src = root / "src"
    jobs = tmp_path / "jobs"
    feedback_dir = tmp_path / "feedback"
    calls = tmp_path / "owner-calls.txt"
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(feedback_dir))
    monkeypatch.setenv("RESEARCH_FEEDBACK_RUN_ID", "scheduled-crash")
    monkeypatch.setenv("RESEARCH_FEEDBACK_ATTEMPT_ID", "first")
    store = RefreshStore(jobs)
    store.configure(_settings(), None)
    command = r"""
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

import filing_fetch.refresh.ff_refresh_feedback as ff_refresh_feedback
from filing_fetch.refresh.ff_refresh_contracts import Deployment, OwnerUnavailable
from filing_fetch.refresh.ff_refresh_runner import run_tick
from filing_fetch.refresh.ff_refresh_store import RefreshStore

class Roster:
    def roster(self, *args, **kwargs):
        with Path(sys.argv[2]).open("a", encoding="ascii") as count:
            count.write("roster\n")
        try:
            raise TimeoutError("synthetic owner read lost")
        except TimeoutError as error:
            raise OwnerUnavailable("roster_unavailable") from error

def stop(*args, **kwargs):
    os._exit(39)

ff_refresh_feedback._refresh_item = stop
run_tick(RefreshStore(Path(sys.argv[1])), Roster(), Deployment(),
         now=datetime(2026, 11, 23, 9, tzinfo=timezone.utc))
"""
    env = {**os.environ, "PYTHONPATH": str(src)}
    child = subprocess.run(
        [sys.executable, "-B", "-c", command, str(jobs), str(calls)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert child.returncode == 39, (child.stdout, child.stderr)
    assert not feedback_dir.exists()
    before = store.load()["current"]
    assert before["reason_codes"] == ["roster_unavailable"]
    failure, = before["failures"].values()
    assert failure["reason"] == "roster_unavailable"
    assert before["usage"]["metadata_requests"] == 0

    def feedback_command(*argv):
        process = subprocess.run(
            [sys.executable, "-B", str(scripts / "ff_job_feedback.py"), *argv, "--jobs-dir", str(jobs)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert process.returncode == 0, (process.stdout, process.stderr)
        return json.loads(process.stdout)

    assert feedback_command("flush-observations")["status"] == "ok"
    assert feedback_command("flush-observations")["status"] == "ok"
    observed, = (row for row in packets(feedback_dir) if row["check_id"] == "refresh-item-outcome")
    assert (observed["run_id"], observed["attempt_id"], observed["actual"]) == (
        "scheduled-crash", "first", "roster_unavailable",
    )
    detail = feedback_command("get-diagnostic", observed["details_ref"])
    assert [frame["type"] for frame in detail["causes"]] == ["OwnerUnavailable", "TimeoutError"]
    from hashlib import sha256
    scheduler = src / "filing_fetch/usecases/scheduled_refresh.py"
    assert any(frame["file"] == scheduler.name
               and frame.get("source_sha256") == sha256(scheduler.read_bytes()).hexdigest()
               for frame in detail["causes"][0]["frames"])
    assert calls.read_text(encoding="ascii").splitlines() == ["roster"]
    assert store.load()["current"] == before


@pytest.mark.parametrize("status_recovers", [True, False])
def test_next_slot_cold_reads_original_summary_before_resuming_paid_work(tmp_path, status_recovers):
    store = RefreshStore(tmp_path)
    store.configure(_settings(
        reading_level="summary", transcripts_enabled=False, backlog_enabled=False,
    ), None)
    settled = {"cost_state": "known", "cost_usd": "0.000111", "model_requests": 1, "tokens": 92}

    class PaidSummary(Owners):
        status_available = False
        paid_runs = 0
        guarded_requests = []

        def discover(self, request, *, timeout):
            result = super().discover(request, timeout=timeout)
            return {**result, "candidates": result["candidates"][:1]}

        def read(self, request, *, timeout):
            result = super().read(request, timeout=timeout)
            if not hasattr(self, "receipt"):
                self.paid_runs += 1
                self.receipt = {**result, "items": [
                    {**item, "state": "summarized"} for item in result["items"]
                ], "usage": settled}
                raise OwnerUnavailable("original_read_reply_lost")
            return self.receipt

        def read_status(self, run_id, *, timeout):
            self.status_calls.append(run_id)
            assert run_id == self.read_calls[0]["run_id"]
            if not self.status_available:
                raise OwnerUnavailable("reading_status_unavailable")
            return self.receipt

        def resume_read(self, request, *, timeout):
            assert timeout > 0 and request == self.read_calls[0]
            self.guarded_requests.append(request)
            return self.receipt

    owner = PaidSummary()
    run_tick(store, owner, Deployment(), now=TIME)
    first = store.load()["last_run"]
    assert first["state"] == "partial" and first["counts"]["pending"] == 1
    original, = owner.read_calls
    assert owner.status_calls == [original["run_id"]]
    retained, = store.load()["pending"].values()
    assert retained["reading_batch"]["request"] == original
    assert retained["read_attempt"] == first["run_id"]

    owner.status_available = status_recovers
    run_tick(store, owner, Deployment(), now=TIME + timedelta(days=1), resume_read=owner.resume_read)

    assert owner.status_calls == [original["run_id"], original["run_id"]]
    assert owner.read_calls == [original]
    assert owner.guarded_requests == ([] if status_recovers else [original])
    assert owner.paid_runs == 1
    assert not owner.jobs
    completed = store.load()["last_run"]
    assert completed["counts"]["pending"] == 0 and completed["counts"]["summarized"] == 1
    assert completed["usage"]["reading_runs"] == {original["run_id"]: settled}
    assert completed["usage"]["owner_cost_unknown"] == 0
    assert store.receipt(first["run_id"]) == first


@pytest.mark.parametrize("scope_changed", [True, False])
def test_saved_summary_dispatch_boundary_survives_stop_and_supersession(tmp_path, monkeypatch, scope_changed):
    store = RefreshStore(tmp_path)
    settings = _settings(reading_level="summary", transcripts_enabled=False, backlog_enabled=False)
    store.configure(settings, None)

    class SummaryOwner(Owners):
        def discover(self, request, *, timeout):
            result = super().discover(request, timeout=timeout)
            return {**result, "candidates": result["candidates"][:1]}

        def read(self, request, *, timeout):
            result = super().read(request, timeout=timeout)
            self.receipt = {**result, "items": [{**item, "state": "summarized"} for item in result["items"]]}
            if scope_changed:
                raise LostOwnerReceipt
            return self.receipt

        def read_status(self, run_id, *, timeout):
            self.status_calls.append(run_id)
            assert run_id == self.read_calls[0]["run_id"]
            return self.receipt

    owner = SummaryOwner()
    if scope_changed:
        with pytest.raises(LostOwnerReceipt):
            run_tick(store, owner, Deployment(), now=TIME)
        already_paid = store.load()["current"]
        assert already_paid["reading_batch"]["dispatch_admitted"] is True
        store.configure({**settings, "roster": {"mode": "universe", "universe_id": "new"}}, None)
        run_tick(store, owner, Deployment(), now=TIME)
        assert store.load()["last_run"]["state"] == "superseded"
        saved, = store.load()["pending"].values()
        assert not saved.get("read_attempt") and saved["reading_batch"]["dispatch_admitted"] is True
        store.configure(settings, None)
        run_tick(store, owner, Deployment(), now=TIME + timedelta(days=1))
        assert owner.status_calls == [owner.read_calls[0]["run_id"]]
    else:
        # Stop after the frozen batch checkpoint, just before its native admission.
        admit = store.admit

        def stop_before_read(run, stage, *args):
            if stage == "reading":
                raise LostOwnerReceipt
            return admit(run, stage, *args)

        with monkeypatch.context() as patch:
            patch.setattr(store, "admit", stop_before_read)
            with pytest.raises(LostOwnerReceipt):
                run_tick(store, owner, Deployment(), now=TIME)
        assert store.load()["current"]["reading_batch"]["dispatch_admitted"] is False
        assert not owner.read_calls
        run_tick(store, owner, Deployment(), now=TIME)
        assert not owner.status_calls

    assert len(owner.read_calls) == 1
    assert store.load()["last_run"]["counts"]["summarized"] == 1


def test_independent_refresh_ledgers_do_not_share_new_read_identity(tmp_path):
    settings = _settings(reading_level="summary", transcripts_enabled=False, backlog_enabled=False)

    class OneOriginal(Owners):
        def discover(self, request, *, timeout):
            result = super().discover(request, timeout=timeout)
            return {**result, "candidates": result["candidates"][:1]}

        def read(self, request, *, timeout):
            result = super().read(request, timeout=timeout)
            self.receipt = {**result, "items": [{**item, "state": "summarized"} for item in result["items"]]}
            raise LostOwnerReceipt

        def read_status(self, run_id, *, timeout):
            self.status_calls.append(run_id)
            assert run_id == self.read_calls[0]["run_id"]
            return self.receipt

    origins = []
    for name in ("original", "independent"):
        store = RefreshStore(tmp_path / name)
        store.configure(settings, None)
        owner = OneOriginal()
        with pytest.raises(LostOwnerReceipt):
            run_tick(store, owner, Deployment(), now=TIME)
        active = store.load()["current"]
        first, = owner.read_calls
        assert active["reading_batch"]["request"] == first
        assert active["reading_batch"]["dispatch_admitted"] is True
        assert active["usage"]["reading_runs"][first["run_id"]] == {"cost_state": "unknown"}

        run_tick(store, owner, Deployment(), now=TIME)
        assert owner.read_calls == [first] and owner.status_calls == [first["run_id"]]
        assert store.load()["last_run"]["counts"]["summarized"] == 1
        origins.append((active["run_id"], first))

    (left_slot, left), (right_slot, right) = origins
    assert left_slot == right_slot and left["sources"] == right["sources"]
    assert left["run_id"] != right["run_id"]


def test_out_of_window_published_candidates_are_skipped_without_poisoning_watermarks(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report", "quarterly_report"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )

    class OutOfWindowOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [
                    {
                        "provider": "sec",
                        "provider_document_id": "too-old-annual",
                        "source_market": "US",
                        "document_kind": "annual_report",
                        "published_at": "2024-03-15",
                        "source_ref": {**SOURCE, "document_id": "old-doc"},
                    },
                    {
                        "provider": "sec",
                        "provider_document_id": "future-quarterly",
                        "source_market": "US",
                        "document_kind": "quarterly_report",
                        "published_at": "2027-01-10",
                        "source_ref": {**SOURCE, "document_id": "future-doc"},
                    },
                    {
                        "provider": "sec",
                        "provider_document_id": "in-window-annual",
                        "source_market": "US",
                        "document_kind": "annual_report",
                        "published_at": "2026-11-20",
                        "source_ref": SOURCE,
                    },
                ],
                "coverage": "complete",
                "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 100},
                "reason_codes": [],
            }

    owners = OutOfWindowOwners()
    run_tick(store, owners, Deployment(), now=TIME)
    state = store.load()
    done = state["last_run"]
    assert done["state"] == "completed"
    assert done["counts"]["candidates"] == 1
    assert done["counts"]["reused"] == 1
    assert "discovery_publication_unverified" not in done["reason_codes"]
    assert "discovery_partial" not in done["reason_codes"]
    assert len(state["watermarks"]) == 2
    assert set(state["watermarks"].values()) == {"2026-11-23"}


def test_per_kind_watermark_advances_for_succeeded_kinds_when_another_kind_fails(tmp_path):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report", "quarterly_report"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )

    class MixedKindOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [
                    {
                        "provider": "sec",
                        "provider_document_id": "good-annual",
                        "source_market": "US",
                        "document_kind": "annual_report",
                        "published_at": "2026-11-20",
                        "source_ref": SOURCE,
                    },
                    {
                        "provider": "sec",
                        "provider_document_id": "missing-date-quarterly",
                        "source_market": "US",
                        "document_kind": "quarterly_report",
                        "published_at": None,
                    },
                ],
                "coverage": "complete",
                "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 80},
                "reason_codes": [],
            }

    run_tick(store, MixedKindOwners(), Deployment(), now=TIME)
    state = store.load()
    done = state["last_run"]
    annual_key = stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "annual_report"])
    quarterly_key = stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "quarterly_report"])
    assert state["watermarks"] == {annual_key: "2026-11-23"}
    assert quarterly_key not in state["watermarks"]
    assert done["state"] == "partial"
    assert "discovery_publication_unverified" in done["reason_codes"]
    assert "discovery_partial" in done["reason_codes"]


def test_out_of_scope_suspended_work_is_dropped_and_not_carried_eternally(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    new_roster = {"mode": "universe", "universe_id": "new-scope"}
    second = {**IDENTITY, "entity_id": "issuer-2", "listing_id": "listing-2", "ticker": "CTWO"}

    class ScopeOwners(Owners):
        def roster(self, scope, cursor, snapshot, *, timeout):
            if scope == new_roster:
                return {"snapshot_id": "snap-new", "items": [second], "next_cursor": None, "reason_codes": []}
            return {"snapshot_id": "snap-old", "items": [IDENTITY], "next_cursor": None, "reason_codes": []}

        def discover(self, request, *, timeout):
            entity = request["identity"]["entity_id"]
            if entity == "issuer-2":
                return {
                    "candidates": [],
                    "coverage": "complete",
                    "next_cursor": None,
                    "usage": {"http_requests": 1, "response_bytes": 10},
                    "reason_codes": [],
                }
            return {
                "candidates": [
                    {
                        "provider": "sec",
                        "provider_document_id": "old-pending",
                        "source_market": "US",
                        "document_kind": "annual_report",
                        "published_at": request["as_of_date"],
                    },
                ],
                "coverage": "complete",
                "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20},
                "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            raise OwnerUnavailable("provider_down")

    owners = ScopeOwners()
    run_tick(store, owners, Deployment(max_item_attempts=1), now=TIME)
    assert len(store.load()["pending"]) == 1

    store.configure(
        _settings(roster=new_roster, reading_level="off", transcripts_enabled=False, backlog_enabled=False),
        None,
    )
    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=1))
    transition = store.load()
    assert "pending_outside_current_scope" in transition["last_run"]["reason_codes"]
    assert transition["last_run"]["state"] == "completed"
    assert transition["pending"] == {}

    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=2))
    steady = store.load()
    assert steady["pending"] == {}
    assert steady["last_run"]["state"] == "completed"
    assert "pending_outside_current_scope" not in steady["last_run"]["reason_codes"]


@pytest.mark.parametrize("status_recovers", [True, False])
def test_suspended_paid_summary_batch_survives_temporary_removal_without_double_spend(
    tmp_path, status_recovers,
):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(reading_level="summary", transcripts_enabled=False, backlog_enabled=False),
        None,
    )
    second = {**IDENTITY, "entity_id": "issuer-2", "listing_id": "listing-2", "ticker": "CTWO"}
    settled = {"cost_state": "known", "cost_usd": "0.002", "model_requests": 1, "tokens": 120}

    class PaidRosterToggle(Owners):
        members = [IDENTITY]
        status_available = False
        paid_dispatches = 0
        resumed_requests = []

        def roster(self, scope, cursor, snapshot, *, timeout):
            return {
                "snapshot_id": "snap-" + ",".join(m["entity_id"] for m in self.members),
                "items": list(self.members),
                "next_cursor": None,
                "reason_codes": [],
            }

        def discover(self, request, *, timeout):
            entity = request["identity"]["entity_id"]
            if entity != IDENTITY["entity_id"]:
                return {
                    "candidates": [], "coverage": "complete", "next_cursor": None,
                    "usage": {"http_requests": 1, "response_bytes": 10}, "reason_codes": [],
                }
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "paid-doc-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"], "source_ref": SOURCE,
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 25}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            self.read_calls.append(request)
            self.paid_dispatches += 1
            self.receipt = {
                "items": [{
                    "source_ref": ref, "state": "summarized", "reused": False,
                    "result_ref": "paid-artifact", "reason_codes": [],
                } for ref in request["sources"]],
                "usage": settled,
                "reason_codes": [],
            }
            raise OwnerUnavailable("original_read_reply_lost")

        def read_status(self, run_id, *, timeout):
            self.status_calls.append(run_id)
            if not self.status_available:
                raise OwnerUnavailable("reading_status_unavailable")
            return self.receipt

        def resume_read(self, request, *, timeout):
            self.resumed_requests.append(request)
            return self.receipt

    owners = PaidRosterToggle()
    # Day 0: paid summary dispatched for issuer-1, reply lost -> pending with original run_id.
    run_tick(store, owners, Deployment(), now=TIME, resume_read=owners.resume_read)
    original, = owners.read_calls
    assert owners.paid_dispatches == 1
    assert len(store.load()["pending"]) == 1

    # Day 1: issuer-1 temporarily leaves a complete roster -> suspended paid item MUST stay in pending.
    owners.members = [second]
    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=1), resume_read=owners.resume_read)
    after_removal = store.load()
    assert len(after_removal["pending"]) == 1
    retained, = after_removal["pending"].values()
    assert retained["reading_batch"]["request"]["run_id"] == original["run_id"]
    assert owners.paid_dispatches == 1

    # Day 2: issuer-1 returns -> must recover via read_status/resume_read using original run_id, zero double-spend.
    owners.members = [IDENTITY]
    owners.status_available = status_recovers
    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=2), resume_read=owners.resume_read)
    assert owners.paid_dispatches == 1
    assert owners.read_calls == [original]
    assert owners.status_calls == [original["run_id"], original["run_id"]]
    assert owners.resumed_requests == ([] if status_recovers else [original])
    done = store.load()
    assert done["pending"] == {}
    assert done["last_run"]["counts"]["summarized"] == 1
    assert done["last_run"]["usage"]["owner_cost_unknown"] == 0


def test_partial_roster_preserves_suspended_pending_filings_until_roster_recovers(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)

    class FlakyRosterOwners(Owners):
        roster_degraded = False
        fail_acquire = True

        def roster(self, scope, cursor, snapshot, *, timeout):
            if self.roster_degraded:
                return {
                    "snapshot_id": "snap-degraded",
                    "items": [],
                    "next_cursor": None,
                    "reason_codes": ["roster_identity_unavailable"],
                }
            return {
                "snapshot_id": "snap-full",
                "items": [IDENTITY],
                "next_cursor": None,
                "reason_codes": [],
            }

        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "pending-filing-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"],
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            if self.fail_acquire:
                raise OwnerUnavailable("provider_down")
            return super().acquire(key, kind, request, timeout=timeout, run_id=run_id)

    owners = FlakyRosterOwners()
    run_tick(store, owners, Deployment(max_item_attempts=1), now=TIME)
    assert len(store.load()["pending"]) == 1

    # Transient listing failure omits issuer-1 from roster with non-empty reason_codes.
    owners.roster_degraded = True
    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=1))
    degraded = store.load()
    assert degraded["last_run"]["state"] == "partial"
    assert "roster_identity_unavailable" in degraded["last_run"]["reason_codes"]
    assert len(degraded["pending"]) == 1

    # Roster recovers on next tick -> preserved pending filing is acquired cleanly.
    owners.roster_degraded = False
    owners.fail_acquire = False
    run_tick(store, owners, Deployment(), now=TIME + timedelta(days=2))
    recovered = store.load()
    assert recovered["pending"] == {}
    assert recovered["last_run"]["state"] == "completed"
    assert recovered["last_run"]["counts"]["downloaded"] == 1


def test_resumed_pre_d2_mid_pagination_partial_discovery_fails_closed_on_watermarks(tmp_path):
    store = RefreshStore(tmp_path)
    settings = _settings(
        document_kinds=["annual_report", "quarterly_report"],
        reading_level="off",
        transcripts_enabled=False,
        backlog_enabled=False,
    )
    store.configure(settings, None)
    run = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    # Simulate an upgraded pre-D2 run already mid-pagination after a partial page 1.
    run.pop("discovery_failed_kinds", None)
    run.update(
        roster_snapshot_id="snap-pre-d2",
        roster_cursor=None,
        members=[IDENTITY],
        discovery_index=0,
        discovery_cursor="page-two",
        discovery_cursors=["page-two"],
        discovery_complete=False,
    )
    store.checkpoint(run)

    class CompleteTailPage(Owners):
        def discover(self, request, *, timeout):
            assert request["cursor"] == "page-two"
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "tail-annual",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"], "source_ref": SOURCE,
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20}, "reason_codes": [],
            }

    run_tick(store, CompleteTailPage(), Deployment(), now=TIME)
    state = store.load()
    assert state["watermarks"] == {}
    assert state["last_run"]["state"] == "partial"
    assert "discovery_partial" in state["last_run"]["reason_codes"]


@pytest.mark.parametrize(
    ("coverage", "kind_coverage", "expect_annual_watermark"),
    [
        ("unavailable", {"annual_report": "complete", "quarterly_report": "unavailable"}, False),
        ("partial", {"annual_report": "complete", "quarterly_report": "complete"}, False),
        ("partial", {"annual_report": "complete", "quarterly_report": "partial"}, True),
    ],
)
def test_discovery_coverage_and_kind_coverage_contradictions_fail_closed(
    tmp_path, coverage, kind_coverage, expect_annual_watermark,
):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report", "quarterly_report"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )

    class CoverageOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "annual-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"], "source_ref": SOURCE,
                }],
                "coverage": coverage,
                "kind_coverage": kind_coverage,
                "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20},
                "reason_codes": [],
            }

    run_tick(store, CoverageOwners(), Deployment(), now=TIME)
    state = store.load()
    annual_key = stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "annual_report"])
    if expect_annual_watermark:
        assert state["watermarks"] == {annual_key: "2026-11-23"}
    else:
        assert state["watermarks"] == {}
    assert state["last_run"]["state"] == "partial"
    assert "discovery_partial" in state["last_run"]["reason_codes"]


def test_acquire_yields_cleanly_at_tick_tail_without_stamping_acquire_run(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    observed: list[tuple[str, float]] = []

    class TwoFilingsOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": "doc-1",
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"],
                    },
                    {
                        "provider": "sec", "provider_document_id": "doc-2",
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"],
                    },
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            observed.append((request["provider_document_id"], timeout))
            if len(observed) == 1:
                # 530s elapsed out of 540s -> 10s remaining (< 15s fixed tail grace).
                clock.now += 530.0
            return super().acquire(key, kind, request, timeout=timeout, run_id=run_id)

    owners = TwoFilingsOwners()
    options = Deployment(
        tick_seconds=540,
        acquisition={"max_bytes": 64 * 1024 * 1024, "timeout_seconds": 180, "max_cost_usd": "0.00"},
    )
    run_tick(store, owners, options, now=TIME)
    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "acquiring"
    assert observed == [("doc-1", 180.0)]
    assert mid["counts"]["downloaded"] == 1 and mid["counts"]["failed"] == 0
    assert mid["partial"] is False and mid["reason_codes"] == []
    pending_items = [item for item in mid["work"].values() if item["acquire_state"] == "pending"]
    assert len(pending_items) == 1
    assert "acquire_run" not in pending_items[0]

    # Next tick starts fresh with a full 540s budget -> doc-2 gets the full 180s timeout.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed"
    assert done["counts"]["downloaded"] == 2 and done["counts"]["failed"] == 0
    assert observed == [("doc-1", 180.0), ("doc-2", 180.0)]


def test_acquire_executes_normally_on_small_tick_and_respects_threshold_boundary(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    observed: list[tuple[str, float]] = []

    class ThreeFilingsOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": f"small-{idx}",
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"],
                    }
                    for idx in (1, 2, 3)
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            observed.append((request["provider_document_id"], timeout))
            if len(observed) == 1:
                # 7.5s elapsed of 10s -> remaining is exactly 2.5s == min_acquire_seconds.
                clock.now += 7.5
            elif len(observed) == 2:
                # 7.6s elapsed of 10s -> remaining is 2.4s < 2.5s -> third must yield.
                clock.now += 0.1
            return super().acquire(key, kind, request, timeout=timeout, run_id=run_id)

    owners = ThreeFilingsOwners()
    options = Deployment(
        tick_seconds=10,
        acquisition={"max_bytes": 64 * 1024 * 1024, "timeout_seconds": 120, "max_cost_usd": "0.00"},
    )
    run_tick(store, owners, options, now=TIME)
    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "acquiring"
    assert [doc for doc, _ in observed] == ["small-1", "small-2"]
    assert observed[0][1] == 10.0 and observed[1][1] == 2.5
    pending_items = [item for item in mid["work"].values() if item["acquire_state"] == "pending"]
    assert len(pending_items) == 1 and "acquire_run" not in pending_items[0]

    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["downloaded"] == 3
    assert [doc for doc, _ in observed] == ["small-1", "small-2", "small-3"]


def test_load_deployment_validates_lookback_days_by_kind_and_status_limits(tmp_path):
    import json
    from filing_fetch.refresh.ff_refresh_deployment import load_deployment

    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"schema_version": "ff-scheduled-refresh-deployment/1"}), encoding="utf-8")
    loaded_plain = load_deployment(plain)
    assert loaded_plain.lookback_days_by_kind == {}
    assert "lookback_days_by_kind" not in loaded_plain.status_limits()

    configured = tmp_path / "configured.json"
    configured.write_text(json.dumps({
        "schema_version": "ff-scheduled-refresh-deployment/1",
        "lookback_days": 400,
        "lookback_days_by_kind": {"prospectus": 13500},
    }), encoding="utf-8")
    loaded = load_deployment(configured)
    assert loaded.lookback_days == 400
    assert loaded.lookback_days_by_kind == {"prospectus": 13500}
    assert loaded.status_limits()["lookback_days_by_kind"] == {"prospectus": 13500}

    empty_map = tmp_path / "empty.json"
    empty_map.write_text(json.dumps({
        "schema_version": "ff-scheduled-refresh-deployment/1",
        "lookback_days_by_kind": {},
    }), encoding="utf-8")
    loaded_empty = load_deployment(empty_map)
    assert loaded_empty.lookback_days_by_kind == {}
    assert "lookback_days_by_kind" not in loaded_empty.status_limits()


@pytest.mark.parametrize("bad_value", [
    None,
    [],
    "prospectus",
    {"PROSPECTUS": 13500},
    {"bad-kind": 13500},
    {"": 13500},
    {"1kind": 13500},
    {"prospectus": 0},
    {"prospectus": -30},
    {"prospectus": True},
    {"prospectus": 13500.5},
    {"prospectus": "13500"},
    {"prospectus": 36501},
    {"prospectus": 10**9},
])
def test_load_deployment_rejects_invalid_lookback_days_by_kind(tmp_path, bad_value):
    import json
    from filing_fetch.refresh.ff_refresh_deployment import load_deployment

    config = tmp_path / "bad.json"
    config.write_text(json.dumps({
        "schema_version": "ff-scheduled-refresh-deployment/1",
        "lookback_days_by_kind": bad_value,
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="lookback_days_by_kind"):
        load_deployment(config)


def test_per_kind_lookback_splits_prospectus_backfill_then_collapses_once_watermarked(tmp_path):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    kinds = ["annual_report", "semi_annual_report", "quarterly_report", "prospectus"]
    store.configure(
        _settings(
            document_kinds=kinds,
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    options = Deployment(
        lookback_days=400,
        lookback_days_by_kind={"prospectus": 13500},
        overlap_days=7,
    )

    class MultiKindOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            candidates = []
            if "annual_report" in request["document_kinds"]:
                candidates.append({
                    "provider": "sec", "provider_document_id": "annual-2026",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": "2026-11-20", "source_ref": SOURCE,
                })
            if "prospectus" in request["document_kinds"] and request["since_date"] <= "2019-06-15":
                candidates.append({
                    "provider": "sec", "provider_document_id": "prospectus-2019",
                    "source_market": "US", "document_kind": "prospectus",
                    "published_at": "2019-06-15",
                    "source_ref": {**SOURCE, "document_id": "prospectus-doc"},
                })
            return {
                "candidates": candidates,
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 50}, "reason_codes": [],
            }

    owners = MultiKindOwners()
    # Run 1 (no watermarks): periodic reports stay at 400d while prospectus scans 13500d separately.
    run_tick(store, owners, options, now=TIME)
    expected_periodic_since = (TIME.date() - timedelta(days=400)).isoformat()
    expected_prospectus_since = (TIME.date() - timedelta(days=13500)).isoformat()
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (["annual_report", "semi_annual_report", "quarterly_report"], expected_periodic_since),
        (["prospectus"], expected_prospectus_since),
    ]
    state = store.load()
    assert state["last_run"]["state"] == "completed"
    assert state["last_run"]["counts"]["candidates"] == 2
    assert state["last_run"]["counts"]["reused"] == 2
    expected_keys = {
        stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], kind])
        for kind in kinds
    }
    assert set(state["watermarks"]) == expected_keys
    assert set(state["watermarks"].values()) == {"2026-11-23"}

    # Run 2 (all 4 kinds watermarked on 2026-11-23): collapses back into ONE single discover() call.
    owners.discovery_calls.clear()
    run_tick(store, owners, options, now=TIME + timedelta(days=1))
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (kinds, (TIME.date() - timedelta(days=7)).isoformat()),
    ]
    assert store.load()["last_run"]["state"] == "completed"


def test_adding_prospectus_to_watermarked_periodic_kinds_keeps_periodic_overlap_narrow(tmp_path):
    store = RefreshStore(tmp_path)
    periodic = ["annual_report", "semi_annual_report", "quarterly_report"]
    options = Deployment(
        lookback_days=400,
        lookback_days_by_kind={"prospectus": 13500},
        overlap_days=7,
    )

    class EmptyOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 10}, "reason_codes": [],
            }

    owners = EmptyOwners()
    store.configure(
        _settings(document_kinds=periodic, reading_level="off", transcripts_enabled=False, backlog_enabled=False),
        None,
    )
    # Day 1: periodic reports finish initial 400d backfill and acquire watermarks on 2026-11-23.
    run_tick(store, owners, options, now=TIME)
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (periodic, (TIME.date() - timedelta(days=400)).isoformat()),
    ]

    # Day 2: operator enables prospectus; periodic reports stay on 7d overlap while prospectus runs 13500d.
    owners.discovery_calls.clear()
    all_kinds = [*periodic, "prospectus"]
    store.configure(
        _settings(document_kinds=all_kinds, reading_level="off", transcripts_enabled=False, backlog_enabled=False),
        None,
    )
    day2 = TIME + timedelta(days=1)
    run_tick(store, owners, options, now=day2)
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (periodic, (TIME.date() - timedelta(days=7)).isoformat()),
        (["prospectus"], (day2.date() - timedelta(days=13500)).isoformat()),
    ]

    # Day 3: all 4 kinds share the 2026-11-24 watermark -> collapses back to 1 call per member.
    owners.discovery_calls.clear()
    run_tick(store, owners, options, now=TIME + timedelta(days=2))
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (all_kinds, (day2.date() - timedelta(days=7)).isoformat()),
    ]


def test_per_kind_discovery_group_cursor_resumes_across_ticks_without_bucket_shift(tmp_path):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    settings = _settings(
        document_kinds=["annual_report", "quarterly_report"],
        reading_level="off",
        transcripts_enabled=False,
        backlog_enabled=False,
    )
    store.configure(settings, None)
    # Pre-seed annual_report with an older watermark (2026-11-10 -> since 2026-11-03)
    # while quarterly_report has no watermark (lookback_days=7 -> since 2026-11-16).
    # Once bucket 0 advances annual_report's watermark to 2026-11-23, its recomputed
    # since_date would collide with 2026-11-16; freezing groups prevents skipping bucket 1.
    annual_key = stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "annual_report"])
    quarterly_key = stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "quarterly_report"])
    bootstrap = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    bootstrap.update(roster_snapshot_id="snap-1", roster_cursor=None, members=[IDENTITY])
    # Simulate an existing persisted run that does not yet carry discovery_group_index/discovery_groups.
    bootstrap.pop("discovery_group_index", None)
    bootstrap.pop("discovery_groups", None)
    store.checkpoint(bootstrap, watermarks={annual_key: "2026-11-10"})

    class BucketOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 10}, "reason_codes": [],
            }

    owners = BucketOwners()
    options = Deployment(metadata_pages=1, lookback_days=7, overlap_days=7)
    # Tick 1 runs bucket 0 (annual_report) and stops after 1 page.
    run_tick(store, owners, options, now=TIME)
    mid = store.load()
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (["annual_report"], "2026-11-03"),
    ]
    assert mid["watermarks"] == {annual_key: "2026-11-23"}
    assert mid["current"]["discovery_index"] == 0
    assert mid["current"]["discovery_group_index"] == 1

    # Tick 2 resumes at bucket 1 (quarterly_report) cleanly without losing or shifting it.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()
    assert [(call["document_kinds"], call["since_date"]) for call in owners.discovery_calls] == [
        (["annual_report"], "2026-11-03"),
        (["quarterly_report"], "2026-11-16"),
    ]
    assert done["watermarks"] == {annual_key: "2026-11-23", quarterly_key: "2026-11-23"}
    assert done["last_run"]["state"] == "completed"


def test_prospectus_candidate_flows_end_to_end_through_request_wire_operation_and_reading(tmp_path):
    from filing_fetch.transport.ff_errors import FilingFetchError
    from filing_fetch.jobs.ff_job_contracts import FF_JOB_SCHEMA_VERSION, build_result_view, validate_submit_body
    import filing_fetch.transport.ff_v2_envelope as ff_v2_envelope
    from filing_fetch.adapters.catalog_wire import source_arguments
    from filing_fetch.domain.filing_request import validate_request
    from filing_fetch.domain.operations import interpret_pathless_operation
    from filing_fetch.domain.requests import bind_source_scope, has_acquisition_identity

    cn_member = {
        "entity_id": "cn-issuer-600519",
        "listing_id": "cn-listing-600519",
        "market": "CN",
        "ticker": "600519",
        "exchange": "SSE",
    }
    cn_identity = {
        "canonical_name": "Kweichow Moutai Co., Ltd.",
        "market": "CN",
        "exchange": "SSE",
        "ticker": "600519",
        "security_id": "600519",
        "match_basis": "ticker",
        "matched_value": "600519",
        "verified": True,
        "active": True,
    }
    sha = "a" * 64
    prospectus_ref = {
        "schema_version": "2.0",
        "document_id": f"urn:company-wiki:document:sha256:{sha}",
        "source_id": f"urn:company-wiki:source:sha256:{sha}",
        "content_sha256": sha,
        "byte_size": 245760,
        "mime_type": "application/pdf",
    }
    captured: dict[str, object] = {}

    class ProspectusOwners(Owners):
        def roster(self, scope, cursor, snapshot, *, timeout):
            return {"snapshot_id": "cn-snap", "items": [cn_member], "next_cursor": None, "reason_codes": []}

        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [{
                    "provider": "cninfo",
                    "provider_document_id": "1206447929",
                    "source_market": "CN",
                    "document_kind": "prospectus",
                    "published_at": "2019-06-15",
                    "fiscal_period": None,
                }],
                "coverage": "complete",
                "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 128},
                "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            captured["kind"] = kind
            captured["request"] = dict(request)
            submit = validate_submit_body({
                "schema_version": FF_JOB_SCHEMA_VERSION,
                "command_id": run_id,
                "kind": kind,
                "idempotency_key": key,
                "request": request,
            })
            normalized = bind_source_scope(
                submit["request"], source_identity=cn_identity, source_market="CN",
            )
            assert has_acquisition_identity(normalized)
            argv = source_arguments(normalized)
            captured["argv"] = argv
            operation_payload = {
                "operation_schema_version": "1.0",
                "operation": "ensure",
                "status": "completed",
                "request_id": "urn:company-wiki:source-request:sha256:" + "f" * 64,
                "outcome": "downloaded_new",
                "download_events": 1,
                "policy_hash": "b" * 64,
                "source_ref": prospectus_ref,
                "candidate": {
                    "source_ref": prospectus_ref,
                    "document_id": prospectus_ref["document_id"],
                    "source_id": prospectus_ref["source_id"],
                    "title": "首次公开发行股票招股说明书",
                    "document_kind": "prospectus",
                    "fiscal_year": None,
                    "fiscal_period": None,
                    "period_end": None,
                    "form_type": None,
                    "market": "CN",
                    "security_id": "600519",
                    "language": "zh",
                    "published_date": "2019-06-15",
                    "snapshot_sha256": sha,
                    "content_sha256": sha,
                    "provider": "cninfo",
                    "provider_document_id": "1206447929",
                    "byte_size": 245760,
                    "mime_type": "application/pdf",
                },
            }
            stats = {"calls": 2, "downloads": 0}
            handle = interpret_pathless_operation(
                operation_payload,
                operation="ensure",
                request=submit["request"],
                company_identity=cn_identity,
                stats=stats,
            )
            captured["handle"] = handle
            envelope = ff_v2_envelope.success_envelope(
                submit["request"], handle, {"status": "not_requested", "retryable": False}, stats,
            )
            result_view = build_result_view(kind, envelope, stats)
            record = {
                "owner_job_id": "ffjob-1234567890ab",
                "status": "succeeded",
                "cost_state": "known",
                "cost": {"value": "0.00"},
                "result": result_view,
                "kind": kind,
            }
            self.jobs[key] = record
            return record

    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["prospectus"],
            reading_level="local",
            transcripts_enabled=True,
            backlog_enabled=False,
        ),
        None,
    )
    owners = ProspectusOwners()
    options = Deployment(lookback_days=400, lookback_days_by_kind={"prospectus": 13500})
    run_tick(store, owners, options, now=TIME)

    request = captured["request"]
    assert isinstance(request, dict)
    assert captured["kind"] == "filing.acquire"
    assert request["mode"] == "latest_as_of"
    assert request["document_kind"] == "prospectus"
    assert request["provider"] == "cninfo"
    assert request["provider_document_id"] == "1206447929"
    assert "fiscal_year" not in request and "fiscal_period" not in request
    assert request["acquisition_limits"]["max_cost_usd"] == "0.00"

    argv = captured["argv"]
    assert isinstance(argv, list)
    assert argv[argv.index("--document-kind") + 1] == "prospectus"
    assert argv[argv.index("--provider") + 1] == "cninfo"
    assert argv[argv.index("--provider-document-id") + 1] == "1206447929"
    assert argv[argv.index("--mode") + 1] == "latest_as_of"
    assert argv[argv.index("--max-download-cost-usd") + 1] == "0.00"
    assert "--fiscal-year" not in argv and "--fiscal-period" not in argv

    handle = captured["handle"]
    assert isinstance(handle, dict)
    assert handle["document_kind"] == "prospectus"
    assert handle["fiscal_year"] is None and handle["fiscal_period"] is None

    # Scheduled reading accepted the prospectus SourceRef and completed cleanly without spawning a transcript job.
    assert len(owners.jobs) == 1
    assert len(owners.read_calls) == 1
    assert owners.read_calls[0]["sources"] == [prospectus_ref]
    done = store.load()["last_run"]
    assert done["state"] == "completed"
    assert done["counts"]["downloaded"] == 1 and done["counts"]["read"] == 1

    # Strict validation for periodic reports and mode/fiscal_year constraints stays intact.
    with pytest.raises(FilingFetchError, match="fiscal_year"):
        validate_request({
            **request,
            "document_kind": "annual_report",
            "mode": "exact",
        })
    with pytest.raises(FilingFetchError, match="fiscal_year"):
        validate_request({
            **request,
            "mode": "latest_as_of",
            "fiscal_year": 2019,
        })


def test_discover_owner_unavailable_advances_to_next_group_without_skipping_member(tmp_path):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    periodic = ["annual_report", "semi_annual_report", "quarterly_report"]
    store.configure(
        _settings(
            document_kinds=[*periodic, "prospectus"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )

    class Group0DownOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            if "annual_report" in request["document_kinds"]:
                raise OwnerUnavailable("incremental_discover_unavailable")
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "prospectus-2019",
                    "source_market": "US", "document_kind": "prospectus",
                    "published_at": "2019-06-15", "source_ref": SOURCE,
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

    owners = Group0DownOwners()
    options = Deployment(lookback_days=400, lookback_days_by_kind={"prospectus": 13500})
    run_tick(store, owners, options, now=TIME)

    assert [call["document_kinds"] for call in owners.discovery_calls] == [periodic, ["prospectus"]]
    state = store.load()
    prospectus_key = stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "prospectus"])
    assert state["watermarks"] == {prospectus_key: "2026-11-23"}
    assert state["last_run"]["state"] == "partial"
    assert "incremental_discover_unavailable" in state["last_run"]["reason_codes"]
    assert state["last_run"]["counts"]["candidates"] == 1
    assert state["last_run"]["counts"]["reused"] == 1


def test_discover_tick_deadline_yields_without_skipping_group_or_member(tmp_path, monkeypatch):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    periodic = ["annual_report", "semi_annual_report", "quarterly_report"]
    store.configure(
        _settings(
            document_kinds=[*periodic, "prospectus"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    admit = store.admit
    discover_admissions = 0

    def expire_on_second_group_admission(run, stage, reference, when):
        nonlocal discover_admissions
        accepted = admit(run, stage, reference, when)
        if stage == "discovery":
            discover_admissions += 1
            if discover_admissions == 2:
                # Tick deadline elapses after admission and before progress.timeout().
                clock.now += 600.0
        return accepted

    monkeypatch.setattr(store, "admit", expire_on_second_group_admission)

    class DeadlineOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 10}, "reason_codes": [],
            }

    owners = DeadlineOwners()
    options = Deployment(tick_seconds=540, lookback_days=400, lookback_days_by_kind={"prospectus": 13500})
    run_tick(store, owners, options, now=TIME)

    mid = store.load()
    assert [call["document_kinds"] for call in owners.discovery_calls] == [periodic]
    assert mid["current"] is not None
    assert mid["current"]["state"] == "discovering"
    assert mid["current"]["discovery_index"] == 0
    assert mid["current"]["discovery_group_index"] == 1
    assert mid["current"]["partial"] is False
    assert "scheduled_tick_deadline" in mid["current"]["reason_codes"]

    # Tick 2 resumes at Group 1 (prospectus) with fresh tick budget and completes cleanly.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()
    assert [call["document_kinds"] for call in owners.discovery_calls] == [periodic, ["prospectus"]]
    expected_keys = {
        stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], kind])
        for kind in (*periodic, "prospectus")
    }
    assert set(done["watermarks"]) == expected_keys
    assert done["last_run"]["state"] == "completed"


def test_load_deployment_rejects_excessive_lookback_and_overlap_days(tmp_path):
    import json
    from filing_fetch.refresh.ff_refresh_deployment import MAX_LOOKBACK_DAYS, load_deployment

    valid = tmp_path / "max.json"
    valid.write_text(json.dumps({
        "schema_version": "ff-scheduled-refresh-deployment/1",
        "lookback_days": MAX_LOOKBACK_DAYS,
        "overlap_days": MAX_LOOKBACK_DAYS,
        "lookback_days_by_kind": {"prospectus": MAX_LOOKBACK_DAYS},
    }), encoding="utf-8")
    loaded = load_deployment(valid)
    assert loaded.lookback_days == MAX_LOOKBACK_DAYS
    assert loaded.overlap_days == MAX_LOOKBACK_DAYS
    assert loaded.lookback_days_by_kind == {"prospectus": MAX_LOOKBACK_DAYS}

    for field in ("lookback_days", "overlap_days"):
        bad = tmp_path / f"bad-{field}.json"
        bad.write_text(json.dumps({
            "schema_version": "ff-scheduled-refresh-deployment/1",
            field: MAX_LOOKBACK_DAYS + 1,
        }), encoding="utf-8")
        with pytest.raises(ValueError, match=field):
            load_deployment(bad)


def test_programmatic_huge_lookback_clamps_to_date_min_without_overflow(tmp_path):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report", "prospectus"],
            reading_level="local",
            transcripts_enabled=False,
            backlog_enabled=True,
        ),
        None,
    )
    backlog_since: list[str] = []

    class ClampOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 10}, "reason_codes": [],
            }

        def backlog(self, request, *, timeout):
            backlog_since.append(request["since_date"])
            return {"sources": [], "next_cursor": None, "coverage": "complete", "reason_codes": []}

    owners = ClampOwners()
    options = Deployment(
        lookback_days=10**9,
        lookback_days_by_kind={"prospectus": 10**9},
        overlap_days=10**9,
    )
    # Day 1 (unwatermarked) clamps lookback_days and lookback_days_by_kind to 0001-01-01.
    run_tick(store, owners, options, now=TIME)
    assert [call["since_date"] for call in owners.discovery_calls] == ["0001-01-01"]
    assert backlog_since == ["0001-01-01"]
    assert store.load()["last_run"]["state"] == "completed"

    # Day 2 (watermarked) clamps huge overlap_days to 0001-01-01 as well.
    owners.discovery_calls.clear()
    backlog_since.clear()
    run_tick(store, owners, options, now=TIME + timedelta(days=1))
    assert [call["since_date"] for call in owners.discovery_calls] == ["0001-01-01"]
    assert backlog_since == ["0001-01-01"]
    assert store.load()["last_run"]["state"] == "completed"


def test_legacy_mid_cursor_resumption_ignores_lookback_days_by_kind_and_resets_group_index(tmp_path):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    kinds = ["annual_report", "prospectus"]
    settings = _settings(
        document_kinds=kinds,
        reading_level="off",
        transcripts_enabled=False,
        backlog_enabled=False,
    )
    store.configure(settings, None)
    run = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    run.pop("discovery_groups", None)
    run.update(
        roster_snapshot_id="snap-legacy",
        roster_cursor=None,
        members=[IDENTITY],
        discovery_index=0,
        discovery_group_index=5,
        discovery_cursor="page-two",
        discovery_cursors=["page-two"],
        discovery_complete=True,
    )
    store.checkpoint(run)

    class LegacyCursorOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 10}, "reason_codes": [],
            }

    owners = LegacyCursorOwners()
    options = Deployment(lookback_days=400, lookback_days_by_kind={"prospectus": 13500}, overlap_days=7)
    run_tick(store, owners, options, now=TIME)

    expected_legacy_since = (TIME.date() - timedelta(days=400)).isoformat()
    assert len(owners.discovery_calls) == 1
    call = owners.discovery_calls[0]
    assert call["cursor"] == "page-two"
    assert call["document_kinds"] == kinds
    assert call["since_date"] == expected_legacy_since
    state = store.load()
    assert state["last_run"]["state"] == "completed"
    expected_keys = {
        stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], kind])
        for kind in kinds
    }
    assert set(state["watermarks"]) == expected_keys

    # Also verify a fresh member with missing discovery_groups and stale discovery_group_index resets to 0.
    owners.discovery_calls.clear()
    day2 = TIME + timedelta(days=1)
    fresh_store = RefreshStore(tmp_path / "stale-idx")
    fresh_store.configure(settings, None)
    fresh_run = fresh_store.begin(due_slot(settings["cadence"], day2), fresh_store.load()["revision"], day2)
    fresh_run.pop("discovery_groups", None)
    fresh_run.update(
        roster_snapshot_id="snap-stale",
        roster_cursor=None,
        members=[IDENTITY],
        discovery_index=0,
        discovery_group_index=3,
        discovery_cursor=None,
    )
    fresh_store.checkpoint(fresh_run)
    run_tick(fresh_store, owners, options, now=day2)
    assert [(c["document_kinds"], c["since_date"]) for c in owners.discovery_calls] == [
        (["annual_report"], (day2.date() - timedelta(days=400)).isoformat()),
        (["prospectus"], (day2.date() - timedelta(days=13500)).isoformat()),
    ]


def test_discover_consuming_tick_yields_at_acquire_tail_then_next_tick_acquires_cleanly(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    observed_acquires: list[tuple[str, float]] = []

    class SlowDiscoverOwners(Owners):
        def discover(self, request, *, timeout):
            self.discovery_calls.append(request)
            # Discovery consumes 530s of the 540s tick -> 10s left (< 15s fixed tail grace).
            clock.now += 530.0
            return {
                "candidates": [{
                    "provider": "sec", "provider_document_id": "tail-doc-1",
                    "source_market": "US", "document_kind": "annual_report",
                    "published_at": request["as_of_date"],
                }],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 25}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            observed_acquires.append((request["provider_document_id"], timeout))
            return super().acquire(key, kind, request, timeout=timeout, run_id=run_id)

    owners = SlowDiscoverOwners()
    options = Deployment(
        tick_seconds=540,
        acquisition={"max_bytes": 64 * 1024 * 1024, "timeout_seconds": 180, "max_cost_usd": "0.00"},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "acquiring"
    assert len(owners.discovery_calls) == 1
    assert observed_acquires == []
    assert mid["counts"]["failed"] == 0 and mid["partial"] is False and mid["reason_codes"] == []
    pending, = mid["work"].values()
    assert pending["acquire_state"] == "pending" and "acquire_run" not in pending

    # Tick 2 resumes directly in "acquiring" (no repeat discover) with a full 180s budget.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert len(owners.discovery_calls) == 1
    assert observed_acquires == [("tail-doc-1", 180.0)]
    assert done["state"] == "completed"
    assert done["counts"]["downloaded"] == 1 and done["counts"]["failed"] == 0


def test_discover_yields_cleanly_at_tick_tail_between_members(tmp_path, monkeypatch):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    member_2 = {"entity_id": "issuer-2", "listing_id": "listing-2", "market": "US", "ticker": "CTWO"}
    observed: list[tuple[str, float]] = []

    class TwoMemberOwners(Owners):
        def roster(self, scope, cursor, snapshot, *, timeout):
            return {"snapshot_id": "two-members", "items": [IDENTITY, member_2], "next_cursor": None, "reason_codes": []}

        def discover(self, request, *, timeout):
            ticker = request["identity"]["ticker"]
            observed.append((ticker, timeout))
            if len(observed) == 1:
                # 530s elapsed out of 540s -> 10s left (< 15s fixed tail grace).
                clock.now += 530.0
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 20}, "reason_codes": [],
            }

    owners = TwoMemberOwners()
    options = Deployment(
        tick_seconds=540,
        discovery={"max_bytes": 8 * 1024 * 1024, "timeout_seconds": 180, "max_cost_usd": "0", "max_requests": 6},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()
    assert observed == [("CONE", 180.0)]
    assert mid["current"] is not None
    assert mid["current"]["state"] == "discovering"
    assert mid["current"]["discovery_index"] == 1
    assert mid["current"]["discovery_group_index"] == 0
    assert mid["current"]["discovery_groups"] is None
    assert mid["current"]["partial"] is False
    assert mid["current"]["reason_codes"] == []
    assert not mid["current"].get("failures")

    # Next tick starts fresh with 540s -> CTWO discovers with full 180s timeout and completes.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()
    assert observed == [("CONE", 180.0), ("CTWO", 180.0)]
    assert done["current"] is None
    assert done["last_run"]["state"] == "completed"
    assert done["last_run"]["reason_codes"] == []
    assert set(done["watermarks"]) == {
        stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], "annual_report"]),
        stable_key([member_2["entity_id"], member_2["listing_id"], member_2["market"], "annual_report"]),
    }


def test_discover_yields_cleanly_at_tick_tail_between_groups(tmp_path, monkeypatch):
    from filing_fetch.refresh.ff_refresh_contracts import stable_key

    store = RefreshStore(tmp_path)
    periodic = ["annual_report", "semi_annual_report", "quarterly_report"]
    store.configure(
        _settings(
            document_kinds=[*periodic, "prospectus"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    observed: list[tuple[list[str], float]] = []

    class TwoGroupOwners(Owners):
        def discover(self, request, *, timeout):
            observed.append((list(request["document_kinds"]), timeout))
            if len(observed) == 1:
                # 530s elapsed out of 540s -> 10s left (< 15s fixed tail grace) before prospectus group.
                clock.now += 530.0
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 16}, "reason_codes": [],
            }

    owners = TwoGroupOwners()
    options = Deployment(
        tick_seconds=540,
        lookback_days=400,
        lookback_days_by_kind={"prospectus": 13500},
        discovery={"max_bytes": 8 * 1024 * 1024, "timeout_seconds": 180, "max_cost_usd": "0", "max_requests": 6},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()
    assert observed == [(periodic, 180.0)]
    assert mid["current"] is not None
    assert mid["current"]["state"] == "discovering"
    assert mid["current"]["discovery_index"] == 0
    assert mid["current"]["discovery_group_index"] == 1
    assert mid["current"]["partial"] is False
    assert mid["current"]["reason_codes"] == []
    assert not mid["current"].get("failures")

    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()
    assert observed == [(periodic, 180.0), (["prospectus"], 180.0)]
    assert done["current"] is None
    assert done["last_run"]["state"] == "completed"
    assert done["last_run"]["reason_codes"] == []
    expected_keys = {
        stable_key([IDENTITY["entity_id"], IDENTITY["listing_id"], IDENTITY["market"], kind])
        for kind in (*periodic, "prospectus")
    }
    assert set(done["watermarks"]) == expected_keys


def test_discover_executes_normally_on_small_tick_and_respects_threshold_boundary(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report"],
            reading_level="off",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    members = [
        {"entity_id": f"issuer-{idx}", "listing_id": f"listing-{idx}", "market": "US", "ticker": f"M{idx}"}
        for idx in (1, 2, 3)
    ]
    observed: list[tuple[str, float]] = []

    class ThreeMemberOwners(Owners):
        def roster(self, scope, cursor, snapshot, *, timeout):
            return {"snapshot_id": "three-members", "items": members, "next_cursor": None, "reason_codes": []}

        def discover(self, request, *, timeout):
            ticker = request["identity"]["ticker"]
            observed.append((ticker, timeout))
            if len(observed) == 1:
                # 7.5s elapsed of 10s -> remaining is exactly 2.5s == min_discover_seconds.
                clock.now += 7.5
            elif len(observed) == 2:
                # 7.6s elapsed of 10s -> remaining is 2.4s < 2.5s -> third member must yield.
                clock.now += 0.1
            return {
                "candidates": [],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 12}, "reason_codes": [],
            }

    owners = ThreeMemberOwners()
    options = Deployment(
        tick_seconds=10,
        discovery={"max_bytes": 8 * 1024 * 1024, "timeout_seconds": 120, "max_cost_usd": "0", "max_requests": 6},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "discovering"
    assert mid["discovery_index"] == 2
    assert mid["partial"] is False and mid["reason_codes"] == []
    assert observed == [("M1", 10.0), ("M2", 2.5)]

    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["reason_codes"] == []
    assert [ticker for ticker, _ in observed] == ["M1", "M2", "M3"]
    assert [timeout for _, timeout in observed] == pytest.approx([10.0, 2.5, 10.0])


def test_summary_reading_yields_cleanly_at_tick_tail_then_runs_next_tick(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report"],
            reading_level="summary",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        "filing_fetch.usecases.refresh_progress.time",
        SimpleNamespace(monotonic=lambda: clock.now),
    )
    refs = [{**SOURCE, "document_id": f"sum-doc-{idx}", "source_id": f"sum-src-{idx}"} for idx in range(4)]
    observed: list[tuple[list[str], float]] = []

    class SummaryOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": ref["document_id"],
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"], "source_ref": ref,
                    }
                    for ref in refs
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            self.read_calls.append(request)
            observed.append(([ref["document_id"] for ref in request["sources"]], timeout))
            if len(observed) == 1:
                # 530s elapsed out of 540s -> 10s left (< 15s fixed tail grace).
                clock.now += 530.0
            return {
                "run_id": request["run_id"],
                "items": [
                    {"source_ref": ref, "state": "summarized", "result_ref": f"sum-{ref['document_id']}"}
                    for ref in request["sources"]
                ],
                "usage": {"cost_state": "settled", "cost_usd": "0.02", "model_requests": 1},
                "reason_codes": [],
            }

    owners = SummaryOwners()
    options = Deployment(
        tick_seconds=540,
        reading_documents=6,
        reading={"timeout_seconds": 420, "max_sources": 2},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None
    assert mid["state"] == "reading"
    assert mid["reading_batch"] is None
    assert mid["partial"] is False
    assert mid["reason_codes"] == []
    assert mid["usage"]["owner_cost_unknown"] == 0
    assert observed == [(["sum-doc-0", "sum-doc-1"], 420.0)]
    assert owners.status_calls == []
    remaining_work = [w for w in mid["work"].values() if w.get("read_state") != "summarized"]
    assert len(remaining_work) == 2
    assert all(w.get("reading_batch") is None and "read_attempt" not in w for w in remaining_work)

    # Next tick starts with full 540s budget -> remaining 2 sources summarize cleanly.
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert store.load()["current"] is None
    assert done["state"] == "completed"
    assert done["reason_codes"] == []
    assert done["counts"]["summarized"] == 4
    assert done["usage"]["owner_cost_unknown"] == 0
    assert observed == [
        (["sum-doc-0", "sum-doc-1"], 420.0),
        (["sum-doc-2", "sum-doc-3"], 420.0),
    ]


@pytest.mark.parametrize("saved_location", ["active_on_run", "saved_on_work"])
def test_unadmitted_saved_summary_batch_yields_cleanly_at_tick_tail(tmp_path, monkeypatch, saved_location):
    store = RefreshStore(tmp_path)
    settings = _settings(
        document_kinds=["annual_report"],
        reading_level="summary",
        transcripts_enabled=False,
        backlog_enabled=False,
    )
    store.configure(settings, None)
    run = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    listing = [IDENTITY["entity_id"], IDENTITY["listing_id"]]
    saved_batch = {
        "request": {
            "schema_version": "cwp-incremental-read-request/1",
            "run_id": "sr-read-unadmitted-tail",
            "reading_level": "summary",
            "sources": [SOURCE],
            "limits": {"timeout_seconds": 420, "max_sources": 1},
        },
        "dispatch_admitted": False,
        "listing_scopes": [listing],
        "scope": work_scope(settings),
    }
    run.update(
        state="reading",
        members=[IDENTITY],
        reading_batch=saved_batch if saved_location == "active_on_run" else None,
        work={
            "doc-1": {
                "source_ref": SOURCE,
                "listing_scope": listing,
                "acquire_state": "ready",
                "reading_batch": saved_batch,
            },
        },
    )
    store.checkpoint(run)

    # Simulate entering run_stage with only 10s left out of 540s (< 15s fixed tail grace).
    clock = SimpleNamespace(now=0.0)
    calls = {"n": 0}

    def monotonic():
        calls["n"] += 1
        # First call sets deadline = 0.0 + 540.0; subsequent calls report 530.0s elapsed (10.0s left).
        return 0.0 if calls["n"] == 1 else 530.0

    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=monotonic))

    class SummaryOwners(Owners):
        def read(self, request, *, timeout):
            self.read_calls.append(request)
            return {
                "run_id": request["run_id"],
                "items": [{"source_ref": SOURCE, "state": "summarized", "result_ref": "sum-1"}],
                "usage": {"cost_state": "settled", "cost_usd": "0.01", "model_requests": 1},
                "reason_codes": [],
            }

    owners = SummaryOwners()
    options = Deployment(tick_seconds=540, reading={"timeout_seconds": 420, "max_sources": 2})
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "reading"
    assert owners.read_calls == [] and owners.status_calls == []
    assert mid["partial"] is False and mid["reason_codes"] == []
    assert mid["usage"]["owner_cost_unknown"] == 0
    assert mid["work"]["doc-1"]["reading_batch"]["dispatch_admitted"] is False
    assert "read_attempt" not in mid["work"]["doc-1"]
    if saved_location == "saved_on_work":
        assert mid["reading_batch"] is None
    else:
        assert mid["reading_batch"]["dispatch_admitted"] is False

    # Next tick starts fresh with full 540s -> executes the unadmitted batch and finishes.
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["summarized"] == 1
    assert len(owners.read_calls) == 1 and owners.read_calls[0]["run_id"] == "sr-read-unadmitted-tail"
    assert owners.status_calls == []


@pytest.mark.parametrize("case", ["dispatch_admitted", "prior_attempt", "saved_on_work_admitted", "status_only"])
def test_paid_recovery_and_status_only_still_run_below_reading_tail_threshold(tmp_path, monkeypatch, case):
    store = RefreshStore(tmp_path)
    settings = _settings(
        document_kinds=["annual_report"],
        reading_level="summary",
        transcripts_enabled=False,
        backlog_enabled=False,
    )
    store.configure(settings, None)
    run = store.begin(due_slot(settings["cadence"], TIME), store.load()["revision"], TIME)
    listing = [IDENTITY["entity_id"], IDENTITY["listing_id"]]
    fresh_ref = {**SOURCE, "document_id": "fresh-doc", "source_id": "fresh-src"}
    batch_scope = (
        work_scope(_settings(reading_level="summary", document_kinds=["quarterly_report"]))
        if case == "status_only"
        else work_scope(settings)
    )
    admitted_batch = {
        "request": {
            "schema_version": "cwp-incremental-read-request/1",
            "run_id": f"sr-read-recover-{case}",
            "reading_level": "summary",
            "sources": [SOURCE],
            "limits": {"timeout_seconds": 420, "max_sources": 1},
        },
        "dispatch_admitted": case in ("dispatch_admitted", "saved_on_work_admitted"),
        "listing_scopes": [listing],
        "scope": batch_scope,
    }
    admitted_work = {
        "source_ref": SOURCE,
        "listing_scope": listing,
        "acquire_state": "ready",
        "reading_batch": admitted_batch,
    }
    if case == "prior_attempt":
        admitted_work["read_attempt"] = "prior-slot-run"
        admitted_work["read_state"] = "deferred"
    run.update(
        state="reading",
        members=[IDENTITY],
        reading_batch=None if case == "saved_on_work_admitted" else admitted_batch,
        work={
            "admitted": admitted_work,
            "fresh": {
                "source_ref": fresh_ref,
                "listing_scope": listing,
                "acquire_state": "ready",
            },
        },
    )
    store.checkpoint(run)

    # Only 10s left out of 540s (< 15s fixed tail grace, > 0s).
    calls = {"n": 0}

    def monotonic():
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 530.0

    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=monotonic))
    observed_status: list[tuple[str, float]] = []

    class RecoveryOwners(Owners):
        def read_status(self, run_id, *, timeout):
            self.status_calls.append(run_id)
            observed_status.append((run_id, timeout))
            return {
                "run_id": run_id,
                "items": [{"source_ref": SOURCE, "state": "summarized", "result_ref": "recovered-sum"}],
                "usage": {"cost_state": "known", "cost_usd": "0.01", "model_requests": 1},
                "reason_codes": [],
            }

        def read(self, request, *, timeout):
            self.read_calls.append(request)
            raise AssertionError("new unadmitted batch must yield at 10s remaining")

    owners = RecoveryOwners()
    options = Deployment(tick_seconds=540, reading={"timeout_seconds": 420, "max_sources": 2})
    run_tick(store, owners, options, now=TIME)

    # Recovery ran despite remaining=10s < 15s, while the fresh work yielded cleanly.
    assert observed_status == [(f"sr-read-recover-{case}", 10.0)]
    assert owners.read_calls == []
    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "reading"
    assert mid["reading_batch"] is None
    assert mid["work"]["admitted"]["read_state"] == "summarized"
    assert mid["work"]["admitted"]["result_ref"] == "recovered-sum"
    assert mid["counts"]["summarized"] == 1
    assert mid["work"]["fresh"].get("reading_batch") is None
    assert "read_attempt" not in mid["work"]["fresh"]
    assert mid["usage"]["owner_cost_unknown"] == 0


def test_local_reading_yields_cleanly_at_tick_tail_then_finishes_next_tick(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report"],
            reading_level="local",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        "filing_fetch.usecases.refresh_progress.time",
        SimpleNamespace(monotonic=lambda: clock.now),
    )
    refs = [{**SOURCE, "document_id": f"loc-doc-{idx}", "source_id": f"loc-src-{idx}"} for idx in range(2)]
    observed: list[tuple[list[str], float]] = []

    class LocalOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": ref["document_id"],
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"], "source_ref": ref,
                    }
                    for ref in refs
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            self.read_calls.append(request)
            observed.append(([ref["document_id"] for ref in request["sources"]], timeout))
            if len(observed) == 1:
                # 530s elapsed out of 540s -> 10s left (< 15s fixed tail grace).
                clock.now += 530.0
            return {
                "run_id": request["run_id"],
                "items": [
                    {"source_ref": ref, "state": "read", "result_ref": f"loc-{ref['document_id']}"}
                    for ref in request["sources"]
                ],
                "reason_codes": [],
            }

    owners = LocalOwners()
    options = Deployment(
        tick_seconds=540,
        reading_documents=6,
        reading={"timeout_seconds": 420, "max_sources": 1},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "reading"
    assert mid["reading_batch"] is None
    assert mid["partial"] is False and mid["reason_codes"] == []
    assert observed == [(["loc-doc-0"], 420.0)]
    remaining_work = [w for w in mid["work"].values() if w.get("read_state") != "read"]
    assert len(remaining_work) == 1
    assert remaining_work[0].get("reading_batch") is None and "read_attempt" not in remaining_work[0]

    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"]["read"] == 2
    assert done["reason_codes"] == []
    assert observed == [(["loc-doc-0"], 420.0), (["loc-doc-1"], 420.0)]


@pytest.mark.parametrize(("level", "threshold", "expected_state"), [
    ("summary", 2.5, "summarized"),
    ("local", 2.5, "read"),
])
def test_reading_small_tick_runs_at_exact_threshold_and_yields_below(
    tmp_path, monkeypatch, level, threshold, expected_state,
):
    store = RefreshStore(tmp_path)
    store.configure(
        _settings(
            document_kinds=["annual_report"],
            reading_level=level,
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        "filing_fetch.usecases.refresh_progress.time",
        SimpleNamespace(monotonic=lambda: clock.now),
    )
    refs = [{**SOURCE, "document_id": f"small-{idx}", "source_id": f"small-src-{idx}"} for idx in (1, 2, 3)]
    observed: list[tuple[list[str], float]] = []

    class SmallTickReadOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": ref["document_id"],
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"], "source_ref": ref,
                    }
                    for ref in refs
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 40}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            self.read_calls.append(request)
            observed.append(([ref["document_id"] for ref in request["sources"]], timeout))
            if len(observed) == 1:
                # Remaining becomes exact threshold (3.5s for summary, 2.5s for local).
                clock.now += 10.0 - threshold
            elif len(observed) == 2:
                # Remaining drops 0.1s below threshold -> third source must yield.
                clock.now += 0.1
            return {
                "run_id": request["run_id"],
                "items": [
                    {"source_ref": ref, "state": expected_state, "result_ref": f"res-{ref['document_id']}"}
                    for ref in request["sources"]
                ],
                "usage": {"cost_state": "settled", "cost_usd": "0.01", "model_requests": int(level == "summary")},
                "reason_codes": [],
            }

    owners = SmallTickReadOwners()
    options = Deployment(
        tick_seconds=10,
        reading_documents=6,
        reading={"timeout_seconds": 120, "max_sources": 1},
    )
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "reading"
    assert mid["reading_batch"] is None
    assert mid["partial"] is False and mid["reason_codes"] == []
    assert mid["usage"]["owner_cost_unknown"] == 0
    assert [docs for docs, _ in observed] == [["small-1"], ["small-2"]]
    assert [timeout for _, timeout in observed] == pytest.approx([10.0, threshold])

    run_tick(store, owners, options, now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed" and done["counts"][expected_state] == 3
    assert done["reason_codes"] == []
    assert [docs for docs, _ in observed] == [["small-1"], ["small-2"], ["small-3"]]
    assert [timeout for _, timeout in observed] == pytest.approx([10.0, threshold, 10.0])


def test_load_deployment_accepts_summary_reading_limits_and_batches_two_sources(tmp_path):
    import json
    from filing_fetch.refresh.ff_refresh_deployment import load_deployment

    deployment_path = tmp_path / "scheduled_refresh.json"
    deployment_path.write_text(
        json.dumps({
            "schema_version": "ff-scheduled-refresh-deployment/1",
            "limits": {
                "tick_seconds": 540,
                "reading_documents": 6,
                "reading": {"timeout_seconds": 420, "max_sources": 2},
            },
        }),
        encoding="utf-8",
    )
    options = load_deployment(deployment_path)
    assert options.tick_seconds == 540
    assert options.reading_documents == 6
    assert options.reading == {"timeout_seconds": 420, "max_sources": 2}
    assert options.status_limits()["reading"] == {"timeout_seconds": 420, "max_sources": 2}

    store = RefreshStore(tmp_path / "jobs")
    store.configure(
        _settings(
            document_kinds=["annual_report"],
            reading_level="summary",
            transcripts_enabled=False,
            backlog_enabled=False,
        ),
        None,
    )
    refs = [{**SOURCE, "document_id": f"batch-doc-{idx}", "source_id": f"batch-src-{idx}"} for idx in range(5)]
    observed_timeouts: list[float] = []

    class FiveSourceSummaryOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": ref["document_id"],
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"], "source_ref": ref,
                    }
                    for ref in refs
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 50}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            self.read_calls.append(request)
            observed_timeouts.append(timeout)
            return {
                "run_id": request["run_id"],
                "items": [
                    {"source_ref": ref, "state": "summarized", "result_ref": f"sum-{ref['document_id']}"}
                    for ref in request["sources"]
                ],
                "usage": {"cost_state": "settled", "cost_usd": "0.02", "model_requests": 1},
                "reason_codes": [],
            }

    owners = FiveSourceSummaryOwners()
    run_tick(store, owners, options, now=TIME)

    done = store.load()["last_run"]
    assert done["state"] == "completed"
    assert done["counts"]["summarized"] == 5
    assert [len(req["sources"]) for req in owners.read_calls] == [2, 2, 1]
    assert [req["limits"] for req in owners.read_calls] == [
        {"timeout_seconds": 420, "max_sources": 2},
        {"timeout_seconds": 420, "max_sources": 2},
        {"timeout_seconds": 420, "max_sources": 1},
    ]
    assert observed_timeouts == pytest.approx([420.0, 420.0, 420.0])


def test_active_run_tracks_live_pending_and_advances_updated_at_during_acquiring(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="off", transcripts_enabled=False, backlog_enabled=False), None)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    admitted_snapshots: list[tuple[str, str, int]] = []

    class TimedAcquireOwners(Owners):
        def discover(self, request, *, timeout):
            clock.now += 15.0
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": f"live-doc-{idx}",
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"],
                    }
                    for idx in (1, 2, 3)
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 45}, "reason_codes": [],
            }

        def acquire(self, key, kind, request, *, timeout, run_id):
            current = store.load()["current"]
            admitted_snapshots.append((
                current["active_action"]["admitted_at"],
                current["updated_at"],
                current["counts"]["pending"],
            ))
            clock.now += 40.0
            return super().acquire(key, kind, request, timeout=timeout, run_id=run_id)

    owners = TimedAcquireOwners()
    options = Deployment(tick_seconds=540, acquisitions=1)
    run_tick(store, owners, options, now=TIME)

    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "acquiring"
    # Discovery took +15s; acquire 1 was admitted at +15s with 3 pending and saved at +55s with 2 pending.
    assert admitted_snapshots == [("2026-11-23T09:00:15Z", "2026-11-23T09:00:15Z", 3)]
    assert mid["counts"]["downloaded"] == 1
    assert mid["counts"]["pending"] == 2
    assert mid["started_at"] == "2026-11-23T09:00:00Z"
    assert mid["updated_at"] == "2026-11-23T09:00:55Z"

    # Tick 2 starts 30 minutes later and finishes the remaining 2 acquisitions.
    clock.now = 500.0
    run_tick(store, owners, Deployment(tick_seconds=540, acquisitions=5), now=TIME + timedelta(minutes=30))
    done = store.load()["last_run"]
    assert done["state"] == "completed"
    assert done["counts"]["downloaded"] == 3
    assert done["counts"]["pending"] == 0
    assert admitted_snapshots[1] == ("2026-11-23T09:30:00Z", "2026-11-23T09:30:00Z", 2)
    assert admitted_snapshots[2] == ("2026-11-23T09:30:40Z", "2026-11-23T09:30:40Z", 1)
    assert done["updated_at"] == "2026-11-23T09:31:20Z"


def test_active_run_live_pending_tracks_unfinished_reads_and_inherited_work(tmp_path, monkeypatch):
    store = RefreshStore(tmp_path)
    store.configure(_settings(reading_level="local", transcripts_enabled=False, backlog_enabled=False), None)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("filing_fetch.usecases.refresh_progress.time", SimpleNamespace(monotonic=lambda: clock.now))
    refs = [{**SOURCE, "document_id": f"read-doc-{idx}", "source_id": f"read-src-{idx}"} for idx in range(3)]

    class ThreeDocReadOwners(Owners):
        def discover(self, request, *, timeout):
            return {
                "candidates": [
                    {
                        "provider": "sec", "provider_document_id": ref["document_id"],
                        "source_market": "US", "document_kind": "annual_report",
                        "published_at": request["as_of_date"], "source_ref": ref,
                    }
                    for ref in refs
                ],
                "coverage": "complete", "next_cursor": None,
                "usage": {"http_requests": 1, "response_bytes": 30}, "reason_codes": [],
            }

        def read(self, request, *, timeout):
            clock.now += 25.0
            return super().read(request, timeout=timeout)

    owners = ThreeDocReadOwners()
    # Read 1 document per tick so 2 remain pending in active "reading" state.
    run_tick(store, owners, Deployment(reading_documents=1, reading={"timeout_seconds": 60, "max_sources": 1}), now=TIME)
    mid = store.load()["current"]
    assert mid is not None and mid["state"] == "reading"
    assert mid["counts"]["reused"] == 3
    assert mid["counts"]["read"] == 1
    assert mid["counts"]["pending"] == 2
    assert mid["updated_at"] == "2026-11-23T09:00:25Z"

    # Supersede mid-reading, then verify begin() of the next slot immediately populates inherited pending.
    store.configure(
        _settings(
            reading_level="local", transcripts_enabled=False, backlog_enabled=False,
            document_kinds=["annual_report", "quarterly_report"],
        ),
        None,
    )
    run_tick(store, owners, Deployment(reading_documents=1), now=TIME + timedelta(minutes=1))
    superseded = store.load()
    assert superseded["last_run"]["state"] == "superseded"
    assert superseded["last_run"]["counts"]["pending"] == 2
    assert len(superseded["pending"]) == 2

    next_slot = due_slot(superseded["settings"]["cadence"], TIME + timedelta(minutes=2))
    started = store.begin(next_slot, superseded["revision"], TIME + timedelta(minutes=2))
    assert started is not None and started["counts"]["pending"] == 2
