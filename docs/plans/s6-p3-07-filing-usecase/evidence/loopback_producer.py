"""Loopback company-wiki stand-in for the P3-07A wheel verification.

A contract stand-in only, never a company-wiki implementation: it observes
what filing-fetch actually launches (one argv per configured operation, one
stdin document per request) and answers with the published payload shapes
recorded in ``evidence/entry-contracts``. Behaviour is driven entirely by
``scenario.json`` in its root directory, mutable state lives in
``state.json`` and every call is appended to ``calls.jsonl``. No network,
no provider, no real company-wiki.

Invocation (the connection config supplies the prefix)::

    python loopback_producer.py <root> <operation> [filing-fetch args...]
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

FILING_BYTES = b"isolated metadata-only source"
QUARTERLY_BYTES = b"isolated quarterly source"
TRANSCRIPT_ORIGINAL = (
    b'{"symbol":"AMD","period":"Q3","year":2026,'
    b'"content":"fixture transcript body"}'
)

REQUEST_ID = "urn:company-wiki:source-request:sha256:" + "a" * 64
POLICY_HASH = "b" * 64
CAP = 32 * 1024 * 1024  # ff_process_transport.MAX_JSON_OUTPUT_BYTES

IDENTITY = {
    "canonical_name": "Advanced Micro Devices, Inc.",
    "market": "US",
    "exchange": "NASDAQ",
    "ticker": "AMD",
    "security_id": "AMD",
    "match_basis": "ticker",
    "matched_value": "AMD",
    "source_name": "SEC",
    "source_url": "https://www.sec.gov/files/company_tickers.json",
    "source_record_id": "urn:company-wiki:security:US:AMD",
    "verified": True,
    "active": True,
}


def _ref(body: bytes) -> dict:
    digest = hashlib.sha256(body).hexdigest()
    return {
        "schema_version": "2.0",
        "document_id": "urn:company-wiki:document:sha256:" + digest,
        "source_id": "urn:company-wiki:source:sha256:" + digest,
        "content_sha256": digest,
        "byte_size": len(body),
        "mime_type": "application/pdf",
    }


def _candidate(body: bytes, **changes) -> dict:
    digest = hashlib.sha256(body).hexdigest()
    candidate = {
        "source_ref": _ref(body),
        "document_id": "urn:company-wiki:document:sha256:" + digest,
        "source_id": "urn:company-wiki:source:sha256:" + digest,
        "title": "AMD 2025 annual report",
        "document_kind": "annual_report",
        "fiscal_year": 2025,
        "fiscal_period": None,
        "period_end": "2025-12-31",
        "form_type": "10-K",
        "market": "US",
        "security_id": "AMD",
        "published_date": "2026-02-20",
        "https_url": "https://www.sec.gov/Archives/amd/2025",
        "snapshot_sha256": digest,
        "byte_size": len(body),
        "mime_type": "application/pdf",
        "retrieved_at": "2026-02-21T00:00:00Z",
        "collector_name": "filesystem-catalog-company_raw",
        "collector_version": "1.0.0",
        "provider": "sec",
        "provider_document_id": "amd-2025-10k",
        "capture_ready": True,
        "capture_provenance": "indexed_location_manifest",
        "prompt_injection_status": "not_detected",
    }
    candidate.update(changes)
    return candidate


ANNUAL = _candidate(FILING_BYTES)
QUARTERLY = _candidate(
    QUARTERLY_BYTES, title="AMD 2025 Q3 report", document_kind="quarterly_report",
    period_end="2025-09-28", form_type="10-Q", provider_document_id="amd-2025-10q",
    published_date="2025-10-28",
)


def _identity_reply(scenario: dict) -> dict:
    if scenario.get("identity") == "ambiguous":
        other = dict(
            IDENTITY, canonical_name="Advanced Micro Devices Holdings, Inc.",
            ticker="AMDH", security_id="AMDH", matched_value="AMDB",
            source_record_id="urn:company-wiki:security:US:AMDH",
        )
        return {
            "schema_version": "1.0", "status": "ambiguous",
            "reason": "multiple_verified_exact_identities", "resolved": None,
            "candidates": [IDENTITY, other],
        }
    return {
        "schema_version": "1.0", "status": "resolved", "reason": "exact ticker",
        "resolved": IDENTITY,
    }


def _query_reply(scenario: dict) -> dict:
    mode = scenario.get("query", "found")
    if mode == "not_found":
        return {
            "schema_version": "2.0", "status": "not_found", "reason": "no_local_match",
            "request_id": REQUEST_ID, "matches": [], "candidates": [],
        }
    candidate = QUARTERLY if mode == "found_quarterly" else ANNUAL
    return {
        "schema_version": "2.0", "status": "found", "reason": "one_local_match",
        "request_id": REQUEST_ID, "matches": [candidate["source_ref"]],
        "candidates": [candidate],
    }


def _ensure_reply(scenario: dict, state: dict) -> dict:
    outcome = scenario.get("ensure", "reused_existing")
    candidate = ANNUAL
    events = 0
    if outcome == "downloaded_new":
        # One explicit missing source: the producer downloads exactly once.
        state["downloads"] = state.get("downloads", 0) + 1
        state["has_quarterly"] = True
        candidate, events = QUARTERLY, 1
    return {
        "operation_schema_version": "1.0", "operation": "ensure", "status": "completed",
        "request_id": REQUEST_ID, "outcome": outcome, "download_events": events,
        "policy_hash": POLICY_HASH, "source_ref": candidate["source_ref"],
        "candidate": candidate,
    }


def _prepare_reply(scenario: dict) -> tuple[dict, int]:
    mode = scenario.get("local_prepare", "ready")
    if mode == "blocked":
        return {
            "schema_version": "local-source-prepare/1", "status": "blocked",
            "reason": "local_metadata_gap", "source_ref": None, "blocks_download": True,
            "operations": [], "diagnostics": [], "download_events": 0,
        }, 0
    if mode == "budget_exceeded":
        return {
            "schema_version": "local-source-prepare/1", "status": "unavailable",
            "reason": "budget_exceeded", "source_ref": None, "blocks_download": True,
            "operations": [
                {"status": "recorded", "assertion_id": "assertion-fixture",
                 "restore_audit_id": None},
            ],
            "diagnostics": [
                {"document_id": ANNUAL["document_id"], "reason": "local_original_missing",
                 "status": "unavailable"},
            ],
            "download_events": 0,
        }, 1
    return {
        "schema_version": "local-source-prepare/1", "status": "ready",
        "reason": "verified_local_original", "source_ref": ANNUAL["source_ref"],
        "blocks_download": False, "operations": [], "diagnostics": [],
        "download_events": 0,
    }, 0


def _transcript_import(stdin: dict) -> dict:
    fetched = stdin.get("transcript_result") if isinstance(stdin, dict) else None
    if not isinstance(fetched, dict):
        return {"schema_version": "company-wiki-transcript-import-response/3",
                "status": "rejected"}
    digest = fetched["provider_payload_sha256"]
    ref = {
        "schema_version": "2.0",
        "document_id": "urn:company-wiki:document:sha256:" + digest,
        "source_id": "urn:company-wiki:source:sha256:" + digest,
        "content_sha256": digest,
        "byte_size": int(fetched["content_bytes"]),
        "mime_type": "application/json",
    }
    return {
        "schema_version": "company-wiki-transcript-import-response/3",
        "status": "imported", "canonical_status": "imported_new",
        "source_id": ref["source_id"], "content_sha256": ref["content_sha256"],
        "provider_payload_sha256": ref["content_sha256"], "source_ref": ref,
    }


def _argument(arguments: list[str], flag: str) -> str:
    try:
        return arguments[arguments.index(flag) + 1]
    except (ValueError, IndexError):
        return ""


def _emit(payload: dict, code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.write("\n")
    return code


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    root, operation, arguments = Path(argv[0]), argv[1], argv[2:]
    scenario = json.loads((root / "scenario.json").read_text(encoding="utf-8"))
    state_path = root / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
    raw = b""
    if operation in {"query", "local_prepare", "transcript_import"}:
        raw = sys.stdin.buffer.read()
    try:
        stdin = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeError, ValueError):
        stdin = {"_invalid": True}
    subcommand = next(
        (item for item in arguments if item in {"identify", "ensure", "resolve", "close-gap"}),
        None,
    ) if operation == "catalog" else None
    with (root / "calls.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "operation": operation, "subcommand": subcommand, "argv": arguments,
            "stdin_sha256": hashlib.sha256(raw).hexdigest() if raw else None,
            "stdin": stdin,
        }, ensure_ascii=False, sort_keys=True) + "\n")

    faults = scenario.get("faults") or {}
    fault = faults.get(operation)
    if operation == "catalog" and subcommand:
        fault = fault or faults.get("catalog." + subcommand)
    if fault == "huge_output":
        # Exceeds the bounded reader's stdout cap while it is being read.
        sys.stdout.write(" " * (CAP + 1024 * 1024))
        sys.stdout.flush()
        return 0
    if fault == "truncated_json":
        sys.stdout.write('{"schema_version": "1.0", "status": "resol')
        sys.stdout.flush()
        return 0
    if fault == "hang":
        time.sleep(120)
        return 0

    if operation == "catalog":
        if subcommand == "identify":
            return _emit(_identity_reply(scenario))
        reply = _ensure_reply(scenario, state)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        return _emit(reply)

    if operation == "query":
        kind = stdin.get("document_kind") if isinstance(stdin, dict) else None
        if kind == "investor_call_transcript":
            return _emit({
                "schema_version": "2.0", "status": "not_found", "reason": "no_local_match",
                "request_id": REQUEST_ID, "matches": [], "candidates": [],
            })
        return _emit(_query_reply(scenario))

    if operation == "local_prepare":
        reply, code = _prepare_reply(scenario)
        return _emit(reply, code)

    if operation == "transcript_import":
        return _emit(_transcript_import(stdin))

    if operation == "open":
        # The verified open reproduces the exact original bytes; the receipt
        # rides stderr like the published reader CLI.
        sys.stdout.buffer.write(TRANSCRIPT_ORIGINAL)
        sys.stdout.buffer.flush()
        sys.stderr.write(json.dumps({
            "schema_version": "2.1", "status": "ok",
            "document_id": _argument(arguments, "--document-id"),
            "source_id": _argument(arguments, "--source-id"),
            "content_sha256": _argument(arguments, "--content-sha256"),
            "byte_size": len(TRANSCRIPT_ORIGINAL),
        }, ensure_ascii=False))
        sys.stderr.flush()
        return 0

    return _emit({"status": "fixture_error", "reason": "unsupported_operation",
                  "operation": operation}, 3)


if __name__ == "__main__":
    raise SystemExit(main())
