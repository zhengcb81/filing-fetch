"""The scheduled reading owner can recover a paid group without a coordinator or host."""

from datetime import datetime, timezone
from types import SimpleNamespace

from filing_fetch.refresh.ff_refresh_policy import default_settings, work_scope
from filing_fetch.usecases.refresh_progress import RefreshProgress
from filing_fetch.usecases.refresh_reading import ScheduledReading


def test_original_read_group_recovers_with_only_status_and_checkpoint_capabilities():
    active_source = {
        "schema_version": "2.0", "document_id": "seed-doc", "source_id": "seed-sha",
        "content_sha256": "1" * 64, "byte_size": 29, "mime_type": "text/plain",
    }
    member = {"entity_id": "seed-entity", "listing_id": "seed-listing"}
    settings = {**default_settings(), "reading_level": "summary"}
    request = {"run_id": "original-cwp-read", "reading_level": "summary", "sources": [active_source]}
    batch = {"request": request, "scope": work_scope(settings),
             "listing_scopes": [[member["entity_id"], member["listing_id"]]]}
    work = {"acquire_state": "ready", "source_ref": active_source, "reading_batch": batch,
            "read_state": "deferred", "read_attempt": "prior-slot"}
    run = {
        "run_id": "current-slot", "settings": settings, "members": [member],
        "usage": {}, "reading_batch": batch, "active_action": None,
        "reason_codes": [], "partial": False, "state": "reading",
        "work": {"ref": work}, "suspended": {}, "counts": {"summarized": 0},
    }
    observed = []
    reader_usage = {"cost_state": "known", "cost_usd": "0.01", "model_requests": 1}

    class StatusOnly:
        def read_status(self, run_id, *, timeout):
            assert run_id == request["run_id"] and timeout > 0
            observed.append(run_id)
            return {"items": [{"source_ref": active_source, "state": "summarized",
                               "result_ref": "existing-summary"}], "usage": reader_usage}

    def checkpoint(saved, *, watermarks):
        assert saved is run and watermarks is None
        assert saved["reading_batch"] is None
        observed.append(saved["run_id"])

    progress = RefreshProgress(
        SimpleNamespace(checkpoint=checkpoint), SimpleNamespace(), run,
        datetime(2026, 11, 30, tzinfo=timezone.utc), 10,
    )
    stage = ScheduledReading(progress, StatusOnly(), max_documents=1, limits={"timeout_seconds": 4}, tick_seconds=10)
    assert stage.run_stage()
    assert observed == [request["run_id"], run["run_id"]]
    assert work["result_ref"] == "existing-summary"
    assert run["usage"]["reading_runs"] == {request["run_id"]: reader_usage}
    assert run["counts"] == {"summarized": 1}


def test_unknown_marker_does_not_replace_previously_verified_original_usage():
    usage = {"cost_state": "known", "cost_usd": "0.01", "model_requests": 1}
    run = {"usage": {"reading_runs": {"known-origin": dict(usage)}, "owner_cost_unknown": 0}}
    progress = RefreshProgress(SimpleNamespace(), SimpleNamespace(), run,
                               datetime(2026, 11, 30, tzinfo=timezone.utc), 10)
    progress.mark_read_cost_unknown("known-origin")
    progress.mark_read_cost_unknown("unresolved-origin")
    assert run["usage"]["reading_runs"] == {
        "known-origin": usage,
        "unresolved-origin": {"cost_state": "unknown"},
    }
    assert run["usage"]["owner_cost_unknown"] == 1
