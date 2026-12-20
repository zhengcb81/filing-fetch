"""A configured CWP connection is opaque to all FF domain operations."""
import json
from pathlib import Path
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from filing_fetch.transport.ff_configuration import load_connection_root  # noqa: E402
from filing_fetch.transport.ff_company_wiki_connection import command_for, connection_cwd  # noqa: E402


def test_external_connection_has_no_catalog_layout_requirement(tmp_path):
    config = tmp_path / "connection.json"
    operations = ["catalog", "query", "local_prepare", "open", "transcript_import", "financial_statements"]
    commands = {name: [sys.executable, "independent-service.py", name] for name in operations}
    config.write_text(json.dumps({"schema_version": "1.0", "connection": {
        "cwd": str(tmp_path), "commands": commands}}), encoding="utf-8")
    endpoint = load_connection_root(config, skill_root=ROOT)
    assert connection_cwd(endpoint) == tmp_path
    for name in operations:
        assert command_for(endpoint, name) == commands[name]
    assert not (tmp_path / "config/source_catalog.yaml").exists()


def test_missing_operation_never_falls_back_to_an_unconfigured_producer(tmp_path):
    config = tmp_path / "connection.json"
    config.write_text(json.dumps({"schema_version": "1.0", "connection": {
        "cwd": str(tmp_path), "commands": {"query": ["external-query"]}}}), encoding="utf-8")
    endpoint = load_connection_root(config, skill_root=ROOT)
    with pytest.raises(ValueError, match="operation"):
        command_for(endpoint, "transcript_import")


def test_discovery_uses_the_configured_provider_routes_without_download_intent(tmp_path):
    from filing_fetch.transport.ff_company_wiki_connection import WikiConnection

    config = tmp_path / "custom acquisition.yaml"
    endpoint = WikiConnection(tmp_path, {"catalog": ("catalog-command",)}, config)
    assert command_for(endpoint, "incremental_discover") == [
        "catalog-command", "discover-incremental", "--request-stdin", "--acquisition-config", str(config),
    ]
    assert command_for(endpoint, "incremental_read") == ["catalog-command", "read-incremental", "--request-stdin"]
    explicit = WikiConnection(tmp_path, {"incremental_discover": ("explicit-owner",)}, config)
    assert command_for(explicit, "incremental_discover") == ["explicit-owner"]


def test_transcript_and_statements_use_same_connection(tmp_path, monkeypatch):
    from filing_fetch.transport.ff_company_wiki_connection import WikiConnection
    from filing_fetch.transcripts.transcript_tool_transport import EarningsTranscriptsTransport
    from filing_fetch.statements.ff_financial_statements import build_cwp_command
    endpoint = WikiConnection(tmp_path, {"query": ("external-query",),
        "open": ("external-open",), "transcript_import": ("external-import",),
        "financial_statements": ("external-statements",)})
    transport = EarningsTranscriptsTransport(wiki_root=endpoint, deadline=time.monotonic()+30)
    def response(command, payload, **kw):
        assert command == ["external-query"]
        assert kw["cwd"] == tmp_path
        return {"schema_version": "2.0"}, 0
    monkeypatch.setattr(transport, "_run_json", response)
    transport._query_local({})
    assert build_cwp_command(endpoint) == ["external-statements"]


def test_legacy_root_binds_native_owner_without_exporting_pythonpath(tmp_path, monkeypatch):
    import subprocess

    from filing_fetch.transport.ff_company_wiki_connection import connection_environment, legacy_handle_root

    checkout = tmp_path / "owner checkout"
    pkg = checkout / "src" / "company_wiki" / "source_catalog"
    pkg.mkdir(parents=True)
    (pkg.parent / "__init__.py").touch()
    (pkg / "__init__.py").touch()
    (pkg / "source_query_cli.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'route': 'public-query', 'args': sys.argv[1:], "
        "'ambient_path': os.environ.get('PYTHONPATH')}))\n",
        encoding="utf-8",
    )
    config = tmp_path / "ff-config.json"
    config.write_text(json.dumps({
        "schema_version": "1.0", "company_wiki_root": str(checkout),
    }), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "unrelated imports"))
    endpoint = load_connection_root(config, skill_root=ROOT)
    assert legacy_handle_root(endpoint) == checkout
    result = subprocess.run(
        command_for(endpoint, "query"),
        cwd=connection_cwd(endpoint), env=connection_environment(endpoint),
        text=True, encoding="utf-8", capture_output=True, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "route": "public-query",
        "args": ["--config", str(checkout / "config" / "source_catalog.yaml")],
        "ambient_path": None,
    }


def test_data_root_uses_selected_python_user_install_without_importing_data(tmp_path, monkeypatch):
    import os
    import subprocess

    from filing_fetch.transport.ff_company_wiki_connection import connection_environment

    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "user_install"))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    data_root = tmp_path / "catalog_data"
    data_root.mkdir()
    poison = data_root / "company_wiki"
    poison.mkdir()
    (poison / "__init__.py").write_text(
        "raise RuntimeError('data directory was imported')\n", encoding="utf-8",
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    options = {
        "text": True, "encoding": "utf-8", "capture_output": True, "timeout": 20,
        "stdin": subprocess.DEVNULL, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    site = subprocess.run(
        [sys.executable, "-P", "-c", "import site; print(site.getusersitepackages())"],
        env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        check=True, **options,
    )
    installed = Path(site.stdout.strip()) / "company_wiki" / "source_catalog"
    installed.mkdir(parents=True)
    (installed.parent / "__init__.py").touch()
    (installed / "__init__.py").touch()
    (installed / "source_query_cli.py").write_text(
        "print('selected user-installed public command')\n", encoding="utf-8",
    )
    config = tmp_path / "connection.json"
    config.write_text(json.dumps({
        "schema_version": "1.0", "company_wiki_root": str(data_root),
    }), encoding="utf-8")
    endpoint = load_connection_root(config, skill_root=ROOT)
    response = subprocess.run(
        [*command_for(endpoint, "query"), "--help"],
        cwd=connection_cwd(endpoint), env=connection_environment(endpoint), check=False, **options,
    )
    assert response.returncode == 0, response.stderr
    assert response.stdout.strip() == "selected user-installed public command"
