"""The catalog adapter sends operations without reading process internals."""

from time import monotonic
from types import SimpleNamespace

from filing_fetch.adapters import catalog
from filing_fetch.transport.ff_company_wiki_connection import WikiConnection


def test_catalog_uses_only_declared_process_operations(tmp_path, monkeypatch):
    root = WikiConnection(workdir=tmp_path, commands={"catalog": ("catalog-owner",), "query": ("query-owner",)})
    request = {
        "schema_version": "2.0", "company_query": "SYNTH", "entity": "Synthetic Issuer",
        "market": "US", "security_id": "SYNTH", "document_kind": "annual_report",
        "fiscal_year": 2025, "as_of_date": "2026-08-10", "mode": "exact",
    }
    invocations = []
    stats = {"calls": 0}
    observed_wire = []
    deadline = monotonic() + 30

    def query(*, root, query, deadline, stats):
        observed_wire.append(query.copy())
        invocations.append(("query", root, query["security_id"], deadline))
        stats["calls"] += 1
        return {"status": "found"}

    def run(*, root, command, action, deadline, stats):
        invocations.append((action, root, command, deadline))
        stats["calls"] += 1
        return {"status": "selected"}

    def prepare(*, root, source_request, deadline, stats):
        observed_wire.append(source_request.copy())
        invocations.append(("prepare", root, source_request["security_id"], deadline))
        stats["calls"] += 1

    monkeypatch.setattr(catalog, "transport", SimpleNamespace(
        run_catalog_query=query, run_catalog_request=run, run_local_preparation=prepare,
    ))
    adapter = catalog.WikiCatalogAdapter(root)
    assert adapter.source_query(request, deadline=deadline, stats=stats) == {"status": "found"}
    assert adapter.run_json_retry(command=["catalog-owner", "identify"], action="identify",
                                  deadline=deadline, stats=stats) == {"status": "selected"}
    adapter.prepare_local_source(request, deadline=deadline, stats=stats)
    assert invocations == [
        ("query", root, "SYNTH", deadline),
        ("identify", root, ["catalog-owner", "identify"], deadline),
        ("prepare", root, "SYNTH", deadline),
    ]
    assert stats == {"calls": 3}
    first, second = observed_wire
    assert first == second and first["schema_version"] == "1.0"
    assert first["allow_download"] is False
