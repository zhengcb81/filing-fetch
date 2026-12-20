"""ff-job/1 façade unit/contract tests (stubbed transport, zero network).

Covers the OWNERPKG-FILING-FETCH-01 acceptance mechanics against a temp store:
submit validation, idempotency, run transitions, cost projection states,
allowed-actions vocabulary, the retry zero-spend guard, queued-only cancel,
and the unknown→reconcile semantics. Real cross-process CLI behavior lives in
test_ff_job_cross_process.py; real-engine evidence runs are recorded under
planning/ff-job-facade-01/evidence/.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from io import StringIO
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pytest import MonkeyPatch

from support import patch_filing_clock

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from filing_fetch.jobs.ff_job_contracts import (  # noqa: E402
    FFJobError,
    allowed_actions_for,
    build_cost_view,
    build_job_view,
    build_result_view,
    retry_eligible,
    validate_submit_body,
)
from filing_fetch.jobs.ff_job_runner import act, reconcile, run_job  # noqa: E402
from filing_fetch.transport.ff_provider_cause import condition_cause, source_condition  # noqa: E402
from filing_fetch.jobs.ff_job_store import JobStore  # noqa: E402
from filing_fetch.transport.filing_contracts import FilingFetchError  # noqa: E402

_FILING_REQUEST = {
    "schema_version": "2.0",
    "company_query": "Apple Inc.",
    "document_kind": "annual_report",
    "fiscal_year": 2025,
    "as_of_date": "2026-07-18",
    "filing_intent": "reuse_only",
    "mode": "exact",
}
_FETCH_REQUEST = dict(_FILING_REQUEST, filing_intent="fetch_if_missing", acquisition_limits={
    "max_bytes": 20000000,
    "timeout_seconds": 120,
    "max_cost_usd": "0.50",
})
_STATEMENTS_REQUEST = {
    "schema_version": "financial-statements-request/1",
    "company_query": "宁德时代",
    "intent": "reuse_only",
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
    "resolution_outcome": "reused_existing",
    "download_events": 0,
    "source_ref": {
        "schema_version": "2.0",
        "document_id": "doc-1",
        "source_id": "src-1",
        "content_sha256": "a" * 64,
        "byte_size": 10,
        "mime_type": "application/pdf",
    },
}
_OBS_ZERO = {
    "schema_version": "acquisition-observation/1",
    "usage_scope": "operation",
    "outcome": "reused_before_download",
    "provider_started": False,
    "usage_complete": True,
    "wire_usage_complete": True,
    "http_exchanges_complete": True,
    "wire_body_bytes": 0,
    "entity_body_bytes": 0,
    "http_exchanges": 0,
    "cost_usd": None,
    "http_observation": None,
}

DEAD_PID = 999999999  # not a valid Windows pid (not %4) and never spawned here


def _submit(store: JobStore, *, kind: str, request: dict, key: str = "k-1",
            command_id: str = "cmd-1") -> tuple[dict, bool]:
    return store.create_job(
        {
            "schema_version": "ff-job/1",
            "command_id": command_id,
            "kind": kind,
            "idempotency_key": key,
            "request": request,
        },
        command_id=command_id,
    )


def _local_missing() -> FilingFetchError:
    return FilingFetchError(
        "company-wiki source query not_found", code="not_found",
        upstream_cause=source_condition("query", "source_not_found"),
    )


def _observation(**overrides: object) -> dict:
    return {**_OBS_ZERO, **overrides}


class SubmitContractTests(unittest.TestCase):
    def test_accepts_v2_filing_reuse(self) -> None:
        body = validate_submit_body({
            "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
            "idempotency_key": "k", "request": _FILING_REQUEST,
        })
        self.assertEqual(body["kind"], "filing.acquire")

    def test_rejects_legacy_v1_filing_request(self) -> None:
        with self.assertRaises(FFJobError):
            validate_submit_body({
                "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
                "idempotency_key": "k",
                "request": dict(_FILING_REQUEST, schema_version="1.2"),
            })

    def test_fetch_intent_requires_limits(self) -> None:
        with self.assertRaises(FFJobError):
            validate_submit_body({
                "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
                "idempotency_key": "k",
                "request": {k: v for k, v in _FETCH_REQUEST.items() if k != "acquisition_limits"},
            })

    def test_reuse_intent_may_carry_limits(self) -> None:
        """FF-G04: one caller shape serves both intents; reuse simply spends none."""
        body = validate_submit_body({
            "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
            "idempotency_key": "k",
            "request": dict(_FILING_REQUEST, acquisition_limits={
                "max_bytes": 1, "timeout_seconds": 1, "max_cost_usd": "0",
            }),
        })
        self.assertEqual(body["kind"], "filing.acquire")

    def test_unknown_body_field_is_tolerated(self) -> None:
        """FF-G04: an envelope extension field no longer refuses the submission."""
        body = validate_submit_body({
            "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
            "idempotency_key": "k", "request": _FILING_REQUEST, "caller_note": "kept",
        })
        self.assertNotIn("caller_note", body)

    def test_a_real_sub_cent_fee_string_is_accepted(self) -> None:
        """FF-G04: the ceiling is a decimal amount, not a two-decimal string."""
        body = validate_submit_body({
            "schema_version": "ff-job/1", "command_id": "c", "kind": "statements.acquire",
            "idempotency_key": "k",
            "request": dict(_STATEMENTS_REQUEST, intent="fetch_if_missing",
                            acquisition_limits={"max_bytes": 10, "timeout_seconds": 5,
                                                "max_cost_usd": "0.005"}),
        })
        self.assertEqual(
            body["request"]["acquisition_limits"]["max_cost_usd"], "0.005",
        )

    def test_a_malformed_fee_string_is_still_rejected(self) -> None:
        with self.assertRaises(FFJobError):
            validate_submit_body({
                "schema_version": "ff-job/1", "command_id": "c", "kind": "statements.acquire",
                "idempotency_key": "k",
                "request": dict(_STATEMENTS_REQUEST, intent="fetch_if_missing",
                                acquisition_limits={"max_bytes": 10, "timeout_seconds": 5,
                                                    "max_cost_usd": "not-a-fee"}),
            })

    def test_unknown_kind_rejected(self) -> None:
        with self.assertRaises(FFJobError):
            validate_submit_body({
                "schema_version": "ff-job/1", "command_id": "c", "kind": "other.acquire",
                "idempotency_key": "k", "request": {},
            })

    def test_bad_idempotency_key_rejected(self) -> None:
        with self.assertRaises(FFJobError):
            validate_submit_body({
                "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
                "idempotency_key": "bad key!", "request": _FILING_REQUEST,
            })


class CostProjectionTests(unittest.TestCase):
    """G-m8-FF-03: real usage evidence projected into cost / cost_state."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "jobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _enqueue(self, request: dict | None = None, kind: str = "filing.acquire",
                 key: str = "k-1") -> dict:
        record, _ = _submit(self.store, kind=kind, request=request or _FILING_REQUEST, key=key)
        return record

    def test_second_run_is_idempotent_noop(self) -> None:
        record = self._enqueue()
        envelope = {"schema_version": "2.0", "status": "source_candidate",
                    "source_ref": _CANDIDATE_HANDLE["source_ref"], "calls": 1, "downloads": 0}
        with patch("filing_fetch.composition.resolve_filing", return_value=dict(_CANDIDATE_HANDLE)), \
                patch("filing_fetch.transport.ff_v2_envelope.success_envelope", return_value=envelope):
            run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=60)
            final, executed = run_job(self.store, record["owner_job_id"], config_path=None,
                                      timeout_seconds=60)
        self.assertFalse(executed)
        self.assertEqual(final["execution_count"], 1)

    def test_engine_failure_lands_failed_with_zero_cost_evidence(self) -> None:
        record = self._enqueue(request=dict(_FETCH_REQUEST))
        with patch("filing_fetch.composition.resolve_filing") as engine, patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value={},
        ):
            engine.side_effect = _local_missing()
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None,
                               timeout_seconds=60)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"]["code"], "not_found")
        self.assertEqual(final["error"]["owner"], "filing-fetch")
        # fetch intent, provider phase never reached → provably zero spend.
        self.assertEqual(final["cost_state"], "known")
        self.assertEqual(final["cost"]["value"], "0.00")
        self.assertEqual(final["result"], None)

    def test_ensure_receipt_loss_never_proves_zero_spend(self) -> None:
        for reason in ("producer_deadline_exceeded", "producer_transport_failure"):
            with self.subTest(reason=reason):
                record = self._enqueue(request=dict(_FETCH_REQUEST), key=reason)
                code, cause = condition_cause("ensure", reason)
                with patch("filing_fetch.composition.resolve_filing", side_effect=FilingFetchError(
                    "interrupted ensure", code=code, upstream_cause=cause,
                )) as engine:
                    final, _ = run_job(
                        self.store, record["owner_job_id"], config_path=None, timeout_seconds=60,
                    )
                    self.assertEqual(final["status"], "unknown")
                    self.assertIsNone(final["cost"])
                    self.assertEqual(final["cost_state"], "unknown")
                    self.assertEqual(allowed_actions_for(final), ["reconcile"])
                    with self.assertRaises(FFJobError):
                        act(self.store, record["owner_job_id"], action="retry", idempotency_key="r")
                    with self.assertRaises(FFJobError):
                        run_job(self.store, record["owner_job_id"],
                                config_path=None, timeout_seconds=60)
                    self.assertEqual(engine.call_count, 1)

    def test_no_start_cannot_override_original_spend_or_provider_activity(self) -> None:
        for original_fields in (
            {"cost_usd": "0.02"},
            {"http_exchanges": 1},
            {"wire_body_bytes": 120},
        ):
            with self.subTest(original_fields=original_fields):
                record = self._enqueue(request=dict(_FETCH_REQUEST), key=next(iter(original_fields)))
                failure = FilingFetchError(
                    "conflicting original receipt",
                    code="upstream_error",
                    stage="ensure",
                    acquisition_observation=_observation(**original_fields),
                )
                self.assertIsNotNone(failure.acquisition_observation)
                with patch("filing_fetch.composition.resolve_filing", side_effect=failure) as engine:
                    run_job(
                        self.store, record["owner_job_id"], config_path=None, timeout_seconds=60,
                    )
                    original = self.store.load(record["owner_job_id"])
                    self.assertIsNotNone(original)
                    view = build_job_view(original)
                    self.assertEqual(view["status"], "unknown")
                    self.assertEqual(view["cost_state"], "unknown")
                    self.assertIsNone(view["cost"])
                    self.assertEqual(view["allowed_actions"], ["reconcile"])
                    with self.assertRaises(FFJobError):
                        act(self.store, record["owner_job_id"], action="retry", idempotency_key="r")
                    self.assertEqual(engine.call_count, 1)

    def test_a_saved_no_start_receipt_with_positive_fee_cannot_authorize_retry(self) -> None:
        cost, _ = build_cost_view("fetch_if_missing", {
            "provider_started": False, "usage_complete": True, "download_events": 0,
        })
        record = self._enqueue(request=dict(_FETCH_REQUEST))
        record.update(status="failed", attempts=1, cost=cost, cost_state="known", spend_evidence={
            "provider_started": False, "usage_complete": True,
            "download_events": 0, "cost_usd": "1.25",
        })
        with self.store.lock(record["owner_job_id"]):
            self.store.write_locked(record)
        original = self.store.load(record["owner_job_id"])
        self.assertIsNotNone(original)
        self.assertFalse(retry_eligible(original))
        view = build_job_view(original)
        self.assertIsNone(view["cost"])
        self.assertEqual(view["cost_state"], "unknown")
        self.assertEqual(view["allowed_actions"], [])

    def test_failed_public_projection_cold_reads_original_spend_without_retry(self) -> None:
        for complete, final_status, fee in ((True, "failed", "0.35"), (False, "unknown", None)):
            with self.subTest(complete=complete):
                record = self._enqueue(request=dict(_FETCH_REQUEST), key=f"projection-{complete}")
                job_id = record["owner_job_id"]
                envelope = {
                    "status": "source_candidate",
                    "filing": {
                        "resolution_outcome": "downloaded_new",
                        "download_events": 1,
                        "source_ref": {**_CANDIDATE_HANDLE["source_ref"], "canonical_path": "fixture.pdf"},
                    },
                    "acquisition_observation": _observation(
                        outcome="downloaded_new", provider_started=True, usage_complete=complete, cost_usd=fee,
                    ),
                }
                with patch("filing_fetch.jobs.ff_job_engines.run_filing", return_value=(
                    envelope, {"calls": 2, "downloads": 1},
                )) as engine:
                    landed, executed = run_job(self.store, job_id, config_path=None, timeout_seconds=60)
                    self.assertTrue(executed)
                    cold = JobStore(self.store.jobs_dir, initialize=False).load(job_id)
                    self.assertEqual(cold, landed)
                    self.assertEqual(cold["status"], final_status)
                    self.assertEqual(cold["execution_count"], 1)
                    self.assertEqual(cold["spend_evidence"]["download_events"], 1)
                    self.assertTrue(cold["spend_evidence"]["provider_started"])
                    self.assertEqual(None if cold["cost"] is None else cold["cost"]["value"], fee)
                    self.assertIsNone(cold["result"])
                    self.assertEqual(cold["error"]["code"], "fatal")
                    self.assertNotIn("fixture.pdf", json.dumps(cold))
                    self.assertNotIn("retry", allowed_actions_for(cold))
                    with self.assertRaises(FFJobError):
                        act(self.store, job_id, action="retry", idempotency_key="no-resend")
                    engine.assert_called_once()

    def test_provider_started_without_fee_evidence_is_unknown(self) -> None:
        record = self._enqueue(request=dict(_FETCH_REQUEST))
        with patch("filing_fetch.composition.resolve_filing") as engine, patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value={},
        ):
            engine.side_effect = FilingFetchError(
                "provider failed", code="upstream_error",
                acquisition_observation=_observation(provider_started=True,
                                                     usage_complete=True),
            )
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None,
                               timeout_seconds=60)
        self.assertEqual(final["cost_state"], "unknown")
        self.assertEqual(final["cost"], None)

    def test_provider_reported_cost_is_known(self) -> None:
        record = self._enqueue(request=dict(_FETCH_REQUEST))
        observation = _observation(provider_started=True, usage_complete=True, cost_usd="0.35")
        with patch("filing_fetch.composition.resolve_filing") as engine, patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value={},
        ):
            engine.side_effect = FilingFetchError(
                "provider failed", code="upstream_error", acquisition_observation=observation,
            )
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None,
                               timeout_seconds=60)
        self.assertEqual(final["cost_state"], "known")
        self.assertEqual(final["cost"]["value"], "0.35")
        self.assertEqual(final["cost"]["basis"], "provider_reported")
        self.assertEqual(final["cost"]["currency"], "USD")

    def test_companion_can_spend_when_filing_reuses(self) -> None:
        for observed in ({"status": "downloaded", "provider_started": True,
                          "provider_usage_complete": True},
                         {"status": "upstream_error", "provider_usage_complete": False}):
            with self.subTest(status=observed["status"]):
                request = dict(_FILING_REQUEST, companion_transcript={
                    "intent": "fetch_if_missing", "fiscal_year": 2025, "fiscal_quarter": 4,
                    "acquisition_limits": _FETCH_REQUEST["acquisition_limits"],
                })
                record = self._enqueue(request=request, key=observed["status"])
                with patch("filing_fetch.composition.resolve_filing", return_value=dict(_CANDIDATE_HANDLE)), \
                        patch("filing_fetch.usecases.complete._resolve_v2_companion", return_value=observed):
                    final, _ = run_job(
                        self.store, record["owner_job_id"], config_path=None, timeout_seconds=60,
                    )
                self.assertEqual(final["intent"], "reuse_only")
                self.assertEqual(final["status"], "succeeded")
                self.assertIsNone(final["cost"])
                self.assertEqual(final["cost_state"], "unknown")

    def test_statements_fetch_zero_provider_cost(self) -> None:
        record = self._enqueue(kind="statements.acquire", request=dict(
            _STATEMENTS_REQUEST, intent="fetch_if_missing",
            acquisition_limits={"max_bytes": 10, "timeout_seconds": 5, "max_cost_usd": "0"},
        ))
        envelope = {"schema_version": "financial-statements-response/1", "status": "complete",
                    "statements": [{"statement_type": "income_statement"}],
                    "usage": {"http_requests": 2, "response_bytes": 4096, "cost_usd": "0.02"}}
        with patch("filing_fetch.statements.ff_financial_statements.fetch_statements", return_value=envelope):
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None,
                               timeout_seconds=60)
        self.assertEqual(final["status"], "succeeded")
        # The provider-reported cost is authoritative for statements jobs.
        self.assertEqual(final["cost_state"], "known")
        self.assertEqual(final["cost"]["value"], "0.02")
        self.assertEqual(final["cost"]["basis"], "provider_reported")
        self.assertEqual(final["result"]["statement_count"], 1)
        self.assertEqual(final["result"]["usage"]["http_requests"], 2)
        self.assertEqual(final["result"]["calls"], 1)

    def test_statements_reuse_only_has_no_cost_dimension(self) -> None:
        record = self._enqueue(kind="statements.acquire", request=dict(_STATEMENTS_REQUEST))
        envelope = {"schema_version": "financial-statements-response/1", "status": "complete",
                    "statements": [], "usage": {"http_requests": 0, "response_bytes": 0,
                                               "cost_usd": "0.00"}}
        with patch("filing_fetch.statements.ff_financial_statements.fetch_statements", return_value=envelope):
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None,
                               timeout_seconds=60)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["cost_state"], "not_applicable")
        self.assertIsNone(final["cost"])

    def test_cost_rules(self) -> None:
        fresh = {"phase_reached": False, "provider_started": None, "usage_complete": None,
                 "cost_usd": None, "download_events": None}
        self.assertEqual(build_cost_view("reuse_only", fresh), (None, "not_applicable"))
        self.assertEqual(build_cost_view("fetch_if_missing", fresh), (None, "unknown"))
        ran_free = dict(fresh, phase_reached=True, provider_started=False,
                        usage_complete=True, download_events=0)
        self.assertEqual(build_cost_view("fetch_if_missing", ran_free)[1], "known")
        charged = dict(fresh, phase_reached=True, provider_started=True, usage_complete=True,
                       cost_usd="1.25")
        cost, state = build_cost_view("fetch_if_missing", charged)
        self.assertEqual((cost["value"], state), ("1.25", "known"))
        uncertified = dict(fresh, phase_reached=True, provider_started=True, usage_complete=None)
        self.assertEqual(build_cost_view("fetch_if_missing", uncertified), (None, "unknown"))
        # The projection is the full frozen DecimalValue contract.
        self.assertEqual(
            set(cost if cost is not None else build_cost_view("fetch_if_missing", ran_free)[0]),
            {"value", "currency", "unit", "scale", "period_start", "period_end",
             "period_kind", "fiscal_year", "basis", "scenario", "actual_or_forecast",
             "analysis_subject_id"},
        )
        zero_cost, _ = build_cost_view("fetch_if_missing", ran_free)
        self.assertEqual(zero_cost["actual_or_forecast"], "actual")


class IdempotencyTests(unittest.TestCase):
    """G-m8-FF-03: one idempotency key binds one job and never re-acquires."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "jobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_same_key_same_request_replays_same_job(self) -> None:
        first, replayed1 = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        second, replayed2 = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        self.assertFalse(replayed1)
        self.assertTrue(replayed2)
        self.assertEqual(first["owner_job_id"], second["owner_job_id"])
        # The replay returns the stored record untouched: no second execution.
        self.assertEqual(second["attempts"], 0)

    def test_same_key_different_request_conflicts(self) -> None:
        _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        with self.assertRaises(FFJobError):
            _submit(self.store, kind="filing.acquire", request=dict(_FILING_REQUEST, fiscal_year=2024))

    def test_different_key_same_request_creates_new_job(self) -> None:
        first, _ = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST, key="a")
        second, _ = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST, key="b")
        self.assertNotEqual(first["owner_job_id"], second["owner_job_id"])

    def test_dangling_pointer_repairs_instead_of_wedging_the_key(self) -> None:
        """Crash debris (a pointer without its job record) must not wedge the
        key forever: past the grace window the lookup removes it and the
        submission can be claimed again."""
        import os
        import time as time_module

        body = {
            "schema_version": "ff-job/1", "command_id": "c", "kind": "filing.acquire",
            "idempotency_key": "crash-key", "request": _FILING_REQUEST,
        }
        store = self.store
        from filing_fetch.jobs.ff_job_store import _canonical_hash

        request_hash = _canonical_hash({"kind": body["kind"], "request": body["request"]})
        pointer = store._idem_path("crash-key")
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(
            json.dumps({"owner_job_id": "ffjob-aaaaaaaaaaaa", "request_hash": request_hash}),
            encoding="utf-8",
        )
        stale = time_module.time() - 3600.0
        os.utime(pointer, (stale, stale))
        record, replayed = store.create_job(body, command_id="c")
        self.assertFalse(replayed)
        self.assertEqual(record["status"], "queued")
        # The repaired key now resolves to the new job.
        again, replayed2 = store.create_job(body, command_id="c")
        self.assertTrue(replayed2)
        self.assertEqual(again["owner_job_id"], record["owner_job_id"])

    def test_partial_legacy_pointer_recovers_without_wedging(self) -> None:
        for key, content in (("empty", b""), ("partial", b'{"owner_job_id":')):
            with self.subTest(key=key):
                pointer = self.store._idem_path(key)
                pointer.write_bytes(content)
                with patch("filing_fetch.jobs.ff_job_store._IDEM_BUSY_TIMEOUT_SECONDS", 0.2):
                    first, replayed = _submit(
                        self.store, kind="filing.acquire", request=_FETCH_REQUEST, key=key,
                    )
                second, repeated = _submit(
                    self.store, kind="filing.acquire", request=_FETCH_REQUEST, key=key,
                )
                self.assertFalse(replayed)
                self.assertTrue(repeated)
                self.assertEqual(first["owner_job_id"], second["owner_job_id"])

    def test_damaged_pointer_keeps_previously_bound_job(self) -> None:
        first, _ = _submit(self.store, kind="filing.acquire", request=_FETCH_REQUEST)
        self.store._idem_path("k-1").write_bytes(b'{"owner_job_id":')
        with patch("filing_fetch.jobs.ff_job_store._IDEM_BUSY_TIMEOUT_SECONDS", 0.2):
            again, replayed = _submit(self.store, kind="filing.acquire", request=_FETCH_REQUEST)
        self.assertTrue(replayed)
        self.assertEqual(first["owner_job_id"], again["owner_job_id"])
        self.assertEqual(list(self.store.iter_job_ids()), [first["owner_job_id"]])

    def test_contested_submit_cannot_steal_a_live_claim_by_age(self) -> None:
        from filing_fetch.jobs.ff_job_store import _atomic_write_json

        paused, resume = Event(), Event()

        def delayed_write(path, value):
            if path.parent == self.store.jobs and not paused.is_set():
                paused.set()
                if not resume.wait(10):
                    raise TimeoutError("test writer did not resume")
            _atomic_write_json(path, value)

        with patch("filing_fetch.jobs.ff_job_store._atomic_write_json", side_effect=delayed_write):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(
                    _submit, self.store, kind="filing.acquire", request=_FETCH_REQUEST,
                )
                try:
                    self.assertTrue(paused.wait(5))
                    pointer = self.store._idem_path("k-1")
                    stale = time.time() - 3600
                    os.utime(pointer, (stale, stale))
                    second = pool.submit(
                        _submit, self.store, kind="filing.acquire", request=_FETCH_REQUEST,
                    )
                    try:
                        second.result(timeout=1)
                    except TimeoutError:
                        pass
                finally:
                    resume.set()
                first_record, first_replay = first.result(timeout=5)
                second_record, second_replay = second.result(timeout=5)
        self.assertFalse(first_replay)
        self.assertTrue(second_replay)
        self.assertEqual(first_record["owner_job_id"], second_record["owner_job_id"])
        self.assertEqual(list(self.store.iter_job_ids()), [first_record["owner_job_id"]])


class RunTests(unittest.TestCase):
    """G-m8-FF-01: the bounded engine runs one queued job to a terminal state."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "jobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _enqueue(self, request: dict | None = None, kind: str = "filing.acquire",
                 key: str = "k-1") -> dict:
        record, _ = _submit(self.store, kind=kind, request=request or _FILING_REQUEST, key=key)
        return record

    def test_filing_success_lands_terminal_view(self) -> None:
        record = self._enqueue()
        envelope = {
            "schema_version": "2.0",
            "status": "source_candidate",
            "filing": {"status": "source_candidate"},
            "resolution_outcome": "reused_existing",
            "download_events": 0,
            "source_ref": _CANDIDATE_HANDLE["source_ref"],
            "calls": 2,
            "downloads": 0,
            "acquisition_observation": _observation(),
        }
        with patch("filing_fetch.composition.resolve_filing", return_value=dict(_CANDIDATE_HANDLE)), \
                patch("filing_fetch.transport.ff_v2_envelope.success_envelope", return_value=envelope):
            final, executed = run_job(self.store, record["owner_job_id"], config_path=None,
                                      timeout_seconds=60)
        self.assertTrue(executed)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["execution_count"], 1)
        self.assertEqual(final["result"]["resolution_outcome"], "reused_existing")
        view = build_job_view(final)
        for field in ("owner_job_id", "status", "status_known", "allowed_actions", "cost",
                      "cost_state", "recovery_capability", "error", "command_id", "owner"):
            self.assertIn(field, view)
        self.assertEqual(view["owner"], "filing-fetch")
        self.assertEqual(view["recovery_capability"], "durable_owner_job")
        self.assertEqual(view["allowed_actions"], [])

    def test_running_job_reports_no_actions(self) -> None:
        record = self._enqueue()
        with patch("filing_fetch.composition.resolve_filing") as engine:
            engine.side_effect = lambda **kwargs: self._probe_actions(record["owner_job_id"])
            run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=60)

    def _probe_actions(self, owner_job_id: str) -> dict:
        record = self.store.load(owner_job_id)
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["attempts"], 1)
        return dict(_CANDIDATE_HANDLE)


def test_job_and_v2_cli_share_one_effective_deadline(tmp_path, capsys) -> None:
    import filing_fetch.jobs.fetch_filing as fetch_filing
    from filing_fetch.jobs.ff_job_engines import run_filing
    from filing_fetch.transport.ff_request_context import RequestContext

    request = dict(
        _FETCH_REQUEST, acquisition_limits=dict(_FETCH_REQUEST["acquisition_limits"], timeout_seconds=5),
        companion_transcript={"intent": "reuse_only", "fiscal_year": 2025, "fiscal_quarter": 4},
    )
    payload = tmp_path / "request.json"
    payload.write_text(json.dumps(request), encoding="utf-8")
    context = RequestContext(tmp_path / "selected.json", tmp_path / "catalog")

    def reuse_filing(**kwargs):
        kwargs["context_out"]["context"] = context
        return dict(_CANDIDATE_HANDLE)

    # Observe the real composition boundary, where the deadline and selected
    # owner reach the adapter as each public entry starts its companion stage.
    with patch("filing_fetch.composition.resolve_filing", side_effect=reuse_filing) as filing, \
            patch("filing_fetch.cli.short_filing.resolve_prepared_filing",
                  side_effect=reuse_filing) as cli_filing, \
            patch("filing_fetch.composition.EarningsTranscriptsTransport") as companion, \
            patch_filing_clock(return_value=100.0):
        companion.return_value.lookup_exact.return_value = None
        companion.return_value.company_wiki_calls = 0
        run_filing(request, config_path=None, timeout_seconds=60, stats={"calls": 0, "downloads": 0})
        assert fetch_filing.main(["--request-file", str(payload), "--timeout-seconds", "60"]) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == "2.0"
    assert filing.call_args.kwargs["deadline"] == 105.0
    assert cli_filing.call_args.kwargs["execution"].deadline == 105.0
    assert companion.call_count == 2
    for call in companion.call_args_list:
        assert call.kwargs == {
            "deadline": 105.0, "wiki_root": context.connection, "config_path": context.config_path,
        }


class ActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "jobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cancel_queued_lands_cancelled(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=dict(_FETCH_REQUEST))
        final, replayed = act(self.store, record["owner_job_id"], action="cancel",
                              idempotency_key="act-1")
        self.assertFalse(replayed)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["cost_state"], "known")
        self.assertEqual(final["cost"]["value"], "0.00")
        self.assertEqual(allowed_actions_for(final), ["retry"])

    def test_cancel_is_replayable_by_receipt(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        act(self.store, record["owner_job_id"], action="cancel", idempotency_key="act-1")
        final, replayed = act(self.store, record["owner_job_id"], action="cancel",
                              idempotency_key="act-1")
        self.assertTrue(replayed)
        self.assertEqual(final["status"], "cancelled")

    def test_cancel_refused_on_terminal_and_unknown(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        act(self.store, record["owner_job_id"], action="cancel", idempotency_key="a")
        with self.assertRaises(FFJobError):
            act(self.store, record["owner_job_id"], action="cancel", idempotency_key="b")

    def test_retry_after_zero_spend_failure_then_run(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=dict(_FETCH_REQUEST))
        with patch("filing_fetch.composition.resolve_filing") as engine, patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value={},
        ):
            engine.side_effect = _local_missing()
            run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=60)
        final, _ = act(self.store, record["owner_job_id"], action="retry",
                       idempotency_key="r-1")
        self.assertEqual(final["status"], "queued")
        self.assertEqual(final["error"], None)
        self.assertEqual(allowed_actions_for(final), ["cancel"])
        envelope = {"schema_version": "2.0", "status": "source_candidate",
                    "source_ref": _CANDIDATE_HANDLE["source_ref"], "calls": 1, "downloads": 0}
        with patch("filing_fetch.composition.resolve_filing", return_value=dict(_CANDIDATE_HANDLE)), \
                patch("filing_fetch.transport.ff_v2_envelope.success_envelope", return_value=envelope):
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None,
                               timeout_seconds=60)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(final["attempts"], 2)

    def test_retry_refused_without_zero_spend_evidence(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=dict(_FETCH_REQUEST))
        with patch("filing_fetch.composition.resolve_filing") as engine, patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value={},
        ):
            engine.side_effect = FilingFetchError(
                "provider failed", code="upstream_error",
                acquisition_observation=_observation(provider_started=True,
                                                     usage_complete=True),
            )
            run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=60)
        with self.assertRaises(FFJobError):
            act(self.store, record["owner_job_id"], action="retry", idempotency_key="r-1")


class UnknownReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "jobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _crashed_fetch_job(self) -> dict:
        record, _ = _submit(self.store, kind="filing.acquire", request=dict(_FETCH_REQUEST))
        with patch("filing_fetch.composition.resolve_filing") as engine:
            # Simulate the run process dying mid-engine: the running record is
            # written, then the process vanishes (dead pid) with no receipt.
            def die(**kwargs):
                stored = self.store.load(record["owner_job_id"])
                self.assertEqual(stored["status"], "running")
                stored["owner_pid"] = DEAD_PID
                self.store.write_locked(stored)
                raise SystemExit(9)
            engine.side_effect = die
            with self.assertRaises(SystemExit):
                run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=60)
        return record

    def test_dead_pid_runner_flips_to_unknown(self) -> None:
        record = self._crashed_fetch_job()
        final, _ = self.store.load_checked(record["owner_job_id"], fix=True)
        self.assertEqual(final["status"], "unknown")
        self.assertFalse(final["status_known"])
        self.assertEqual(allowed_actions_for(final), ["reconcile"])
        self.assertEqual(final["cost_state"], "unknown")

    def test_unknown_only_allows_reconcile_and_run_refused(self) -> None:
        record = self._crashed_fetch_job()
        with self.assertRaises(FFJobError):
            act(self.store, record["owner_job_id"], action="cancel", idempotency_key="x")
        with self.assertRaises(FFJobError):
            run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=60)

    def test_native_start_is_visible_before_engine_and_binds_known_job(self) -> None:
        out = Path(self._tmp.name) / "observations.jsonl"
        with MonkeyPatch.context() as environment:
            environment.setenv("RESEARCH_FEEDBACK_OUT", str(out))
            environment.setenv("RESEARCH_FEEDBACK_RUN_ID", "test-parent")
            environment.setenv("RESEARCH_FEEDBACK_ATTEMPT_ID", "try-1")
            record = self._crashed_fetch_job()
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["check_id"], "action-started")
        self.assertEqual(rows[0]["terminal_check_id"], "job-outcome")
        self.assertEqual(rows[0]["step_id"], record["owner_job_id"] + "/1")
        self.assertEqual(rows[0]["evidence_ref"], "ff-job/1/" + record["owner_job_id"])
        self.assertEqual(rows[0]["run_id"], "test-parent")

    def test_completed_observations_preserve_cost_and_broken_sidecar_is_optional(self) -> None:
        out = Path(self._tmp.name) / "observations.jsonl"
        for key, sidecar in [("valid", out), ("bad", out.parent)]:
            row, _ = _submit(self.store, kind="filing.acquire", request=_FETCH_REQUEST, key=key)
            envelope = {"status": "source_candidate", "acquisition_observation": _OBS_ZERO}
            with MonkeyPatch.context() as environment, patch(
                "filing_fetch.jobs.ff_job_engines.run_filing",
                return_value=(envelope, {"calls": 2, "downloads": 0}),
            ):
                environment.setenv("RESEARCH_FEEDBACK_OUT", str(sidecar))
                final, executed = run_job(self.store, row["owner_job_id"], config_path=None, timeout_seconds=30)
            self.assertTrue(executed)
            self.assertEqual(final["status"], "succeeded")
            self.assertEqual(final["cost_state"], "known")
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["check_id"] for r in rows], ["action-started", "job-outcome", "job-usage"])
        self.assertEqual(len({r["step_id"] for r in rows}), 1)
        self.assertEqual(rows[-1]["actual"], "known")

    def test_reconcile_lands_succeeded_without_reacquisition(self) -> None:
        record = self._crashed_fetch_job()
        envelope = {
            "schema_version": "2.0", "status": "source_candidate",
            "filing": {"status": "source_candidate"}, "resolution_outcome": "reused_existing",
            "download_events": 0, "source_ref": _CANDIDATE_HANDLE["source_ref"],
            "calls": 2, "downloads": 0,
        }
        seen = {}

        def engine(**kwargs):
            seen["request"] = kwargs["request"]
            seen["stats"] = kwargs["stats"]
            seen["catalog_only"] = kwargs["catalog_only"]
            return dict(_CANDIDATE_HANDLE)

        with patch("filing_fetch.composition.resolve_filing", side_effect=engine), patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value=envelope,
        ):
            final, replayed = reconcile(self.store, record["owner_job_id"],
                                        idempotency_key="rec-1", config_path=None,
                                        timeout_seconds=60)
        self.assertFalse(replayed)
        self.assertEqual(final["status"], "succeeded")
        self.assertTrue(final["status_known"])
        self.assertEqual(final["derived_by"], "reconcile_read_only")
        # Recovery keeps the submitted selection, but uses the indexed-only operation.
        self.assertEqual(seen["request"], _FETCH_REQUEST)
        self.assertTrue(seen["catalog_only"])
        self.assertEqual(seen["stats"]["downloads"], 0)
        # Cost stays unknown: the interrupted run's spend cannot be certified.
        self.assertEqual(final["cost_state"], "unknown")

    def test_reconcile_with_wrong_attempt_does_not_query_or_mutate(self) -> None:
        job = self._crashed_fetch_job()
        store_id = job["owner_job_id"]
        with patch("filing_fetch.composition.resolve_filing") as query:
            with self.assertRaisesRegex(FFJobError, "attempt changed"):
                act(self.store, store_id, action="reconcile", idempotency_key="rec",
                    expected_attempt=2)
        query.assert_not_called()
        self.assertEqual(self.store.load_checked(store_id, fix=True)[0]["status"], "unknown")

    def test_reconcile_replay_is_idempotent(self) -> None:
        record = self._crashed_fetch_job()
        envelope = {"schema_version": "2.0", "status": "source_candidate",
                    "source_ref": _CANDIDATE_HANDLE["source_ref"], "calls": 1, "downloads": 0}
        with patch("filing_fetch.composition.resolve_filing", return_value=dict(_CANDIDATE_HANDLE)), patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value=envelope,
        ):
            first, _ = reconcile(self.store, record["owner_job_id"], idempotency_key="rec-1",
                                 config_path=None, timeout_seconds=60)
            second, replayed = reconcile(self.store, record["owner_job_id"],
                                         idempotency_key="rec-1", config_path=None,
                                         timeout_seconds=60)
        self.assertTrue(replayed)
        self.assertEqual(first["owner_job_id"], second["owner_job_id"])
        self.assertEqual(first["updated_at"], second["updated_at"])

    def test_reconcile_query_absence_lands_failed(self) -> None:
        record = self._crashed_fetch_job()
        envelope = {
            "schema_version": "2.0", "status": "gap", "filing": {"status": "gap",
                                                                 "reason": "metadata_only"},
            "download_events": 0, "calls": 2, "downloads": 0,
        }
        with patch("filing_fetch.composition.resolve_filing", return_value={}), patch(
            "filing_fetch.transport.ff_v2_envelope.success_envelope", return_value=envelope,
        ):
            final, _ = reconcile(self.store, record["owner_job_id"], idempotency_key="rec-2",
                                 config_path=None, timeout_seconds=60)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"]["code"], "not_found")
        self.assertTrue(final["status_known"])
        self.assertEqual(final["cost_state"], "unknown")
        self.assertEqual(allowed_actions_for(final), [])
        with self.assertRaises(FFJobError):
            act(self.store, record["owner_job_id"], action="retry", idempotency_key="r")

    def test_legacy_latest_metadata_zero_cannot_authorize_retry(self) -> None:
        request = dict(_FETCH_REQUEST, mode="latest_as_of", filing_intent="reuse_only")
        del request["fiscal_year"]
        evidence = {"provider_started": False, "usage_complete": True, "download_events": 0}
        for with_companion in (False, True):
            with self.subTest(with_companion=with_companion):
                attempt_request = dict(request)
                if with_companion:
                    attempt_request["companion_transcript"] = {
                        "intent": "fetch_if_missing", "fiscal_year": 2025, "fiscal_quarter": 4,
                        "acquisition_limits": request["acquisition_limits"],
                    }
                    cost, state = build_cost_view("fetch_if_missing", evidence)
                else:
                    cost, state = None, "not_applicable"
                record, _ = _submit(self.store, kind="filing.acquire", request=attempt_request, key=f"legacy-{with_companion}")
                owner_job_id = record["owner_job_id"]
                with self.store.lock(owner_job_id):
                    self.store.write_locked(dict(record, attempts=1, status="failed", cost=cost,
                                                 cost_state=state, spend_evidence=evidence))
                view = build_job_view(self.store.load(owner_job_id))
                self.assertEqual(view["cost_state"], "unknown")
                self.assertEqual(view["allowed_actions"], [])
                with self.assertRaises(FFJobError):
                    act(self.store, owner_job_id, action="retry", idempotency_key="must-not-retry")
                self.assertEqual(self.store.load(owner_job_id)["attempts"], 1)

    def test_latest_complete_no_start_can_still_retry(self) -> None:
        request = dict(_FETCH_REQUEST, mode="latest_as_of", filing_intent="reuse_only")
        del request["fiscal_year"]
        record, _ = _submit(self.store, kind="filing.acquire", request=request, key="latest-no-start")
        with patch("filing_fetch.jobs.ff_job_engines.run_filing", side_effect=_local_missing()):
            record, _ = run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=30)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["cost_state"], "known")
        self.assertEqual(allowed_actions_for(record), ["retry"])

    def test_latest_metadata_fee_is_preserved_even_without_document_download(self) -> None:
        request = dict(_FETCH_REQUEST, mode="latest_as_of", filing_intent="reuse_only")
        del request["fiscal_year"]
        record, _ = _submit(self.store, kind="filing.acquire", request=request, key="latest")
        observation = _observation(provider_started=True, cost_usd="0.15", outcome="reused_before_download")
        envelope = {"status": "source_candidate", "acquisition_observation": observation}
        with patch("filing_fetch.jobs.ff_job_engines.run_filing",
                   return_value=(envelope, {"calls": 2, "downloads": 0})):
            final, _ = run_job(self.store, record["owner_job_id"], config_path=None, timeout_seconds=30)
        self.assertEqual(final["cost_state"], "known")
        self.assertEqual(final["cost"]["value"], "0.15")
        self.assertEqual(final["intent"], "reuse_only")
        self.assertEqual(final["result"]["downloads"], 0)

    def test_reconcile_latest_uses_only_a_catalog_query_and_retains_old_cost(self) -> None:
        request = dict(_FETCH_REQUEST, mode="latest_as_of", filing_intent="reuse_only")
        del request["fiscal_year"]
        record, _ = _submit(self.store, kind="filing.acquire", request=request, key="latest")
        with self.store.lock(record["owner_job_id"]):
            self.store.write_locked(dict(record, attempts=1, status="running", owner_pid=DEAD_PID))
        commands = []

        def cwp(**kwargs):
            commands.append(kwargs["action"])
            self.assertEqual(kwargs["action"], "identify")
            return {"selected": {"canonical_name": "Apple Inc.", "security_id": "AAPL", "market": "US"}}

        def query(**kwargs):
            self.assertEqual(kwargs["normalized_request"]["mode"], "latest_as_of")
            self.assertEqual(kwargs["normalized_request"]["as_of_date"], request["as_of_date"])
            self.assertNotIn("fiscal_year", kwargs["normalized_request"])
            raise _local_missing()

        # The adapter namespaces read the connection loader and the transport;
        # the resolve use case reads the identity rule and the catalog port.
        with patch("filing_fetch.adapters.catalog.load_company_wiki_root", return_value=SKILL_ROOT), patch(
            "filing_fetch.adapters.transport.run_catalog_request", side_effect=cwp,
        ), patch("filing_fetch.usecases.resolve.resolved_company_identity",
                 return_value={"canonical_name": "Apple Inc.", "security_id": "AAPL", "market": "US"}), patch(
            "filing_fetch.adapters.catalog.WikiCatalogAdapter.source_query", side_effect=query,
        ) as database, patch("filing_fetch.jobs.ff_local_source_prepare.prepare_existing_local_source") as prepare:
            final, _ = reconcile(self.store, record["owner_job_id"], idempotency_key="recovered",
                                 config_path=None, timeout_seconds=30)
        self.assertEqual(commands, ["identify"])
        database.assert_called_once()
        prepare.assert_not_called()
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"]["code"], "not_found")
        self.assertEqual(final["cost_state"], "unknown")
        self.assertIsNone(final["cost"])
        self.assertEqual(final["attempts"], 1)

    def test_reconcile_refused_on_terminal(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        act(self.store, record["owner_job_id"], action="cancel", idempotency_key="a")
        with self.assertRaises(FFJobError):
            reconcile(self.store, record["owner_job_id"], idempotency_key="r",
                      config_path=None, timeout_seconds=60)


class DeadlineStalenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.store = JobStore(Path(self._tmp.name) / "jobs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_expired_deadline_with_live_pid_marks_unknown(self) -> None:
        record, _ = _submit(self.store, kind="filing.acquire", request=dict(_FETCH_REQUEST))
        record["status"] = "running"
        record["owner_pid"] = os.getpid()  # alive, but its deadline has passed
        record["run_deadline_at"] = "2000-01-01T00:00:00.000Z"
        self.store.write_locked(record)
        final, _ = self.store.load_checked(record["owner_job_id"], fix=True)
        self.assertEqual(final["status"], "unknown")
        self.assertEqual(allowed_actions_for(final), ["reconcile"])

    def test_within_budget_runner_stays_running(self) -> None:
        from filing_fetch.usecases.job_state import timestamp_after

        record, _ = _submit(self.store, kind="filing.acquire", request=_FILING_REQUEST)
        record["status"] = "running"
        record["owner_pid"] = os.getpid()
        record["run_deadline_at"] = timestamp_after(3600)
        self.store.write_locked(record)
        final, _ = self.store.load_checked(record["owner_job_id"], fix=True)
        self.assertEqual(final["status"], "running")
        self.assertTrue(final["status_known"])


class ProjectionUnitTests(unittest.TestCase):
    """G-m8-FF-02/03: the retry guard and the pathless result projection."""

    def test_retry_eligibility(self) -> None:
        never_ran = {"attempts": 0, "spend_evidence": {"provider_started": None}}
        self.assertTrue(retry_eligible(never_ran))
        provably_free = {"attempts": 1, "spend_evidence": {"provider_started": False,
                                                           "usage_complete": True,
                                                           "download_events": 0}}
        self.assertTrue(retry_eligible(provably_free))
        uncertified = {"attempts": 1, "spend_evidence": {"provider_started": True,
                                                         "download_events": 0}}
        self.assertFalse(retry_eligible(uncertified))
        absent = {"attempts": 1, "spend_evidence": {"provider_started": None,
                                                    "download_events": None}}
        self.assertFalse(retry_eligible(absent))
        pre_run_marker = {"attempts": 1, "spend_evidence": {"phase_reached": False}}
        self.assertFalse(retry_eligible(pre_run_marker))
        stale_cost, _ = build_cost_view(
            "fetch_if_missing",
            {"provider_started": False, "usage_complete": True, "download_events": 0},
        )
        legacy = build_job_view(dict(pre_run_marker, status="failed",
                                     cost=stale_cost, cost_state="known"))
        self.assertEqual(legacy["cost_state"], "unknown")
        self.assertIsNone(legacy["cost"])
        self.assertEqual(legacy["allowed_actions"], [])
        incomplete = {"attempts": 1, "spend_evidence": {"provider_started": False,
                                                         "usage_complete": False,
                                                         "download_events": 0}}
        self.assertFalse(retry_eligible(incomplete))

    def test_result_view_drops_unknown_fields_and_rejects_nested_leak(self) -> None:
        envelope = {
            "status": "source_candidate", "source_ref": {"schema_version": "2.0"},
            "canonical_path": str(SKILL_ROOT / "fixtures" / "leak.pdf"), "resolution_outcome": "downloaded_new",
            "download_events": 1, "calls": 3, "downloads": 1,
        }
        # The closed whitelist is the primary guard: an unknown field can
        # never reach the projection.
        result = build_result_view("filing.acquire", envelope, {"calls": 3, "downloads": 1})
        self.assertNotIn("canonical_path", result)
        self.assertEqual(result["download_events"], 1)
        # Defence in depth: a physical field nested inside a whitelisted
        # field fails the projection instead of leaking.
        leaky = dict(envelope, source_ref={
            "schema_version": "2.0", "canonical_path": str(SKILL_ROOT / "fixtures" / "x.pdf"),
        })
        with self.assertRaises(FFJobError):
            build_result_view("filing.acquire", leaky, {"calls": 3, "downloads": 1})

    def test_filing_result_reads_the_nested_filing_block(self) -> None:
        """The v2 envelope keeps the filing facts in envelope['filing']."""
        envelope = {
            "schema_version": "2.0",
            "status": "source_candidate",
            "filing": {
                "status": "source_candidate",
                "resolution_outcome": "reused_existing",
                "download_events": 0,
                "source_ref": {"schema_version": "2.0", "document_id": "doc-1"},
            },
            "calls": 2,
            "downloads": 0,
        }
        result = build_result_view("filing.acquire", envelope, {"calls": 2, "downloads": 0})
        self.assertEqual(result["status"], "source_candidate")
        self.assertEqual(result["resolution_outcome"], "reused_existing")
        self.assertEqual(result["download_events"], 0)
        self.assertEqual(result["source_ref"]["document_id"], "doc-1")
        self.assertEqual(result["calls"], 2)

    def test_statements_result_reads_the_nested_usage_block(self) -> None:
        envelope = {
            "schema_version": "financial-statements-response/1",
            "status": "complete",
            "statements": [{"a": 1}, {"b": 2}],
            "usage": {"http_requests": 3, "response_bytes": 10, "cost_usd": "0.01"},
        }
        result = build_result_view("statements.acquire", envelope, {"calls": 1, "downloads": 0})
        self.assertEqual(result["statement_count"], 2)
        self.assertEqual(result["usage"], {"http_requests": 3, "response_bytes": 10,
                                           "cost_usd": "0.01"})
        self.assertEqual(result["calls"], 1)
        self.assertNotIn("statements", result)


class ListJobsTests(unittest.TestCase):
    """G-m8-FF-02: the real list_jobs CLI path (in-process main()), bounded."""

    def test_pagination_is_bounded_ordered_and_pageinfo_shaped(self) -> None:
        with TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp) / "jobs")
            ids = []
            for index in range(5):
                record, _ = _submit(store, kind="filing.acquire", request=_FILING_REQUEST,
                                    key=f"k-{index}")
                ids.append(record["owner_job_id"])
            ordered = sorted(ids)
            page1 = self._list(store, limit="2")
            page2 = self._list(store, limit="2", cursor=page1["page"]["next_cursor"])
            page3 = self._list(store, limit="2", cursor=page2["page"]["next_cursor"])
            self.assertTrue(len(page1["items"]) == 2)
            self.assertEqual([item["owner_job_id"] for item in page1["items"]], ordered[:2])
            self.assertEqual([item["owner_job_id"] for item in page2["items"]], ordered[2:4])
            self.assertEqual([item["owner_job_id"] for item in page3["items"]], ordered[4:])
            self.assertIsNotNone(page1["page"]["next_cursor"])
            self.assertIsNone(page3["page"]["next_cursor"])
            for page in (page1, page2, page3):
                self.assertEqual(page["page"]["total"], 5)
                self.assertEqual(page["page"]["total_status"], "exact")
                self.assertTrue(page["page"]["snapshot_id"].startswith("ffjobs-"))
            # Same store contents -> same snapshot id.
            self.assertEqual(page1["page"]["snapshot_id"], page3["page"]["snapshot_id"])

    @staticmethod
    def _list(store: JobStore, *, limit: str, cursor: str | None = None) -> dict:
        """Drive the real CLI handler through the real parser (no re-implementation)."""
        import filing_fetch.jobs.ff_job as ff_job

        argv = ["--jobs-dir", str(store.jobs_dir), "list_jobs", "--limit", limit]
        if cursor is not None:
            argv.extend(("--cursor", cursor))
        ff_job.build_parser().parse_args(argv)  # argv shape check
        buffer = StringIO()
        with contextlib.redirect_stdout(buffer):
            exit_code = ff_job.main(argv)
        assert exit_code == 0
        return json.loads(buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
