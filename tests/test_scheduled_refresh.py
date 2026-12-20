from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from filing_fetch.refresh.ff_refresh_policy import due_slot, validate_settings


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ff_scheduled_refresh.py"


def configure_body(**settings):
    return {
        "schema_version": "ff-scheduled-refresh-config/1",
        "settings": {
            "enabled": True,
            "cadence": {"frequency": "daily", "local_time": "07:30", "time_zone": "Europe/London"},
            "roster": {"mode": "universe", "universe_id": "test-universe"},
            "document_kinds": ["annual_report"],
            "transcripts_enabled": True,
            "reading_level": "local",
            "backlog_enabled": True,
            **settings,
        },
    }


def invoke(root, *args, body=None):
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--jobs-dir", str(root), *args],
        input=json.dumps(body) if body is not None else "",
        encoding="utf-8", errors="strict", capture_output=True, timeout=20,
    )
    return result.returncode, json.loads(result.stdout)


def test_control_plane_reads_do_not_create_a_store_or_start_work(tmp_path):
    jobs = tmp_path / "ff-jobs"
    code, status = invoke(jobs, "status")
    assert code == 0
    assert status["schema_version"] == "ff-scheduled-refresh-status/1"
    assert not status["settings"]["enabled"] and status["scheduler"]["state"] == "disabled"
    assert status["revision"] == 0 and status["current_run"] is None and status["last_run"] is None
    assert invoke(jobs, "runs") == (
        0, {"schema_version": "ff-scheduled-refresh-runs/1", "items": [], "next_cursor": None},
    )
    assert not jobs.exists()


def test_config_and_off_tick_are_persistent_no_dispatch_operations(tmp_path):
    jobs = tmp_path / "ff-jobs"
    body = configure_body()
    code, first = invoke(jobs, "configure", "--request-stdin", body=body)
    assert code == 0 and first["settings"]["enabled"] and first["revision"] == 1
    assert first["scheduler"]["state"] == "not_configured"
    assert invoke(jobs, "configure", "--request-stdin", body=body)[1]["revision"] == 1
    # An old revision must not erase a newer configuration edited elsewhere.
    stopped = configure_body(enabled=False)
    assert invoke(jobs, "configure", "--request-stdin", body=stopped)[1]["revision"] == 2
    stale = {**body, "expected_revision": 1}
    code, rejected = invoke(jobs, "configure", "--request-stdin", body=stale)
    assert code == 2 and rejected["error"]["code"] == "config_conflict"
    code, off = invoke(jobs, "tick")
    assert code == 0 and not off["settings"]["enabled"]
    assert off["current_run"] is None and off["last_run"] is None
    assert not (jobs / "jobs").exists()


def test_due_uses_weekday_in_selected_time_zone_and_collapses_missed_weeks():
    cadence = validate_settings(configure_body(cadence={
        "frequency": "weekly", "weekday": 1, "local_time": "07:30", "time_zone": "Europe/London",
    })["settings"])["cadence"]
    before = due_slot(cadence, datetime(2026, 11, 23, 7, 29, tzinfo=timezone.utc))
    after = due_slot(cadence, datetime(2026, 11, 26, 19, 5, tzinfo=timezone.utc))
    assert before.slot_id == "weekly:2026-11-16"
    assert after.slot_id == "weekly:2026-11-23"
    assert after.due_at.isoformat() == "2026-11-23T07:30:00+00:00"
    assert after.next_at.isoformat() == "2026-11-30T07:30:00+00:00"


def test_dst_repeat_keeps_one_slot_and_nonexistent_time_waits_for_real_time():
    cadence = validate_settings(configure_body(cadence={
        "frequency": "daily", "local_time": "01:30", "time_zone": "Europe/London",
    })["settings"])["cadence"]
    first = due_slot(cadence, datetime(2026, 10, 25, 0, 40, tzinfo=timezone.utc))
    second = due_slot(cadence, datetime(2026, 10, 25, 1, 40, tzinfo=timezone.utc))
    assert first == second and first.slot_id == "daily:2026-10-25"
    spring_before = due_slot(cadence, datetime(2026, 3, 29, 1, 29, tzinfo=timezone.utc))
    spring_after = due_slot(cadence, datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc))
    assert spring_before.slot_id == "daily:2026-03-28"
    assert spring_after.slot_id == "daily:2026-03-29"


@pytest.mark.parametrize("roster", [None, {"mode": "universe", "universe_id": ""}])
def test_enabled_schedule_needs_explicit_company_scope(roster):
    with pytest.raises(ValueError, match="roster"):
        validate_settings(configure_body(roster=roster)["settings"])


def test_status_projects_live_pending_from_legacy_in_progress_state_without_mutating_disk(tmp_path):
    from filing_fetch.transport.ff_persistence import atomic_write_json
    from filing_fetch.refresh.ff_refresh_store import RefreshStore, summarize_run

    jobs = tmp_path / "ff-jobs"
    store = RefreshStore(jobs)
    settings = validate_settings(configure_body(reading_level="local")["settings"])
    store.configure(settings, None)
    slot = due_slot(settings["cadence"], datetime(2026, 12, 16, 19, 15, tzinfo=timezone.utc))
    run = store.begin(slot, store.load()["revision"], datetime(2026, 12, 16, 19, 15, tzinfo=timezone.utc))
    assert run is not None
    # Simulate a legacy in-progress state.json saved before live pending tracking (counts.pending = 0).
    run["state"] = "acquiring"
    run["work"] = {
        "a": {"acquire_state": "pending", "kind": "filing.acquire"},
        "b": {"acquire_state": "ready", "kind": "filing.acquire"},
        "c": {"acquire_state": "ready", "read_state": "read", "kind": "filing.acquire"},
        "d": {"acquire_state": "failed", "kind": "filing.acquire"},
        "e": {"acquire_state": "ready", "read_state": "deferred", "kind": "filing.acquire"},
    }
    run["counts"]["pending"] = 0
    state = store.load()
    state["current"] = run
    atomic_write_json(store._state_file, state)
    before_bytes = store._state_file.read_bytes()

    code, status = invoke(jobs, "status")
    assert code == 0
    # Active local run has 3 unfinished items: a (acquire pending), b (ready unread), e (read deferred).
    assert status["current_run"]["counts"]["pending"] == 3
    assert status["scheduler"]["next_check_at"] is None
    # Read-only status must not mutate persisted state.json on disk.
    assert store._state_file.read_bytes() == before_bytes

    # Terminal runs preserve their recorded counts.pending unchanged.
    terminal = {**run, "state": "superseded", "counts": {**run["counts"], "pending": 99}}
    assert summarize_run(terminal)["counts"]["pending"] == 99


def test_status_populates_next_check_at_only_when_windows_task_is_registered(tmp_path, monkeypatch):
    import filing_fetch.refresh.ff_scheduled_refresh as control
    import filing_fetch.refresh.ff_scheduled_windows as win_sched
    from filing_fetch.refresh.ff_refresh_store import RefreshStore

    jobs = tmp_path / "ff-jobs"
    store = RefreshStore(jobs)
    store.configure(validate_settings(configure_body()["settings"]), None)

    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(
            args, 0,
            stdout=(
                b'"\\FilingFetch-TestTask","2026/12/19 17:44:54","Ready"\r\n'
                b'"\\FilingFetch-TestTask","2026/12/19 17:14:54","Ready"\r\n'
            ),
        )

    monkeypatch.setattr(win_sched.subprocess, "run", fake_run)
    monkeypatch.setattr(win_sched.os, "name", "nt")
    monkeypatch.setattr(control.os, "name", "nt")

    # Without windows-task.json (registered=False), schtasks is never called and next_check_at stays None.
    unregistered = control._status(store, None, datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc))
    assert unregistered["scheduler"]["registered"] is False
    assert unregistered["scheduler"]["next_check_at"] is None
    assert calls == []

    # When registered=True, query_next_check_at parses the earliest local Next Run Time as UTC ISO-8601.
    store.record_host({"registered": True, "task_name": "FilingFetch-TestTask", "observed_at": "2026-12-19T16:00:00Z"})
    registered = control._status(store, None, datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc))
    expected_utc = (
        datetime(2026, 12, 19, 17, 14, 54).astimezone().astimezone(timezone.utc)
        .isoformat(timespec="seconds").replace("+00:00", "Z")
    )
    assert registered["scheduler"]["registered"] is True
    assert registered["scheduler"]["next_check_at"] == expected_utc
    assert calls == [["schtasks.exe", "/Query", "/TN", "FilingFetch-TestTask", "/FO", "CSV", "/NH"]]

    # N/A or command failures safely return None.
    monkeypatch.setattr(
        win_sched.subprocess, "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=b'"\\FilingFetch-TestTask","N/A","Disabled"\r\n'),
    )
    assert win_sched.query_next_check_at("FilingFetch-TestTask") is None

    monkeypatch.setattr(
        win_sched.subprocess, "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"not found"),
    )
    assert win_sched.query_next_check_at("FilingFetch-TestTask") is None
    assert win_sched.query_next_check_at("bad\\name") is None
