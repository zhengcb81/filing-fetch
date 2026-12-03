"""Prior acquisition selectors apply only after a real CWP catalog miss."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from e2e_support.cwp_runtime import isolated_environment
from e2e_support.isolated_wiki import IsolatedWiki
from fetch_filing import FilingFetchError, resolve_filing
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
def test_latest_owner_refusal_with_nested_local_match_cannot_return_stale_filing(source, pathless):
    wiki, original = source
    request = dict(REQUEST, mode="latest_as_of", as_of_date="2030-12-31", authorization={
        "provider": "sec", "allowed_accessions": ["absent-latest"], "max_bytes": 512,
    })
    request.pop("fiscal_year")
    with pytest.raises(FilingFetchError) as caught:
        resolve_filing(request=request, company_wiki_root=wiki.root, allow_download=True,
                       source_ref_v2=pathless)
    assert caught.value.code == "source_blocked"
    assert caught.value.acquisition_observation["provider_started"] is False
    assert caught.value.local_preparation_observation["reason"] == "local_metadata_incomplete"
    assert original.is_file()
