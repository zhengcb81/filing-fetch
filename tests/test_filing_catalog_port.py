"""The filing use case accepts a semantic catalog with no host state."""

from __future__ import annotations

import pytest
import test_fetch_filing

from filing_fetch.transport.ff_errors import FilingFetchError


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

    script = Path(__file__).resolve().parents[1] / "src"
    code = dedent("""
        import json
        import sys

        class BlockRuntime:
            def find_spec(self, fullname, path=None, target=None):
                if fullname in denied or any(fullname.startswith(item + ".") for item in denied):
                    raise ImportError("owner boundary reached " + fullname)

        denied = (
            "filing_fetch.adapters", "filing_fetch.cli", "filing_fetch.composition",
            "filing_fetch.jobs.fetch_filing", "filing_fetch.transport.ff_configuration",
            "filing_fetch.transport.ff_process_transport", "filing_fetch.jobs.ff_job_store",
            "filing_fetch.transcripts.transcript_tool_transport", "sqlite3", "requests",
            "urllib.request", "httpx",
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
    import filing_fetch.jobs.fetch_filing as fetch_filing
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

def test_short_filing_validates_and_routes_one_request_once(tmp_path, monkeypatch):
    from io import StringIO
    import json
    import sys

    import filing_fetch.jobs.fetch_filing as fetch_filing
    from filing_fetch import composition
    from filing_fetch.domain import filing_request
    from test_source_ref_v2_db_query import _identity, _query, _v2_request

    owner_validation = filing_request._validate_v2_request
    validated_queries = []
    commands = []

    def count_validations(request):
        validated_queries.append(request["company_query"])
        owner_validation(request)

    class LocalCatalog:
        def identify(self, request, *, deadline, stats):
            commands.append(("identify", deadline))
            stats["calls"] += 1
            return _identity()

        def source_query(self, normalized_request, *, deadline, stats):
            commands.append(("query", deadline))
            stats["calls"] += 1
            return _query()

    monkeypatch.setattr(filing_request, "_validate_v2_request", count_validations)
    monkeypatch.setattr(composition.catalog, "load_company_wiki_root", lambda **_: tmp_path)
    monkeypatch.setattr(composition, "WikiCatalogAdapter", lambda root: LocalCatalog())
    request = _v2_request(intent="reuse_only")
    request.pop("acquisition_limits")
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(request)))
    output = StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    exit_code = fetch_filing.main(["--jobs-dir", str(tmp_path / "jobs")])
    assert exit_code == 0, output.getvalue()
    result = json.loads(output.getvalue())
    assert result["status"] == "source_candidate" and result["calls"] == 2
    assert result["downloads"] == 0
    assert [route for route, _ in commands] == ["identify", "query"]
    assert commands[0][1] == commands[1][1]
    assert validated_queries == ["AMD"]

@pytest.mark.parametrize(
    "malformed",
    [
        None,
        {"outcome": []},
        {"outcome": "downloaded_new", "download_events": 1.0},
        {"status": "gap", "outcome": "gap", "download_events": 0.0},
    ],
)
def test_usecase_returns_typed_failure_for_unreadable_acquisition_reply(malformed):
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog
    from test_source_ref_v2_db_query import _identity, _operation_v2, _v2_request

    class MalformedCatalog:
        def identify(self, request, *, deadline, stats):
            stats["calls"] += 1
            return _identity()

        def ensure(self, normalized_request, *, deadline, allow_download, stats):
            stats["calls"] += 1
            if malformed is None:
                return None
            if malformed.get("status") == "gap":
                options = {**malformed, "gap_plan": {
                    "schema_version": "1.0", "gap_hash": "a" * 64,
                    "request_id": "urn:req:operation-v2",
                }}
                return {**_operation_v2(status="gap"), **options}
            return {**_operation_v2(), **malformed}

    request = _v2_request()
    execution = prepare_filing_execution(request, source_ref_v2=True)
    stats = {"calls": 0, "downloads": 0}
    with pytest.raises(FilingFetchError) as caught:
        resolve_filing_with_catalog(
            request=request, port=MalformedCatalog(), execution=execution, stats=stats,
        )
    assert caught.value.upstream_cause["code"] == "invalid_producer_schema"
    assert stats == {"calls": 2, "downloads": 0}


@pytest.mark.parametrize("pathless", [False, True])
def test_local_scope_refusal_preserves_ambiguity_without_acquisition(pathless):
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

    calls = []

    class AmbiguousCatalog:
        def identify(self, request, *, deadline, stats):
            return test_fetch_filing.FilingFetchTests._identity_response()

        def legacy_operation(self, action, normalized_request, *, deadline, stats, allow_download):
            calls.append(action)
            assert not allow_download
            return {"schema_version": "1.0", "status": "ambiguous", "reason": "multiple_local_matches"}

        def source_query(self, normalized_request, *, deadline, stats):
            calls.append("query")
            raise FilingFetchError("multiple_local_matches", code="ambiguous")

    request = {
        "schema_version": "1.2", "company_query": "AMD", "market": "US",
        "document_kind": "annual_report", "fiscal_year": 2025, "as_of_date": "2026-07-31",
        "authorization": {"max_bytes": 512},
    }
    execution = prepare_filing_execution(request, source_ref_v2=pathless, allow_download=True)
    with pytest.raises(FilingFetchError, match="multiple_local_matches"):
        resolve_filing_with_catalog(request=request, port=AmbiguousCatalog(), execution=execution,
                                    stats={"calls": 0, "downloads": 0})
    assert calls == (["query"] if pathless else ["resolve"])


@pytest.mark.parametrize("explicit_refusal", [False, True])
def test_legacy_missing_resolution_honors_optional_download_required(explicit_refusal):
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

    actions = []

    class OlderCatalog:
        def identify(self, request, *, deadline, stats):
            return test_fetch_filing.FilingFetchTests._identity_response()

        def legacy_operation(self, action, normalized_request, *, deadline, stats, allow_download):
            actions.append((action, allow_download))
            if action == "resolve":
                answer = {"schema_version": "1.0", "status": "missing", "reason": "source_missing"}
                if explicit_refusal:
                    answer["download_required"] = False
                return answer
            return {"schema_version": "1.0", "status": "gap", "acquisition": {"gap_plan": {}}}

    request = {
        "schema_version": "1.2", "company_query": "AMD", "market": "US",
        "document_kind": "annual_report", "fiscal_year": 2025, "as_of_date": "2026-07-31",
        "authorization": {"max_bytes": 512},
    }
    execution = prepare_filing_execution(request, allow_download=True)
    arguments = dict(request=request, port=OlderCatalog(), execution=execution, stats={"calls": 0, "downloads": 0})
    if explicit_refusal:
        with pytest.raises(FilingFetchError, match="source_missing"):
            resolve_filing_with_catalog(**arguments)
        assert actions == [("resolve", False)]
    else:
        assert resolve_filing_with_catalog(**arguments)["status"] == "gap"
        assert actions == [("resolve", False), ("ensure", True)]


def test_legacy_ensure_refusal_owns_the_result_even_when_its_local_match_is_reusable():
    from filing_fetch.usecases.resolve import prepare_filing_execution, resolve_filing_with_catalog

    class RefusingCatalog:
        def identify(self, request, *, deadline, stats):
            return test_fetch_filing.FilingFetchTests._identity_response()

        def legacy_operation(self, action, normalized_request, *, deadline, stats, allow_download):
            assert action == "ensure" and allow_download
            return {
                "schema_version": "1.0", "status": "missing",
                "acquisition": {"status": "missing", "reason": "local_metadata_incomplete",
                                "local_preparation": {"blocks_download": True, "status": "blocked",
                                                      "reason": "local_metadata_incomplete",
                                                      "causes": ["local_candidate_scope_unresolved"]}},
                "resolution": {"schema_version": "1.0", "status": "reused_equivalent",
                               "reason": "one_existing_source_satisfies_semantic_request"},
            }

        def legacy_handle(self, resolution, request):
            pytest.fail("a nested older match cannot become the result of a refused lookup")

    request = {
        "schema_version": "1.2", "company_query": "AMD", "market": "US", "mode": "latest_as_of",
        "document_kind": "annual_report", "as_of_date": "2030-12-31",
        "acquisition_limits": {"timeout_seconds": 30, "max_bytes": 512, "max_cost_usd": "0"},
    }
    with pytest.raises(FilingFetchError) as caught:
        resolve_filing_with_catalog(request=request, port=RefusingCatalog(),
                                    execution=prepare_filing_execution(request, allow_download=True),
                                    stats={"calls": 0, "downloads": 0})
    assert caught.value.code == "source_blocked"
