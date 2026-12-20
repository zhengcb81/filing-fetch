"""FF-G02: the optional candidate detail is read completely, never as a gate.

The producer publishes the candidate list as optional diagnostic evidence on
an ambiguous/not_found operation. Before FF-G02 a list longer than five
records, a new business reason, an extension field or one malformed record
turned the whole reply into ``upstream_error / invalid_producer_schema`` and
the caller lost every candidate.

These tests pin the repaired behaviour: the reader keeps every record it can
interpret, in the producer's order, isolates a record it cannot, and never
changes the upstream business status because of a diagnostic.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

import filing_fetch.jobs.fetch_filing as ff
from filing_fetch.cli import short_filing
from filing_fetch.transport.filing_contracts import FilingFetchError
from filing_fetch.jobs.ff_job_contracts import build_job_view, error_view_from_exception
from filing_fetch.jobs.ff_source_candidate import projected_error_candidates
from filing_fetch.transport.ff_v2_envelope import error_envelope
from test_source_ref_v2_db_query import _operation_v2
import filing_fetch.domain.operations as ff_operations  # noqa: E402


def _candidate(n: int = 1, **overrides) -> dict:
    sha = f"{n:064x}"
    item = {
        "document_id": f"urn:company-wiki:document:sha256:{sha}",
        "title": f"Fixture Co 2025 Semi-Annual Report {n}",
        "document_kind": "semi_annual_report",
        "provider": "fmp",
        "provider_document_id": f"0001032-{n:04d}",
        "form_type": "6-K",
        "fiscal_year": 2025,
        "fiscal_period": "H1",
        "language": "en",
        "content_sha256": sha,
        "byte_size": 1024 * n,
        "publication_status": "known",
        "exclusion_reason": "published_date_unknown",
    }
    item.update(overrides)
    return item


def _operation(status: str = "ambiguous", candidates: list | None = None,
               reason: str | None = "multiple_candidates") -> dict:
    payload = _operation_v2(status=status, outcome=None)
    if candidates is not None:
        payload["candidates"] = candidates
    if reason is not None:
        payload["reason"] = reason
    return payload


def _request() -> dict:
    return {
        "schema_version": "2.0",
        "company_query": "Fixture Co",
        "market": "HK",
        "document_kind": "semi_annual_report",
        "fiscal_year": 2025,
        "fiscal_period": "H1",
        "as_of_date": "2026-10-21",
        "filing_intent": "reuse_only",
    }


def _raised(payload: dict) -> FilingFetchError:
    with pytest.raises(FilingFetchError) as caught:
        ff_operations.interpret_pathless_operation(
            payload, operation="ensure", request=_request(),
            company_identity={}, stats={"calls": 0, "downloads": 0},
        )
    return caught.value


class TestG02ReadSide:
    """The reader takes every record it can interpret."""

    def test_five_records_are_read_in_order_with_their_fields(self):
        payload = _operation(candidates=[_candidate(n) for n in range(1, 6)])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert exc.candidates == payload["candidates"]
        assert [item["document_id"] for item in exc.candidates] == [
            item["document_id"] for item in payload["candidates"]
        ]
        assert exc.debug_trace is None

    def test_twelve_records_are_read_instead_of_rejecting_the_reply(self):
        payload = _operation(candidates=[_candidate(n) for n in range(1, 13)])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert len(exc.candidates) == 12
        assert exc.candidates == payload["candidates"]

    @pytest.mark.parametrize("count", [1, 2, 5, 6, 12, 40])
    def test_behaviour_does_not_depend_on_a_fixed_limit(self, count):
        payload = _operation(candidates=[_candidate(n) for n in range(1, count + 1)])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert len(exc.candidates) == count

    def test_new_reason_and_extension_field_keep_the_business_status(self):
        payload = _operation(candidates=[
            _candidate(1),
            _candidate(2, future_public_hint="next-cycle",
                       exclusion_reason="new_publication_cycle"),
        ])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert len(exc.candidates) == 2
        assert exc.candidates[1]["exclusion_reason"] == "new_publication_cycle"
        # The extension field is not a field FF uses: it is tolerated on the
        # wire and never published.
        assert "future_public_hint" not in exc.candidates[1]
        assert exc.debug_trace is None

    def test_trailing_evidence_stays_reachable_in_a_long_list(self):
        payload = _operation(candidates=[
            *[_candidate(n) for n in range(1, 12)],
            _candidate(12, future_public_hint="next-cycle",
                       exclusion_reason="new_publication_cycle"),
        ])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert len(exc.candidates) == 12
        assert exc.candidates[-1]["exclusion_reason"] == "new_publication_cycle"

    def test_a_broken_record_is_isolated_and_the_rest_survives(self):
        payload = _operation(candidates=[
            *[_candidate(n) for n in range(1, 12)],
            _candidate(12, content_sha256="not-hex"),
        ])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert len(exc.candidates) == 11
        assert exc.candidates == [_candidate(n) for n in range(1, 12)]

    def test_the_isolation_diagnostic_names_the_ordinal_and_the_category(self):
        payload = _operation(candidates=[
            _candidate(1),
            _candidate(2, byte_size=-1),
            _candidate(3),
        ])
        exc = _raised(payload)
        assert exc.debug_trace == ["candidate[1]: invalid:byte_size"]

    def test_a_record_with_no_recognized_field_is_isolated(self):
        # An unrecognized extension field on its own is not a candidate: the
        # record is isolated under its own category, and the other records
        # keep their place.
        payload = _operation(candidates=[
            {"api_key": "synthetic-credential-marker"},
            _candidate(1),
        ])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert exc.candidates == [_candidate(1)]
        assert exc.debug_trace == ["candidate[0]: unrecognized_fields"]
        assert "synthetic-credential-marker" not in json.dumps(exc.candidates)

    def test_the_isolation_diagnostic_carries_no_producer_value(self):
        payload = _operation(candidates=[
            _candidate(1, title="", provider="secret-provider-value"),
        ])
        exc = _raised(payload)
        assert exc.debug_trace == ["candidate[0]: invalid:title"]
        assert "secret-provider-value" not in json.dumps(exc.debug_trace)
        assert "Fixture Co" not in json.dumps(exc.debug_trace)

    def test_every_broken_record_is_reported_by_its_ordinal(self):
        payload = _operation(candidates=[
            _candidate(1, content_sha256="not-hex"),
            _candidate(2),
            _candidate(3, fiscal_year="2025"),
        ])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        sparse = _candidate(3)
        sparse.pop("fiscal_year")
        assert exc.candidates == [_candidate(2), sparse]
        assert exc.debug_trace == [
            "candidate[0]: invalid:content_sha256",
            "candidate[2]: invalid:fiscal_year",
        ]

    def test_all_records_broken_keeps_the_status_and_publishes_nothing(self):
        payload = _operation(candidates=[
            _candidate(1, content_sha256="not-hex"),
            _candidate(2, byte_size="1024"),
        ])
        exc = _raised(payload)
        assert exc.code == "ambiguous"
        assert exc.candidates is None
        assert exc.debug_trace == [
            "candidate[0]: invalid:content_sha256",
            "candidate[1]: invalid:byte_size",
        ]

    def test_a_legacy_payload_without_candidates_is_unchanged(self):
        payload = _operation_v2(status="not_found", outcome=None)
        assert ff_operations._validated_operation(payload, "ensure") == payload
        exc = _raised(payload)
        assert exc.code == "not_found"
        assert exc.candidates is None
        assert exc.debug_trace is None

    def test_a_valid_legacy_candidate_list_is_unchanged(self):
        payload = _operation(candidates=[_candidate(1), _candidate(2)])
        exc = _raised(payload)
        assert exc.candidates == payload["candidates"]
        assert exc.debug_trace is None


class TestG02NegativeCases:
    """The real protocol errors still fail closed."""

    @pytest.mark.parametrize(
        "status", ["completed", "gap", "unavailable", "blocked"],
    )
    def test_candidates_on_a_non_ambiguous_status_fail_closed(self, status):
        payload = _operation(status=status, candidates=[_candidate(1)], reason=None)
        if status == "completed":
            payload["source_ref"] = _operation_v2(status="completed")["source_ref"]
        with pytest.raises(FilingFetchError) as caught:
            ff_operations._validated_operation(payload, "ensure")
        assert caught.value.code == "upstream_error"
        assert caught.value.upstream_cause["code"] == "invalid_producer_schema"

    def test_a_candidate_block_that_is_not_a_list_fails_closed(self):
        payload = _operation(candidates={"document_id": "urn:x"}, reason=None)
        with pytest.raises(FilingFetchError) as caught:
            ff_operations._validated_operation(payload, "ensure")
        assert caught.value.code == "upstream_error"
        assert caught.value.upstream_cause["code"] == "invalid_producer_schema"

    @pytest.mark.parametrize(
        "bad_reason", ["Not A Token", "multiple candidates", "", "9starts", "x" * 81],
    )
    def test_a_bad_top_level_reason_token_fails_closed(self, bad_reason):
        payload = _operation(status="not_found", candidates=[_candidate(1)],
                             reason=bad_reason)
        with pytest.raises(FilingFetchError) as caught:
            ff_operations._validated_operation(payload, "ensure")
        assert caught.value.code == "upstream_error"

    def test_a_broken_top_level_operation_still_fails_closed(self):
        payload = _operation(candidates=[_candidate(1)], reason=None)
        payload["status"] = "not_a_status"
        with pytest.raises(FilingFetchError) as caught:
            ff_operations._validated_operation(payload, "ensure")
        assert caught.value.code == "upstream_error"
        assert caught.value.upstream_cause["code"] == "invalid_producer_schema"

    def test_a_cross_identity_candidate_list_still_fails_closed(self):
        # The identity path resolves one listing; a candidate that belongs to
        # another issuer is not a candidate detail problem and never reaches
        # the operation reader.
        from filing_fetch.domain.identity import resolved_company_identity
        with pytest.raises(FilingFetchError) as caught:
            resolved_company_identity({
                "schema_version": "1.0",
                "status": "ambiguous",
                "reason": "ambiguous",
                "candidates": [{"canonical_name": "Other Co", "market": "US"}],
            })
        assert caught.value.code == "identity_error"


class TestG02PublicFaces:
    """Both public faces answer alike."""

    def test_the_v2_envelope_carries_every_candidate(self):
        exc = _raised(_operation(candidates=[_candidate(n) for n in range(1, 13)]))
        envelope = error_envelope(
            exc.code, str(exc), retryable=exc.retryable, candidates=exc.candidates,
        )
        assert envelope["filing"]["candidates"] == exc.candidates
        assert envelope["filing"]["hint"]

    def test_the_job_error_view_carries_every_candidate(self):
        exc = _raised(_operation(candidates=[_candidate(n) for n in range(1, 13)]))
        view = error_view_from_exception(exc, "ffjob-000000000001")
        assert view["candidates"] == exc.candidates
        assert len(view["candidates"]) == 12

    def test_a_stored_job_error_keeps_its_readable_candidates(self):
        # The stored-error face shares the same projection: one unreadable
        # record no longer empties the durable error. (A stored error that
        # carries a physical location is a separate, pre-existing fatal
        # guard on the whole error block, not a candidate problem.)
        error = {
            "code": "ambiguous",
            "message": "company-wiki ensure ambiguous: multiple_candidates",
            "owner": "filing-fetch",
            "retryable": False,
            "next_actions": ["resubmit_with_disambiguation"],
            "correlation_id": "ffjob-000000000001",
            "candidates": [_candidate(1), {"unknown_only": "junk"}, _candidate(2)],
        }
        view = build_job_view({
            "command_id": "cmd-1",
            "owner_job_id": "ffjob-000000000001",
            "status": "failed",
            "status_known": True,
            "allowed_actions": [],
            "started_at": "2026-11-15T00:00:00Z",
            "updated_at": "2026-11-15T00:00:01Z",
            "cost": None,
            "cost_state": "unknown",
            "error": error,
            "recovery_capability": "durable_owner_job",
            "kind": "filing.acquire",
            "intent": "reuse_only",
            "idempotency_key": "k-1",
            "attempts": 1,
            "execution_count": 1,
            "result": None,
        })
        assert view["error"]["candidates"] == [_candidate(1), _candidate(2)]
        assert "unknown_only" not in str(view["error"])

    def test_the_v2_envelope_keeps_a_broken_record_out_and_the_rest_in(self):
        exc = _raised(_operation(candidates=[
            _candidate(1, content_sha256="not-hex"),
            _candidate(2),
        ]))
        envelope = error_envelope(
            exc.code, str(exc), retryable=exc.retryable, candidates=exc.candidates,
        )
        assert envelope["filing"]["candidates"] == [_candidate(2)]

    def test_one_unprojectable_record_does_not_empty_the_public_block(self):
        projected = projected_error_candidates([
            {"ticker": "GOOGL"},
            {"bundle": "originals.bundle"},
            "not-a-dict",
            {"unknown_only": "junk"},
        ])
        assert projected == [{"ticker": "GOOGL"}]

    def test_a_record_carrying_a_path_is_never_published(self):
        exc = _raised(_operation(candidates=[
            _candidate(1, path="hidden/original.pdf"),
            _candidate(2),
        ]))
        assert exc.code == "ambiguous"
        assert exc.candidates == [_candidate(2)]
        assert exc.debug_trace == ["candidate[0]: physical_location"]
        assert "hidden/original.pdf" not in json.dumps(exc.candidates)

    def test_a_record_carrying_a_credential_marker_is_never_published(self):
        exc = _raised(_operation(candidates=[
            _candidate(1, api_key="synthetic-credential-marker"),
            _candidate(2),
        ]))
        assert exc.code == "ambiguous"
        # The marker is not a field FF uses: the record survives with its
        # public fields, and the marker never reaches the public output.
        assert exc.candidates == [_candidate(1), _candidate(2)]
        assert "synthetic-credential-marker" not in json.dumps(exc.candidates)

    def test_the_cli_prints_the_full_candidate_list(self, monkeypatch, capsys):
        candidates = [_candidate(n) for n in range(1, 13)]

        def boom(**kwargs):
            raise FilingFetchError(
                "company-wiki ensure ambiguous: multiple_candidates",
                code="ambiguous", candidates=candidates,
            )

        monkeypatch.setattr(short_filing, "resolve_prepared_filing", boom)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_cli_request())))
        rc = ff.main([])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2
        assert out["filing"]["status"] == "ambiguous"
        assert out["filing"]["candidates"] == candidates
        assert out["calls"] == 0
        assert out["downloads"] == 0


def _cli_request() -> dict:
    return {
        "schema_version": "2.0",
        "company_query": "Fixture Co",
        "market": "HK",
        "document_kind": "semi_annual_report",
        "mode": "latest_as_of",
        "as_of_date": "2026-10-21",
        "filing_intent": "reuse_only",
        "acquisition_limits": {
            "max_bytes": 1048576,
            "timeout_seconds": 30,
            "max_cost_usd": "0",
        },
    }


@pytest.mark.parametrize("field", ["publication_status", "exclusion_reason"])
def test_candidate_machine_codes_preserve_new_reason_without_raw_diagnostic(field, tmp_path):
    private = str(tmp_path / "marker-private")
    credential = "ghp_" + "synthetic_credential_marker"
    valid = "provider_policy_new"
    candidates = [
        _candidate(1, **{field: private}),
        _candidate(2, **{field: credential}),
        _candidate(3, **{field: valid}),
    ]
    expected = [dict(item) for item in candidates]
    for item in expected[:2]:
        item.pop(field)
    reading = _raised(_operation(candidates=candidates))
    assert reading.code == "ambiguous"
    assert reading.candidates == expected
    assert reading.debug_trace == [
        f"candidate[0]: invalid:{field}",
        f"candidate[1]: invalid:{field}",
    ]

    for visible in (
        error_envelope("ambiguous", "fixture", retryable=False, candidates=candidates)["filing"]["candidates"],
        error_view_from_exception(
            FilingFetchError("fixture", code="ambiguous", candidates=candidates),
            "job-fixture",
        )["candidates"],
    ):
        assert visible == expected


def test_durable_candidate_projection_drops_nested_private_data():
    good = _candidate(1)
    bad = _candidate(2, title={"api_key": "synthetic-credential-marker"})
    projected = projected_error_candidates([good, bad])
    assert projected[0] == good
    assert projected[1]["document_id"] == bad["document_id"]
    assert "title" not in projected[1]
    assert "synthetic-credential-marker" not in json.dumps(projected)


def test_nullable_candidate_metadata_remains_optional_on_public_subprocess(tmp_path):
    _assert_public_candidate_cli(tmp_path, [sys.executable, "-B", str(
        Path(ff.__file__).resolve().parents[3] / "scripts" / "fetch_filing.py"
    )])


def _assert_public_candidate_cli(
    tmp_path: Path, command: list[str], *, env: dict[str, str] | None = None,
) -> None:
    private = str(tmp_path / "marker-private")
    tracked = [_candidate(n) for n in range(1, 13)]
    raw = [dict(item) for item in tracked]
    for key in ("provider_document_id", "fiscal_period", "language", "fiscal_year"):
        raw[1].pop(key)
        tracked[1].pop(key)
    raw[4]["publication_status"] = private
    tracked[4].pop("publication_status")
    raw[6]["provider"] = {"api_key": "synthetic-credential-marker"}
    tracked[6].pop("provider")
    raw[8]["exclusion_reason"] = tracked[8]["exclusion_reason"] = "provider_policy_new"
    raw[8]["provider_document_id"] = private
    tracked[8].pop("provider_document_id")
    raw[10]["content_sha256"] = "invalid-digest"
    tracked.pop(10)

    request = tmp_path / "request.json"
    request.write_text(json.dumps(_cli_request()), encoding="utf-8")
    config = tmp_path / "ff-config.json"
    producer = tmp_path / "producer.py"
    raw_reply = tmp_path / "cwp.json"
    call_log = tmp_path / "calls.jsonl"
    identity = {
        "schema_version": "1.0",
        "status": "resolved",
        "reason": "exact ticker",
        "resolved": {
            "canonical_name": "Fixture Co",
            "market": "HK",
            "exchange": "HKEX",
            "ticker": "00700",
            "security_id": "00700",
            "match_basis": "ticker",
            "matched_value": "00700",
            "source_name": "HKEX",
            "source_url": "https://www.hkexnews.hk",
            "source_record_id": "urn:company-wiki:security:HK:00700",
            "verified": True,
            "active": True,
        },
    }
    raw_reply.write_text(json.dumps({
        "identify": identity,
        "ensure": _operation(candidates=raw),
    }), encoding="utf-8")
    producer.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "root = Path(__file__).parent\n"
        "replies = json.loads((root / 'cwp.json').read_text(encoding='utf-8'))\n"
        "verb = next(arg for arg in sys.argv[1:] if arg in replies)\n"
        "with (root / 'calls.jsonl').open('a', encoding='utf-8') as log:\n"
        "    log.write(json.dumps([verb, sys.argv[1:]]) + chr(10))\n"
        "print(json.dumps(replies[verb]))\n",
        encoding="utf-8",
    )
    config.write_text(json.dumps({
        "schema_version": "1.0",
        "connection": {
            "cwd": str(tmp_path),
            "commands": {"catalog": [sys.executable, "-B", str(producer)]},
        },
    }), encoding="utf-8")
    result = subprocess.run(
        [*command, "--request-file", str(request), "--config", str(config),
         "--jobs-dir", str(tmp_path / "jobs")],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 2, result.stderr
    envelope = json.loads(result.stdout)
    assert envelope["filing"]["status"] == "ambiguous"
    assert envelope["filing"]["candidates"] == tracked
    assert envelope["calls"] == 2 and envelope["downloads"] == 0
    assert "marker-private" not in result.stdout + result.stderr
    assert "synthetic-credential-marker" not in result.stdout + result.stderr
    calls = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
    assert [call[0] for call in calls] == ["identify", "ensure"]
    assert "--allow-download" not in calls[-1][1]


def test_absolute_path_values_are_omitted_without_filtering_document_text(tmp_path):
    private = str(tmp_path / "marker-private")
    title_mentions_path = f"Quarterly release discusses {private} as an example"
    first = _candidate(1, title=title_mentions_path, provider_document_id=private)
    durable_identity = {"ticker": "ACME", "source_url": tmp_path.as_uri()}
    good = _candidate(2)
    expected = dict(first)
    expected.pop("provider_document_id")

    result = _raised(_operation(candidates=[first, good]))
    assert result.candidates == [expected, good]
    assert result.debug_trace == ["candidate[0]: invalid:provider_document_id"]
    assert projected_error_candidates([first, durable_identity, good]) == [
        expected, {"ticker": "ACME"}, good,
    ]
