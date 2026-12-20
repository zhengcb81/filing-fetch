"""FF public job E2E over exact G08 CWP and ET sources, entirely offline."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from e2e_support.cwp_runtime import run_quiet
from test_du11_transcript_reuse_support import AS_OF, ENTITY, OwnedWiki

pytestmark = pytest.mark.e2e_offline
FF_ROOT = Path(__file__).resolve().parents[1]
CWP_COMMIT = "3fb806908e03b9a52e852d26ce8f181f5189314c"
# FF-G03 stops sending the retired download approval, so the producer under test
# must be the ET main that made that field optional (ET-G01/G02, 138c394d).
ET_COMMIT = "138c394d576fc2c52576fcd0a79a752aad2ea4ea"
ROWS = [
    {"symbol": "MSFT", "year": 2026, "quarter": 3, "date": "2026-07-20T17:00:00Z",
     "content": edition + " management outlook commentary.\nAnalyst: How should we model the new recurring service?"}
    for edition in ("Initial", "Revised")
]
RAW = json.dumps(ROWS, ensure_ascii=False, separators=(",", ":")).encode()
KEY_MATERIAL = ["MSFT", 2026, 3, "2026-07-20T17:00:00+00:00",
                hashlib.sha256(ROWS[1]["content"].encode()).hexdigest()]
RECORD_KEY = "fmp-record/1:" + hashlib.sha256(json.dumps(KEY_MATERIAL, separators=(",", ":")).encode()).hexdigest()

# A process-bound offline HTTP seam. All request validation, FMP member
# selection and source wire are produced by the real ET implementation.
ET_SCRIPT = """import json
import os
from pathlib import Path
import sys

repo = Path(os.environ["FF_G08_ET_SOURCE"])
sys.path[:0] = [str(repo / "src"), str(repo)]
from tests.test_transcript_api import FMP_URL, FakeResponse, FakeSession, fetch_transcript

request = json.load(sys.stdin)
raw = Path(os.environ["FF_G08_RAW"]).read_bytes()
session = FakeSession({FMP_URL: FakeResponse(FMP_URL, raw, content_type="application/json")})
reply = fetch_transcript(request, session_factory=lambda: session, include_source_payload=True,
                         fmp_api_key=os.environ.get("FMP_API_KEY"))
with Path(os.environ["FF_G08_CALLS"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"request": request, "requests_used": len(session.calls)}) + "\\n")
if os.environ.get("FF_G08_DROP_REPLY") == "1":
    sys.exit(1)
print(json.dumps(reply, ensure_ascii=False))
print(json.dumps({"schema_version": "earnings-retrieval-usage/1", "request_id": request["request_id"],
                  "usage_complete": True, "usage": {"requests_used": len(session.calls),
                  "response_bytes_used": len(raw)}}), file=sys.stderr)
"""


@pytest.fixture(scope="module")
def owner_sources(tmp_path_factory):
    roots = [os.environ.get("FF_G08_CWP_SOURCE"), os.environ.get("FF_G08_ET_SOURCE")]
    if not all(roots):
        raise ValueError("FF G08 native tests require FF_G08_CWP_SOURCE and FF_G08_ET_SOURCE")
    cwp, et = (Path(root).resolve(strict=True) for root in roots)
    for repo, version in ((cwp, CWP_COMMIT), (et, ET_COMMIT)):
        proof = run_quiet(["git", "rev-parse", "HEAD"], cwd=repo, timeout=20)
        assert proof.stdout.decode().strip() == version, repo
    archive = tmp_path_factory.mktemp("g08-archive") / "cwp.tar"
    try:
        made = run_quiet(["git", "archive", "--format=tar", "-o", str(archive), CWP_COMMIT,
                          "src", "pyproject.toml"], cwd=cwp, timeout=45)
        assert made.returncode == 0, made.stderr
        yield archive, et
    finally:
        if archive.exists():
            archive.unlink()
        archive.parent.rmdir()


@pytest.fixture
def deployed(owner_sources):
    archive, et = owner_sources
    wiki = OwnedWiki(archive, label="g08").build()
    try:
        data = wiki.root / "runtime" / "offline.json"
        data.write_bytes(RAW)
        tool = wiki.root / "runtime" / "selected_et.py"
        tool.write_text(ET_SCRIPT, encoding="utf-8")
        wiki.seed_filing("msft_fy2025_10k.htm", b"<html>synthetic 10-K</html>")
        wiki.run_scan()
        wiki.checkpoint()
        cwd = wiki.root / "src"
        prefix = [sys.executable, "-E", "-B", "-X", "utf8", "-m", "company_wiki.source_catalog."]
        def port(module, config=True):
            root_args = ["--config", str(wiki.root / "config" / "source_catalog.yaml")] if config else [
                "--wiki-root", str(wiki.root)]
            return [*prefix[:-1], prefix[-1] + module, *root_args]
        config = wiki.root / "runtime" / "selected_deployment.json"
        config.write_text(json.dumps({
            "schema_version": "1.0", "connection": {"cwd": str(cwd), "commands": {
                "catalog": port("cli"), "query": port("source_query_cli"),
                "open": port("source_reader_cli"),
                "transcript_view_read": port("transcript_import_cli", False),
                "transcript_view_import": [*port("transcript_import_cli", False), "--selected-view"],
            }},
            "earnings_transcripts_selected_tool": str(tool),
            "fmp_api_key_file": str(wiki.key_file()),
        }), encoding="utf-8")
        yield wiki, config, wiki._env({"FF_G08_RAW": str(data), "FF_G08_ET_SOURCE": str(et),
                                      "FF_G08_CALLS": str(wiki.call_log())})
    finally:
        try:
            receipt = wiki.restore_receipt()
            assert all(not receipt[key] for key in ("changed_since_checkpoint", "frozen_source_changed",
                                                      "removed_since_checkpoint", "restore_entry_changed")), receipt
            added = receipt["unexpected_added"]
            if added:
                raw, = [wiki.root / name for name in added if not name.endswith(".source.json")]
                assert raw.read_bytes() == RAW
                assert set(added) == {raw.relative_to(wiki.root).as_posix(),
                                      raw.relative_to(wiki.root).as_posix() + ".source.json"}
        finally:
            wiki.cleanup()


def job(wiki, env, *arguments, value=None):
    command = [sys.executable, "-B", "-X", "utf8", str(FF_ROOT / "scripts" / "ff_job.py"),
               "--jobs-dir", str(wiki.root / "runtime" / "jobs"), *arguments]
    process = run_quiet(command, cwd=wiki.root, env=env, timeout=85,
                        input=json.dumps(value).encode() if value is not None else None)
    assert process.stdout, process.stderr
    return process.returncode, json.loads(process.stdout)


def submission(intent, view, key, *, max_cost_usd: str = "0.00"):
    return {
        "schema_version": "ff-job/1", "command_id": key, "kind": "transcript.acquire",
        "idempotency_key": key, "request": {
            "schema_version": "ff-transcript-request/1",
            "identity": {"entity_id": ENTITY, "listing_id": "US:MSFT", "market": "US",
                         "ticker": "MSFT", "exchange": "NASDAQ"},
            "fiscal_year": 2026, "fiscal_quarter": 3, "as_of_date": AS_OF,
            "provider": "fmp", "intent": intent, "transcript_view": view,
            **({"acquisition_limits": {"max_bytes": 40_000, "timeout_seconds": 15, "max_cost_usd": max_cost_usd}}
               if intent == "fetch_if_missing" else {}),
        },
    }


def submit_and_run(wiki, config, env, value):
    code, submitted = job(wiki, env, "submit", value=value)
    assert code == 0, submitted
    owner_id = submitted["job"]["owner_job_id"]
    code, output = job(wiki, env, "run", "--owner-job-id", owner_id, "--config", str(config), "--timeout-seconds", "60")
    assert code == 0, output
    return output["job"]


def test_exact_cwp_et_acquire_once_then_lookup_after_fresh_ff_process(deployed):
    wiki, config, env = deployed
    paid = submit_and_run(wiki, config, env, submission("fetch_if_missing", {"record_key": RECORD_KEY}, "g08-paid"))
    assert paid["status"] == "succeeded", paid
    assert len(wiki.restore_receipt()["unexpected_added"]) == 2
    saved = paid["result"]
    assert saved["status"] == "downloaded"
    assert saved["selected_view"]["record_pointer"] == "/1/content"
    assert saved["as_of_cutoff_verified"] is False
    assert saved["provider_requests"] == 1
    assert saved["provider_response_bytes"] == len(RAW)
    assert saved["source_ref"]["content_sha256"] == hashlib.sha256(RAW).hexdigest()
    calls_before = wiki.call_log().read_bytes()
    dispatch, = [json.loads(line) for line in calls_before.splitlines()]
    assert dispatch["request"]["fmp_record_selection"] == {"key": RECORD_KEY}
    assert dispatch["request"]["max_response_bytes"] == 40_000
    assert dispatch["request"]["max_cost_usd"] == "0.00"
    assert dispatch["requests_used"] == 1

    code, owner = job(wiki, env, "get_status", "--owner-job-id", paid["owner_job_id"])
    assert code == 0
    assert owner["job"]["result"]["selected_view"] == saved["selected_view"]
    cold_request = submission("reuse_only", {"projection_id": saved["selected_view"]["projection_id"]}, "g08-cold")
    cold_config = config.with_name("cold_deployment.json")
    ports = json.loads(config.read_bytes())
    ports.pop("earnings_transcripts_selected_tool")
    ports.pop("fmp_api_key_file")
    cold_config.write_text(json.dumps(ports), encoding="utf-8")
    cold = submit_and_run(wiki, cold_config, env, cold_request)
    assert cold["status"] == "succeeded", cold["result"]
    assert cold["result"]["status"] == "reused"
    assert cold["result"]["provider_requests"] == 0
    assert cold["result"]["downloads"] == 0
    assert cold["result"]["source_ref"] == saved["source_ref"]
    assert cold["result"]["selected_view"] == saved["selected_view"]
    assert str(wiki.root) not in json.dumps(cold)
    assert "management outlook commentary" not in json.dumps(cold)

    repeated = submit_and_run(wiki, config, env,
                              submission("fetch_if_missing", {"record_key": RECORD_KEY}, "g08-repeat-key"))
    assert repeated["status"] == "succeeded", repeated["result"]
    assert repeated["result"]["selected_view"] == saved["selected_view"]
    assert repeated["result"]["provider_requests"] == 0

    cold_request["request"]["as_of_date"] = "2026-07-19"
    cold_request["command_id"] = "g08-before-call"
    cold_request["idempotency_key"] = "g08-before-call"
    too_early = submit_and_run(wiki, config, env, cold_request)
    assert too_early["status"] == "failed"
    assert too_early["result"]["provider_requests"] == 0
    assert wiki.call_log().read_bytes() == calls_before


def test_lost_paid_reply_does_not_enable_durable_retry(deployed):
    wiki, config, env = deployed
    env = {**env, "FF_G08_DROP_REPLY": "1"}
    paid = submit_and_run(wiki, config, env, submission(
        "fetch_if_missing", {"record_key": RECORD_KEY}, "g08-lost", max_cost_usd="0.01",
    ))
    assert paid["status"] == "unknown", paid
    assert paid["result"]["status"] == "provider_outcome_unknown"
    assert paid["result"]["provider_usage_complete"] is False
    assert paid["cost_state"] == "unknown"
    calls_before = wiki.call_log().read_bytes()
    assert len(calls_before.splitlines()) == 1
    code, refusal = job(wiki, env, "act", "--owner-job-id", paid["owner_job_id"], "--action", "retry",
                        "--idempotency-key", "g08-retry")
    assert code == 2, refusal
    assert wiki.restore_receipt()["unexpected_added"] == []
    assert wiki.call_log().read_bytes() == calls_before
