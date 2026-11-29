"""The filing use case accepts a semantic catalog with no host state."""

from __future__ import annotations

import pytest
import test_fetch_filing

from ff_errors import FilingFetchError


def test_catalog_only_use_case_works_without_transport_or_deployment():
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

    steps = []

    class DetachedCatalog:
        def identify(self, request, *, deadline, stats=None):
            steps.append(("identify", request["company_query"], deadline))
            stats["calls"] += 1
            return test_fetch_filing.FilingFetchTests._identity_response()

        def source_query(self, normalized_request, *, deadline, stats):
            steps.append(("query", normalized_request["security_id"], deadline))
            stats["calls"] += 1
            raise FilingFetchError("indexed source not found", code="not_found")

    request = {
        "schema_version": "2.0", "company_query": "AMD", "market": "US",
        "document_kind": "annual_report", "fiscal_year": 2025, "fiscal_period": "FY",
        "mode": "exact", "filing_intent": "reuse_only", "as_of_date": "2026-11-10",
    }
    execution = prepare_filing_execution(request, source_ref_v2=True, catalog_only=True)
    stats = {"calls": 0, "downloads": 0}
    with pytest.raises(FilingFetchError) as caught:
        resolve_filing_with_catalog(request=request, port=DetachedCatalog(), execution=execution, stats=stats)
    assert caught.value.code == "not_found"
    assert steps == [("identify", "AMD", execution.deadline), ("query", "AMD", execution.deadline)]
    assert stats == {"calls": 2, "downloads": 0}

def test_detached_catalog_acquisition_receives_one_semantic_request_and_honest_gap():
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

    calls = []
    limits = {"max_bytes": 1024, "timeout_seconds": 24, "max_cost_usd": "0.00"}

    class DetachedCatalog:
        def identify(self, request, *, deadline, stats):
            calls.append(("identify", request["company_query"], deadline))
            stats["calls"] += 1
            return test_fetch_filing.FilingFetchTests._identity_response()

        def ensure(self, normalized_request, *, deadline, allow_download, stats):
            assert allow_download is True
            assert normalized_request["security_id"] == "AMD"
            assert normalized_request["acquisition_limits"] == limits
            calls.append(("ensure", normalized_request["security_id"], deadline))
            stats["calls"] += 1
            return {
                "operation_schema_version": "1.0", "operation": "ensure", "status": "gap",
                "request_id": "offline-catalog-gap", "outcome": "gap", "download_events": 0,
                "gap_plan": {"schema_version": "1.0", "gap_hash": "a" * 64,
                             "request_id": "offline-catalog-gap"},
            }

    request = {
        "schema_version": "2.0", "company_query": "AMD", "market": "US",
        "document_kind": "annual_report", "fiscal_year": 2025, "fiscal_period": "FY",
        "mode": "exact", "filing_intent": "fetch_if_missing", "as_of_date": "2026-11-10",
        "acquisition_limits": limits,
    }
    execution = prepare_filing_execution(request, source_ref_v2=True)
    stats = {"calls": 0, "downloads": 0}
    result = resolve_filing_with_catalog(request=request, port=DetachedCatalog(), execution=execution, stats=stats)
    assert result["status"] == "gap" and result["gap_plan"]["request_id"] == "offline-catalog-gap"
    assert calls == [("identify", "AMD", execution.deadline), ("ensure", "AMD", execution.deadline)]
    assert stats == {"calls": 2, "downloads": 0}


def test_usecase_does_not_import_or_construct_the_host_catalog():
    import ast
    from pathlib import Path

    from filing_fetch.usecases import resolve

    tree = ast.parse(Path(resolve.__file__).read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add(node.module or "")
    assert not any(name.startswith((
        "filing_fetch.adapters", "filing_fetch.composition", "filing_fetch.cli",
        "ff_company_wiki_connection", "ff_configuration", "ff_process_transport",
    )) for name in imports)
    assert not {
        "catalog_command", "run_json_retry", "acquisition_arguments", "load_company_wiki_root",
    }.intersection(node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute))
