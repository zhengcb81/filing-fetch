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


def test_filing_domain_and_catalog_workflow_import_without_runtime(tmp_path):
    import json
    from pathlib import Path
    import subprocess
    import sys
    from textwrap import dedent

    script = Path(__file__).resolve().parents[1] / "scripts"
    code = dedent("""
        import json
        import sys

        class BlockRuntime:
            def find_spec(self, fullname, path=None, target=None):
                if fullname in denied or any(fullname.startswith(item + ".") for item in denied):
                    raise ImportError("owner boundary reached " + fullname)

        denied = (
            "filing_fetch.adapters", "filing_fetch.cli", "filing_fetch.composition",
            "fetch_filing", "ff_configuration", "ff_process_transport", "ff_job_store",
            "transcript_tool_transport", "sqlite3", "requests", "urllib.request", "httpx",
        )
        sys.path.insert(0, sys.argv[1])
        sys.meta_path.insert(0, BlockRuntime())
        assert not any(name in sys.modules for name in denied)

        from filing_fetch import FilingFetchError
        from filing_fetch.domain.deadlines import filing_operation_deadline
        from filing_fetch.usecases.catalog_port import CatalogPort
        from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

        class ReadPort:
            def identify(self, request, *, deadline, stats):
                assert request["company_query"] == "AMD"
                return json.loads(sys.argv[2])

            def source_query(self, *, normalized_request, deadline, stats):
                assert normalized_request["security_id"] == "AMD"
                raise FilingFetchError("empty offline catalog", code="not_found")

        request = {
            "schema_version": "2.0", "company_query": "AMD", "market": "US",
            "document_kind": "annual_report", "fiscal_year": 2025, "fiscal_period": "FY",
            "mode": "exact", "filing_intent": "reuse_only", "as_of_date": "2026-11-10",
        }
        deadline = filing_operation_deadline(request, timeout_seconds=20)
        execution = prepare_filing_execution(
            request, deadline=deadline, source_ref_v2=True, catalog_only=True,
        )
        try:
            resolve_filing_with_catalog(request=request, port=ReadPort(), execution=execution, stats={})
        except FilingFetchError as error:
            assert error.code == "not_found"
        else:
            raise AssertionError("the use case did not reach the read port")
        assert CatalogPort.__module__ == "filing_fetch.usecases.catalog_port"
        assert not any(name in sys.modules for name in denied)
    """)
    process = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(script),
         json.dumps(test_fetch_filing.FilingFetchTests._identity_response())],
        cwd=tmp_path, capture_output=True, check=False, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.returncode == 0, process.stderr


def test_package_keeps_the_published_python_model_and_cli_symbols():
    import fetch_filing
    import filing_fetch
    from filing_fetch.adapters.catalog import WikiCatalogAdapter
    from filing_fetch.usecases.catalog_port import CatalogPort

    names = (
        "DEFAULT_COMPANY_WIKI_CONFIG", "SKILL_ROOT", "RequestContext", "resolve_filing",
        "complete_filing_v2", "identify_company", "load_company_wiki_root",
        "load_connection_root", "main", "filing_operation_deadline",
        "CATALOG_LOCKED_BACKOFF_SECONDS", "CATALOG_LOCKED_BACKOFF_MAX_SECONDS",
        "CATALOG_LOCKED_BACKOFF_MULTIPLIER", "CATALOG_LOCKED_BACKOFF_JITTER",
    )
    for name in names:
        assert name in filing_fetch.__all__ and name in dir(filing_fetch)
        assert getattr(filing_fetch, name) is getattr(fetch_filing, name)
    assert filing_fetch.CatalogPort is CatalogPort
    assert filing_fetch.WikiCatalogAdapter is WikiCatalogAdapter
    with pytest.raises(AttributeError, match="unpublished_storage"):
        getattr(filing_fetch, "unpublished_storage")



def test_exact_local_prepare_uses_the_same_semantic_scope_as_source_query():
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

    steps = []

    class DetachedCatalog:
        def identify(self, request, *, deadline, stats):
            assert request["company_query"] == "AMD"
            return test_fetch_filing.FilingFetchTests._identity_response()

        def source_query(self, normalized_request, *, deadline, stats):
            steps.append(("query", normalized_request.copy(), deadline))
            raise FilingFetchError("indexed source not found", code="not_found")

        def prepare_local_source(self, source_request, *, deadline, stats):
            steps.append(("prepare", source_request.copy(), deadline))
            source_request["market"] = "CN"

    request = {
        "schema_version": "2.0", "company_query": "AMD", "market": "US",
        "document_kind": "annual_report", "fiscal_year": 2025, "fiscal_period": "FY",
        "mode": "exact", "filing_intent": "reuse_only", "as_of_date": "2026-11-10",
    }
    execution = prepare_filing_execution(request, source_ref_v2=True)
    with pytest.raises(FilingFetchError) as caught:
        resolve_filing_with_catalog(
            request=request, port=DetachedCatalog(), execution=execution,
            stats={"calls": 0, "downloads": 0},
        )
    assert caught.value.code == "not_found"
    assert [name for name, _, _ in steps] == ["query", "prepare", "query"]
    assert {deadline for _, _, deadline in steps} == {execution.deadline}
    first, prepared, last = (scope for _, scope, _ in steps)
    assert first == prepared == last
    assert first["schema_version"] == "2.0" and first["security_id"] == "AMD"
    assert "allow_download" not in first
