"""A restored paid read cannot start a new owner ledger under an old request ID."""

from datetime import datetime, timedelta, timezone
import json
import sys

import pytest

from filing_fetch.refresh.ff_refresh_contracts import Deployment
from filing_fetch.refresh.ff_refresh_owners import OwnerPorts
from filing_fetch.refresh.ff_refresh_policy import validate_settings
from filing_fetch.refresh.ff_refresh_runner import run_tick
from filing_fetch.refresh.ff_refresh_store import RefreshStore
from test_scheduled_refresh import configure_body


OWNER = r"""
import json
from pathlib import Path
import sys

command = sys.argv[1]
request = json.load(sys.stdin)
if command == "resume":
    assert set(request) == {"schema_version", "request"}
    assert request["schema_version"] == "cwp-incremental-read-resume-request/1"
    request = request["request"]
namespace = Path("configured-ledger").read_text(encoding="ascii").strip()
ledger = Path(namespace)
ledger.mkdir(exist_ok=True)
with (ledger / "calls.log").open("a", encoding="ascii") as log:
    log.write(command + "\n")

def refuse(code):
    print(json.dumps({"schema_version": "cwp-incremental-error/1", "error": {"code": code}}))
    raise SystemExit(2)

if command == "discover":
    identity = request["identity"]
    ref = {"schema_version": "2.0", "document_id": "source", "source_id": "bytes",
           "content_sha256": "a" * 64, "byte_size": 30, "mime_type": "application/pdf"}
    candidate = {"provider": "fixture", "provider_document_id": "acc",
                 "source_market": identity["market"], "document_kind": "annual_report",
                 "published_at": request["as_of_date"], "source_ref": ref}
    candidates = [candidate]
    if namespace == "foreign" and Path("fresh").exists():
        candidates.append({**candidate, "provider_document_id": "another",
                           "source_ref": {**ref, "document_id": "fresh", "source_id": "new",
                                          "content_sha256": "b" * 64}})
    print(json.dumps({"schema_version": "cwp-incremental-discovery/1",
                      "request_id": request["request_id"], "coverage": "complete", "next_cursor": None,
                      "scope": {"identity": identity, "source_market": identity["market"]},
                      "usage": {"http_requests": 0, "response_bytes": 0}, "candidates": candidates}))
    raise SystemExit(0)

receipt = ledger / (request["run_id"] + ".json")
if command == "status":
    if Path("hide-status").exists() or not receipt.exists():
        refuse("reading_run_not_found")
    print(receipt.read_text(encoding="ascii"))
    raise SystemExit(0)

frozen_request = ledger / (request["run_id"] + ".request.json")
if command == "resume":
    if not receipt.exists():
        # A known zero for this refused RPC cannot settle the older paid attempt.
        print(json.dumps({"schema_version": "cwp-incremental-read/1", "run_id": request["run_id"],
                          "reading_level": request["reading_level"], "items": [],
                          "usage": {"cost_state": "known", "cost_usd": "0"}, "resume_status": "not_found"}))
    else:
        assert json.loads(frozen_request.read_text(encoding="ascii")) == request
        print(json.dumps({**json.loads(receipt.read_text(encoding="ascii")), "resume_status": "resumed"}))
    raise SystemExit(0)

assert command == "read"
if not receipt.exists():
    frozen_request.write_text(json.dumps(request), encoding="ascii")
    with (ledger / "simulated-payments.log").open("a", encoding="ascii") as costs:
        costs.write(request["run_id"] + "\n")
    receipt.write_text(json.dumps({"schema_version": "cwp-incremental-read/1", "run_id": request["run_id"],
                                   "reading_level": request["reading_level"],
                                   "items": [{"state": "summarized", "source_ref": ref, "result_ref": "persisted"}
                                             for ref in request["sources"]],
                                   "usage": {"cost_state": "known", "cost_usd": "0.001", "model_requests": 1}}),
                       encoding="ascii")
    if namespace == "original":
        refuse("original_read_reply_lost")
print(receipt.read_text(encoding="ascii"))
"""


@pytest.mark.parametrize("with_resume,new_work", [(False, False), (True, False), (True, True)])
def test_repointed_catalog_does_not_redispatch_frozen_paid_read(tmp_path, with_resume, new_work):
    owner_path = tmp_path / "producer.py"
    owner_path.write_text(OWNER, encoding="utf-8")
    connection = tmp_path / "connection.json"
    commands = {operation: [sys.executable, "-B", str(owner_path), command]
                for operation, command in (("incremental_discover", "discover"),
                                           ("incremental_read", "read"), ("incremental_read_status", "status"))}
    if with_resume:
        commands["incremental_read_resume"] = [sys.executable, "-B", str(owner_path), "resume"]
    connection.write_text(json.dumps({"schema_version": "1.0", "connection": {
        "cwd": str(tmp_path), "commands": commands,
    }}), encoding="utf-8")
    exported = tmp_path / "rosters.json"
    exported.write_text(json.dumps({"rosters": {"one": {"snapshot_id": "stable", "items": [{
        "entity_id": "one", "listing_id": "a", "market": "US", "ticker": "SYNTHETIC",
    }]}}}), encoding="utf-8")
    options = Deployment(pinned_rosters=exported, reading_documents=1)
    store = RefreshStore(tmp_path / "jobs")
    settings = validate_settings(configure_body(
        roster={"mode": "pinned", "roster_ref": "one"},
        reading_level="summary", backlog_enabled=False, transcripts_enabled=False,
    )["settings"])
    store.configure(settings, None)
    route = tmp_path / "configured-ledger"
    route.write_text("original", encoding="ascii")
    hidden = tmp_path / "hide-status"
    hidden.touch()
    time = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)

    def tick(day):
        ports = OwnerPorts(connection, store.root.parent, options)
        run_tick(store, ports, options, now=time + timedelta(days=day), resume_read=ports.resume_read)

    tick(0)
    original = (tmp_path / "original" / "simulated-payments.log").read_text(encoding="ascii").splitlines()
    assert len(original) == 1
    first = store.load()["last_run"]
    assert first["counts"]["pending"] == 1

    # Keep the FF config, command and cwd identical. The callee's owner ledger itself changes.
    route.write_text("foreign", encoding="ascii")
    hidden.unlink()
    if new_work:
        (tmp_path / "fresh").touch()
    tick(1)
    events = ["discover", "status"]
    if with_resume:
        events.append("resume")
    foreign_spend = tmp_path / "foreign" / "simulated-payments.log"
    if new_work:
        events.append("read")
        current_run, = foreign_spend.read_text(encoding="ascii").splitlines()
        assert current_run != original[0]
    else:
        assert not foreign_spend.exists()
    assert (tmp_path / "foreign" / "calls.log").read_text(encoding="ascii").splitlines() == events
    middle = store.load()["last_run"]
    assert middle["usage"]["reading_runs"][original[0]] == {"cost_state": "unknown"}
    assert middle["usage"]["owner_cost_unknown"] == 1
    assert middle["counts"]["pending"] == 1
    assert store.receipt(first["run_id"]) == first

    route.write_text("original", encoding="ascii")
    if with_resume:
        hidden.touch()  # force the explicitly guarded path on the correct owner
    tick(2)
    assert (tmp_path / "original" / "simulated-payments.log").read_text(encoding="ascii").splitlines() == original
    recovered = store.load()["last_run"]
    assert recovered["counts"]["summarized"] == 1
    assert recovered["usage"]["reading_runs"][original[0]] == {
        "cost_state": "known", "cost_usd": "0.001", "model_requests": 1,
    }
