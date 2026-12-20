"""Prior acquisition selectors apply only after a real CWP catalog miss."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from e2e_support.cwp_runtime import isolated_environment
from e2e_support.isolated_wiki import IsolatedWiki
from filing_fetch.jobs.fetch_filing import FilingFetchError, resolve_filing
from filing_fetch.transport.ff_process_transport import ChildFailed
from filing_fetch.adapters import transport


pytestmark = pytest.mark.e2e_offline
LIMITS = {"max_bytes": 8192, "timeout_seconds": 120, "max_cost_usd": "0"}
REQUEST = {
    "schema_version": "1.2", "company_query": "Apple", "market": "US",
    "document_kind": "annual_report", "mode": "exact", "fiscal_year": 2025,
    "as_of_date": "2026-07-31", "acquisition_limits": LIMITS,
}


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    wiki = IsolatedWiki(tmp_path_factory.mktemp("legacy-source"))
    original = wiki.seed_market("US")
    wiki.scan()
    return wiki, original


@pytest.fixture
def source(catalog, monkeypatch):
    wiki, original = catalog
    for key, value in isolated_environment(wiki.root, wiki.src).items():
        monkeypatch.setenv(key, value)
    return wiki, original


@pytest.mark.parametrize("pathless", [False, True])
@pytest.mark.parametrize("version", ["1.1", "1.2"])
def test_existing_original_precedes_legacy_download_scope(source, pathless, version):
    wiki, original = source
    before = original.read_bytes()
    expected = hashlib.sha256(before).hexdigest()
    request = dict(REQUEST, schema_version=version)
    if version == "1.1":
        request.pop("mode")
    request["authorization"] = {"snapshot": "expired", "provider": "archived", "max_bytes": "retired"}
    stats = {"calls": 0, "downloads": 0}
    result = resolve_filing(request=request, company_wiki_root=wiki.root, allow_download=True,
                            source_ref_v2=pathless, stats=stats)
    assert (result.get("source_ref") or result)["content_sha256"] == expected
    assert stats == {"calls": 2, "downloads": 0}
    assert original.read_bytes() == before


@pytest.mark.parametrize("pathless", [False, True])
@pytest.mark.parametrize("bounded_target", [False, True])
def test_legacy_missing_original_sends_both_effective_caps(source, monkeypatch, pathless, bounded_target):
    wiki, _ = source
    scope = {"max_bytes": 512}
    request = dict(REQUEST, fiscal_year=2022, authorization=scope)
    if bounded_target:
        request["provider"] = "sec"
        scope.update(provider="SEC", allowed_accessions=["2022-specific"], max_items=1)
    native = transport.run_catalog_request
    observed = []

    class CapturedAcquisition(Exception):
        pass

    def inspect(**kwargs):
        command = kwargs["command"]
        if "--allow-download" not in command:
            return native(**kwargs)
        budget = int(command[command.index("--max-download-bytes") + 1])
        binding = None
        if "--binding-file" in command:
            binding_path = Path(command[command.index("--binding-file") + 1])
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
        observed.append((budget, binding))
        raise CapturedAcquisition

    monkeypatch.setattr(transport, "run_catalog_request", inspect)
    with pytest.raises(CapturedAcquisition):
        resolve_filing(request=request, company_wiki_root=wiki.root, allow_download=True,
                       source_ref_v2=pathless)
    [(budget, binding)] = observed
    if bounded_target:
        assert binding["provider"].lower() == "sec"
        assert binding["allowed_accessions"] == ["2022-specific"]
        assert binding["max_items"] == 1
        assert min(budget, binding["max_bytes"]) == 512
    else:
        assert binding is None and budget == 512


@pytest.mark.parametrize("pathless", [False, True])
def test_scoped_latest_uses_one_provider_operation_without_reusing_last_year(source, monkeypatch, pathless):
    wiki, _ = source
    request = dict(REQUEST, mode="latest_as_of", authorization={
        "provider": "sec", "allowed_accessions": ["next-report"], "max_bytes": 512,
    })
    request.pop("fiscal_year")
    native = transport.run_catalog_request
    seen = []

    plan = {"schema_version": "1.0", "gap_hash": "a" * 64, "request_id": "unconfirmed-latest"}

    def record(**kwargs):
        seen.append(kwargs["action"])
        if kwargs["action"] == "identify":
            return native(**kwargs)
        command = kwargs["command"]
        assert "--allow-download" in command
        assert "--provider" not in command
        binding_path = Path(command[command.index("--binding-file") + 1])
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
        assert binding["provider"] == "sec" and binding["allowed_accessions"] == ["next-report"]
        if pathless:
            return {"operation_schema_version": "1.0", "operation": "ensure", "status": "gap",
                    "request_id": plan["request_id"], "outcome": "gap", "download_events": 0,
                    "gap_plan": plan}
        return {"schema_version": "1.0", "status": "gap", "acquisition": {"gap_plan": plan}}

    monkeypatch.setattr(transport, "run_catalog_request", record)
    result = resolve_filing(request=request, company_wiki_root=wiki.root, allow_download=True,
                            source_ref_v2=pathless)
    assert result["status"] == "gap" and result["gap_plan"] == plan
    assert seen == ["identify", "ensure"]


@pytest.mark.parametrize("pathless", [False, True])
def test_latest_result_matches_the_live_owner_and_never_promotes_a_nested_old_filing(
    source, monkeypatch, capsys, pathless,
):
    wiki, original = source
    previous_sha = hashlib.sha256(original.read_bytes()).hexdigest()
    request = dict(REQUEST, mode="latest_as_of", as_of_date="2030-12-31", authorization={
        "provider": "sec", "allowed_accessions": ["absent-latest"], "max_bytes": 512,
    })
    request.pop("fiscal_year")
    run = transport._run_bounded_json
    owner_replies = []

    def observe(command, **kwargs):
        if "ensure" not in command:
            return run(command, **kwargs)
        binding = json.loads(Path(command[command.index("--binding-file") + 1]).read_text(encoding="utf-8"))
        assert binding["provider"] == "sec" and binding["allowed_accessions"] == ["absent-latest"]
        assert min(int(command[command.index("--max-download-bytes") + 1]), binding["max_bytes"]) == 512
        assert command[command.index("--max-download-cost-usd") + 1] == "0"
        try:
            reply = run(command, **kwargs)
        except ChildFailed as error:
            owner_replies.append(json.loads(error.stdout))
            raise
        owner_replies.append(json.loads(reply[0]))
        return reply

    monkeypatch.setattr(transport, "_run_bounded_json", observe)
    stats = {"calls": 0, "downloads": 0}
    try:
        result = resolve_filing(request=request, company_wiki_root=wiki.root, allow_download=True,
                                source_ref_v2=pathless, stats=stats)
    except FilingFetchError as error:
        result = error
    [owner] = owner_replies
    acquisition = owner.get("acquisition") or {}
    local = owner.get("local_preparation") or acquisition.get("local_preparation") or {}
    usage = owner.get("acquisition_observation") or {}
    observed = {"format": "SourceRef" if pathless else "legacy", "owner": owner["status"],
                "owner_reason": acquisition.get("reason") or owner.get("reason"),
                "public": result.code if isinstance(result, FilingFetchError) else result.get("status", "filing"),
                "downloads": stats["downloads"], "provider_started": usage.get("provider_started"),
                "entity_body_bytes": usage.get("entity_body_bytes"), "cost_usd": usage.get("cost_usd")}
    with capsys.disabled():
        print("FF latest owner observation " + json.dumps(observed, sort_keys=True))
    assert stats["calls"] == 2 and hashlib.sha256(original.read_bytes()).hexdigest() == previous_sha
    if usage.get("entity_body_bytes") is not None:
        assert 0 <= usage["entity_body_bytes"] <= 512
    if usage.get("cost_usd") is not None:
        assert Decimal(usage["cost_usd"]) == 0

    if isinstance(result, FilingFetchError):
        assert local.get("blocks_download") is True and local.get("status") == "blocked", observed
        assert result.code == "source_blocked" and result.local_preparation_observation["reason"] == local["reason"]
        assert stats["downloads"] == 0
    elif result.get("status") == "gap":
        plan = owner.get("gap_plan") or acquisition.get("gap_plan")
        assert owner["status"] == "gap" and plan["gap_hash"] and result["gap_plan"] == plan, observed
        assert "source_ref" not in result and "content_sha256" not in result and stats["downloads"] == 0
    else:
        candidate = owner.get("candidate") if pathless else owner["resolution"]["matches"][0]
        selected = result.get("source_ref") or result
        assert candidate["provider"] == "sec" and candidate["provider_document_id"] == "absent-latest", observed
        owner_ref = owner["source_ref"] if pathless else candidate
        assert selected["document_id"] == owner_ref["document_id"]
        assert selected["content_sha256"] == owner_ref["content_sha256"] != previous_sha
        assert stats["downloads"] <= 1
