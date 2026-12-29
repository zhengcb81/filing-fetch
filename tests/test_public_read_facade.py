"""Unit tests for the read-only FilingFetchReadClient public facade."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import subprocess
import sys
from types import MappingProxyType, ModuleType
from typing import Any
from unittest.mock import patch

import pytest

import filing_fetch
import filing_fetch.public_read as public_read
from filing_fetch.jobs.ff_job_contracts import FF_JOB_SCHEMA_VERSION, FFJobError
from filing_fetch.jobs.ff_job_store import JobStore
from filing_fetch.public_read import FilingFetchReadClient
from filing_fetch.refresh.ff_refresh_policy import STATUS_SCHEMA, default_settings
from filing_fetch.refresh.ff_refresh_store import RefreshStore
import filing_fetch.statements.ff_financial_statements as ff_financial_statements
from filing_fetch.transport.ff_errors import FilingFetchError

_FREE_FILING_REQUEST = {
    "schema_version": "2.0",
    "company_query": "688012",
    "document_kind": "annual_report",
    "fiscal_year": 2025,
    "as_of_date": "2026-07-18",
    "filing_intent": "reuse_only",
    "mode": "exact",
}

_REUSE_STATEMENTS_REQUEST = {
    "schema_version": "financial-statements-request/1",
    "company_query": "688012",
    "market": "CN",
    "statements": ["income_statement"],
    "report_types": ["annual"],
    "knowledge_mode": "current_snapshot",
    "as_of_date": "2026-10-25",
    "intent": "reuse_only",
}

_STATEMENTS_RESPONSE = {
    "schema_version": "financial-statements-response/1",
    "status": "complete",
    "company_identity": {
        "canonical_name": "AMEC",
        "market": "CN",
        "exchange": "SSE",
        "security_id": "688012",
    },
    "statements": [],
    "usage": {"http_requests": 0, "response_bytes": 0, "cost_usd": "0.00"},
    "retrieved_at": "2026-10-25T13:00:00Z",
}


def _make_wiki_checkout(base: Path, name: str = "company_wiki_root") -> Path:
    wiki_root = base / name
    (wiki_root / "config").mkdir(parents=True, exist_ok=True)
    (wiki_root / "config" / "source_catalog.yaml").write_text(
        "schema_version: '1.0'\n"
        "catalog_dir: '${PROJECT_ROOT}/.source_catalog'\n"
        "roots:\n"
        "  - root_id: company_raw\n"
        "    kind: company_raw\n"
        "    path: companies\n",
        encoding="utf-8",
    )
    module_path = wiki_root / "src" / "company_wiki" / "public_read.py"
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text("# synthetic trusted checkout marker\n", encoding="utf-8")
    return wiki_root


def _write_ff_config(owner_root: Path, wiki_root: Path) -> Path:
    config_path = owner_root / "config" / "company_wiki.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "company_wiki_root": str(wiki_root),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return config_path


def _install_fake_cwp_module(
    monkeypatch: pytest.MonkeyPatch,
    *,
    module_file: Path,
    client_cls: Any,
) -> ModuleType:
    fake_module = ModuleType("company_wiki.public_read")
    fake_module.__file__ = str(module_file)
    fake_module.CatalogReadClient = client_cls  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "company_wiki.public_read", fake_module)
    return fake_module


def _submit_job(store: JobStore, *, command_id: str, key: str) -> dict[str, Any]:
    record, _ = store.create_job(
        {
            "schema_version": FF_JOB_SCHEMA_VERSION,
            "command_id": command_id,
            "kind": "filing.acquire",
            "idempotency_key": key,
            "request": dict(_FREE_FILING_REQUEST),
        },
        command_id=command_id,
    )
    return record


# ---------------------------------------------------------------------------
# Public surface & constructor contracts
# ---------------------------------------------------------------------------


def test_public_export_matches_module_class() -> None:
    assert filing_fetch.FilingFetchReadClient is FilingFetchReadClient
    assert public_read.__all__ == ["FilingFetchReadClient"]


def test_public_method_surface_is_strictly_read_only() -> None:
    public_names = {
        name for name in dir(FilingFetchReadClient) if not name.startswith("_")
    }
    assert public_names == {
        "list_jobs",
        "get_job",
        "scheduled_refresh_status",
        "query_statements",
    }
    forbidden_write_names = {
        "submit",
        "submit_job",
        "run",
        "run_job",
        "act",
        "acquire",
        "configure",
        "write",
        "delete",
        "cancel",
        "retry",
        "reconcile",
        "create_job",
        "tick",
        "fetch",
        "download",
    }
    assert public_names.isdisjoint(forbidden_write_names)


@pytest.mark.parametrize("bad_root", ["", "   ", 123, None])
def test_init_rejects_empty_or_invalid_owner_root(bad_root: Any) -> None:
    with pytest.raises(ValueError, match="owner_root"):
        FilingFetchReadClient(bad_root)


@pytest.mark.parametrize("bad_wiki", ["", "   ", 123])
def test_init_rejects_empty_or_invalid_wiki_root(tmp_path: Path, bad_wiki: Any) -> None:
    with pytest.raises(ValueError, match="wiki_root"):
        FilingFetchReadClient(tmp_path / "owner", wiki_root=bad_wiki)


# ---------------------------------------------------------------------------
# Absent owner_root creates zero files or directories
# ---------------------------------------------------------------------------


def test_absent_owner_root_creates_zero_files_or_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FF_COMPANY_WIKI_ROOT", raising=False)
    absent_root = tmp_path / "absent_owner_root"
    client = FilingFetchReadClient(absent_root)

    jobs_page = client.list_jobs()
    assert jobs_page["schema_version"] == "ff-job/1"
    assert jobs_page["command"] == "list_jobs"
    assert jobs_page["status"] == "ok"
    assert jobs_page["items"] == []
    assert jobs_page["page"]["total"] == 0
    assert jobs_page["page"]["next_cursor"] is None
    assert jobs_page["page"]["total_status"] == "exact"

    with pytest.raises(FFJobError) as missing_job:
        client.get_job("ffjob-0123456789ab")
    assert missing_job.value.code == "request_error"

    status = client.scheduled_refresh_status(
        now=datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc),
    )
    assert status["schema_version"] == STATUS_SCHEMA
    assert status["settings"]["enabled"] is False
    assert status["revision"] == 0
    assert status["scheduler"]["state"] == "disabled"
    assert status["current_run"] is None
    assert status["last_run"] is None

    with pytest.raises(ValueError, match="reuse_only"):
        client.query_statements({**_REUSE_STATEMENTS_REQUEST, "intent": "fetch_if_missing"})

    with pytest.raises(FilingFetchError) as missing_cfg:
        client.query_statements(_REUSE_STATEMENTS_REQUEST)
    assert missing_cfg.value.code == "config_error"

    assert not absent_root.exists()
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Durable job & scheduled refresh read views against tmp fixtures
# ---------------------------------------------------------------------------


def test_list_jobs_and_get_job_against_tmp_fixture(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    jobs_dir = owner_root / ".ff_jobs"
    store = JobStore(jobs_dir)
    created = [
        _submit_job(store, command_id=f"cmd-{idx}", key=f"idem-{idx}")
        for idx in range(3)
    ]
    expected_ids = sorted(rec["owner_job_id"] for rec in created)

    client = FilingFetchReadClient(owner_root, jobs_dir=jobs_dir)

    page1 = client.list_jobs(limit=2)
    assert page1["schema_version"] == "ff-job/1"
    assert page1["command"] == "list_jobs"
    assert page1["status"] == "ok"
    assert [item["owner_job_id"] for item in page1["items"]] == expected_ids[:2]
    assert page1["page"]["total"] == 3
    assert page1["page"]["total_status"] == "exact"
    assert page1["page"]["next_cursor"] == expected_ids[1]
    assert page1["page"]["snapshot_id"].startswith("ffjobs-")

    page2 = client.list_jobs(cursor=page1["page"]["next_cursor"], limit=2)
    assert [item["owner_job_id"] for item in page2["items"]] == expected_ids[2:]
    assert page2["page"]["next_cursor"] is None
    assert page2["page"]["snapshot_id"] == page1["page"]["snapshot_id"]

    target_id = expected_ids[0]
    detail = client.get_job(target_id)
    assert detail["schema_version"] == "ff-job/1"
    assert detail["command"] == "get_status"
    assert detail["status"] == "ok"
    assert detail["owner_job_id"] == target_id
    assert detail["job"]["owner_job_id"] == target_id
    assert detail["job"]["status"] == "queued"
    assert detail["job"]["status_known"] is True


def test_get_job_reports_dead_running_job_unknown_without_mutating_disk(
    tmp_path: Path,
) -> None:
    owner_root = tmp_path / "owner"
    jobs_dir = owner_root / ".ff_jobs"
    store = JobStore(jobs_dir)
    record = _submit_job(store, command_id="cmd-stale", key="idem-stale")
    job_id = record["owner_job_id"]
    store.mutate(
        job_id,
        lambda rec: {
            **rec,
            "status": "running",
            "owner_pid": 99999999,
            "run_deadline_at": "2020-01-01T00:00:00Z",
        },
    )
    job_file = jobs_dir / "jobs" / f"{job_id}.json"
    before_bytes = job_file.read_bytes()

    client = FilingFetchReadClient(owner_root, jobs_dir=jobs_dir)
    with patch("filing_fetch.jobs.ff_job_store.pid_is_alive", return_value=False):
        detail = client.get_job(job_id)

    assert detail["job"]["status"] == "unknown"
    assert detail["job"]["status_known"] is False
    assert job_file.read_bytes() == before_bytes


def test_list_jobs_and_get_job_input_validation(tmp_path: Path) -> None:
    client = FilingFetchReadClient(tmp_path / "owner")
    with pytest.raises(ValueError, match="cursor"):
        client.list_jobs(cursor=123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="limit"):
        client.list_jobs(limit=True)
    with pytest.raises(FFJobError):
        client.get_job("../escape")


def test_scheduled_refresh_status_against_tmp_fixture(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    jobs_dir = owner_root / ".ff_jobs"
    refresh_cfg = owner_root / "config" / "scheduled_refresh.json"
    store = RefreshStore(jobs_dir)
    enabled_settings = {**default_settings(), "enabled": True}
    store.configure(enabled_settings, expected_revision=0)

    client = FilingFetchReadClient(
        owner_root,
        jobs_dir=jobs_dir,
        refresh_config=refresh_cfg,
    )
    moment = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)

    missing_deploy = client.scheduled_refresh_status(now=moment)
    assert missing_deploy["schema_version"] == STATUS_SCHEMA
    assert missing_deploy["revision"] == 1
    assert missing_deploy["settings"]["enabled"] is True
    assert missing_deploy["scheduler"] == {
        "state": "not_configured",
        "registered": False,
        "task_name": None,
        "next_check_at": None,
    }
    assert isinstance(missing_deploy["next_due_at"], str)
    assert missing_deploy["effective_limits"] is None
    assert "schedule_deployment_missing" in missing_deploy["reason_codes"]

    refresh_cfg.parent.mkdir(parents=True, exist_ok=True)
    refresh_cfg.write_text(
        json.dumps({"schema_version": "ff-scheduled-refresh-deployment/1"}),
        encoding="utf-8",
    )
    configured = client.scheduled_refresh_status(now=moment)
    assert configured["schema_version"] == STATUS_SCHEMA
    assert configured["scheduler"]["state"] == "manual"
    assert configured["scheduler"]["registered"] is False
    assert isinstance(configured["effective_limits"], dict)
    assert "schedule_deployment_missing" not in configured["reason_codes"]
    assert "scheduler_installation_not_observed" in configured["reason_codes"]


# ---------------------------------------------------------------------------
# Strict read-only intent guard on query_statements (fail closed BEFORE dispatch)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_request", [None, "reuse_only", ["income_statement"], 42])
def test_query_statements_rejects_non_mapping(tmp_path: Path, bad_request: Any) -> None:
    client = FilingFetchReadClient(tmp_path / "owner")
    with pytest.raises(ValueError, match="mapping"):
        client.query_statements(bad_request)


@pytest.mark.parametrize("bad_timeout", [0, -5, True, False, float("nan"), float("inf"), "10"])
def test_query_statements_rejects_invalid_timeout(tmp_path: Path, bad_timeout: Any) -> None:
    client = FilingFetchReadClient(tmp_path / "owner")
    with pytest.raises(ValueError, match="timeout_seconds"):
        client.query_statements(_REUSE_STATEMENTS_REQUEST, timeout_seconds=bad_timeout)


@pytest.mark.parametrize(
    "bad_request",
    [
        {**_REUSE_STATEMENTS_REQUEST, "intent": "fetch_if_missing"},
        {**_REUSE_STATEMENTS_REQUEST, "intent": "refresh"},
        {**_REUSE_STATEMENTS_REQUEST, "intent": None},
        {**_REUSE_STATEMENTS_REQUEST, "intent": ""},
        {**_REUSE_STATEMENTS_REQUEST, "intent": "REUSE_ONLY"},
        {**_REUSE_STATEMENTS_REQUEST, "intent": True},
    ],
)
def test_query_statements_refuses_explicit_non_reuse_intent_before_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_request: dict[str, Any],
) -> None:
    owner_root = tmp_path / "owner"
    wiki_root = _make_wiki_checkout(tmp_path)
    _write_ff_config(owner_root, wiki_root)

    calls: list[str] = []

    class PoisonCatalogReadClient:
        def __init__(self, config_path: Path) -> None:
            calls.append(f"cwp_init:{config_path}")
            raise AssertionError("CatalogReadClient must not be constructed on refused intent")

        def query_statements(self, request: Any) -> dict[str, Any]:
            calls.append("cwp_query")
            raise AssertionError("CatalogReadClient.query_statements must not be called")

    _install_fake_cwp_module(
        monkeypatch,
        module_file=wiki_root / "src" / "company_wiki" / "public_read.py",
        client_cls=PoisonCatalogReadClient,
    )

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        calls.append("forbidden_transport")
        raise AssertionError("transport/subprocess must not be touched before intent validation")

    real_import = importlib.import_module

    def _spy_import(name: str, package: str | None = None) -> Any:
        if name == "company_wiki.public_read":
            calls.append("import_cwp")
            raise AssertionError("must not import CWP before intent validation")
        return real_import(name, package)

    monkeypatch.setattr(subprocess, "Popen", _forbid)
    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", _forbid)
    monkeypatch.setattr(public_read, "fetch_statements", _forbid)
    monkeypatch.setattr(importlib, "import_module", _spy_import)

    client = FilingFetchReadClient(owner_root)
    with pytest.raises(ValueError, match="reuse_only"):
        client.query_statements(bad_request)

    assert calls == []


# ---------------------------------------------------------------------------
# In-process CWP delegation (zero subprocesses) & safe read-only fallback
# ---------------------------------------------------------------------------


def test_query_statements_reuse_only_delegates_in_process_with_zero_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_root = tmp_path / "owner"
    wiki_root = _make_wiki_checkout(tmp_path)
    _write_ff_config(owner_root, wiki_root)

    observed: list[tuple[Path, dict[str, Any]]] = []

    class SpyCatalogReadClient:
        def __init__(self, config_path: Path) -> None:
            self._config_path = Path(config_path)

        def query_statements(self, request: dict[str, Any]) -> dict[str, Any]:
            observed.append((self._config_path, dict(request)))
            return dict(_STATEMENTS_RESPONSE)

    _install_fake_cwp_module(
        monkeypatch,
        module_file=wiki_root / "src" / "company_wiki" / "public_read.py",
        client_cls=SpyCatalogReadClient,
    )

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("zero subprocesses or fallback transport allowed on in-process path")

    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", _forbid_subprocess)
    monkeypatch.setattr(public_read, "fetch_statements", _forbid_subprocess)

    client = FilingFetchReadClient(owner_root)
    result = client.query_statements(MappingProxyType(_REUSE_STATEMENTS_REQUEST))

    assert result == _STATEMENTS_RESPONSE
    assert len(observed) == 1
    config_arg, request_arg = observed[0]
    assert config_arg == wiki_root.resolve() / "config" / "source_catalog.yaml"
    assert request_arg == _REUSE_STATEMENTS_REQUEST
    assert request_arg["intent"] == "reuse_only"


def test_query_statements_omitted_intent_defaults_to_reuse_only_and_accepts_quarterly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_root = tmp_path / "owner"
    wiki_root = _make_wiki_checkout(tmp_path)
    _write_ff_config(owner_root, wiki_root)

    observed: list[tuple[Path, dict[str, Any]]] = []

    class SpyCatalogReadClient:
        def __init__(self, config_path: Path) -> None:
            self._config_path = Path(config_path)

        def query_statements(self, request: dict[str, Any]) -> dict[str, Any]:
            observed.append((self._config_path, dict(request)))
            return dict(_STATEMENTS_RESPONSE)

    _install_fake_cwp_module(
        monkeypatch,
        module_file=wiki_root / "src" / "company_wiki" / "public_read.py",
        client_cls=SpyCatalogReadClient,
    )

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("zero subprocesses allowed on in-process path")

    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", _forbid_subprocess)
    monkeypatch.setattr(public_read, "fetch_statements", _forbid_subprocess)

    caller_request = {
        k: v for k, v in _REUSE_STATEMENTS_REQUEST.items() if k != "intent"
    }
    caller_request["report_types"] = ["annual", "semi_annual", "quarterly"]
    client = FilingFetchReadClient(owner_root)
    result = client.query_statements(caller_request)

    assert result == _STATEMENTS_RESPONSE
    assert "intent" not in caller_request
    assert len(observed) == 1
    assert observed[0][1]["intent"] == "reuse_only"
    assert observed[0][1]["report_types"] == ["annual", "semi_annual", "quarterly"]


def test_query_statements_delegates_in_process_with_explicit_wiki_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_root = tmp_path / "empty_owner_without_json"
    wiki_root = _make_wiki_checkout(tmp_path, name="explicit_wiki")
    observed: list[tuple[Path, dict[str, Any]]] = []

    class SpyCatalogReadClient:
        def __init__(self, config_path: Path) -> None:
            self._config_path = Path(config_path)

        def query_statements(self, request: dict[str, Any]) -> dict[str, Any]:
            observed.append((self._config_path, dict(request)))
            return dict(_STATEMENTS_RESPONSE)

    _install_fake_cwp_module(
        monkeypatch,
        module_file=wiki_root / "src" / "company_wiki" / "public_read.py",
        client_cls=SpyCatalogReadClient,
    )

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("zero subprocesses allowed when explicit wiki_root is trusted")

    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", _forbid_subprocess)
    monkeypatch.setattr(public_read, "fetch_statements", _forbid_subprocess)

    client = FilingFetchReadClient(owner_root, wiki_root=wiki_root)
    result = client.query_statements(_REUSE_STATEMENTS_REQUEST)

    assert result == _STATEMENTS_RESPONSE
    assert observed == [
        (wiki_root.resolve() / "config" / "source_catalog.yaml", _REUSE_STATEMENTS_REQUEST),
    ]
    assert not owner_root.exists()


def test_query_statements_rejects_uncontained_cwp_module_and_uses_safe_reuse_only_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_root = tmp_path / "owner"
    trusted_wiki = _make_wiki_checkout(tmp_path, name="wiki")
    untrusted_wiki = _make_wiki_checkout(tmp_path, name="wiki_untrusted")
    _write_ff_config(owner_root, trusted_wiki)

    cwp_calls: list[Any] = []

    class UntrustedCatalogReadClient:
        def __init__(self, config_path: Path) -> None:
            cwp_calls.append(config_path)
            raise AssertionError("uncontained module must never be instantiated")

    _install_fake_cwp_module(
        monkeypatch,
        module_file=untrusted_wiki / "src" / "company_wiki" / "public_read.py",
        client_cls=UntrustedCatalogReadClient,
    )

    fallback_calls: list[dict[str, Any]] = []

    def _spy_fetch_statements(**kwargs: Any) -> dict[str, Any]:
        fallback_calls.append(kwargs)
        return dict(_STATEMENTS_RESPONSE)

    monkeypatch.setattr(public_read, "fetch_statements", _spy_fetch_statements)

    client = FilingFetchReadClient(owner_root)
    result = client.query_statements(_REUSE_STATEMENTS_REQUEST, timeout_seconds=15.0)

    assert result == _STATEMENTS_RESPONSE
    assert cwp_calls == []
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["request"] == _REUSE_STATEMENTS_REQUEST
    assert fallback_calls[0]["request"]["intent"] == "reuse_only"
    assert fallback_calls[0]["timeout_seconds"] == 15.0


def test_query_statements_safe_reuse_only_fallback_when_cwp_public_read_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_root = tmp_path / "owner"
    wiki_root = _make_wiki_checkout(tmp_path)
    _write_ff_config(owner_root, wiki_root)

    # Setting sys.modules entry to None makes importlib.import_module raise ModuleNotFoundError.
    monkeypatch.setitem(sys.modules, "company_wiki.public_read", None)

    captured: dict[str, Any] = {}

    def _fake_bounded_json(command: list[str], **kwargs: Any) -> tuple[bytes, bytes, int]:
        captured["command"] = command
        captured["request"] = json.loads(kwargs["input_bytes"].decode("utf-8"))
        captured["timeout_seconds"] = kwargs["timeout_seconds"]
        return (
            json.dumps(_STATEMENTS_RESPONSE, ensure_ascii=False).encode("utf-8"),
            b"",
            0,
        )

    monkeypatch.setattr(ff_financial_statements, "_run_bounded_json", _fake_bounded_json)

    client = FilingFetchReadClient(owner_root)
    result = client.query_statements(_REUSE_STATEMENTS_REQUEST, timeout_seconds=22.5)

    assert result == _STATEMENTS_RESPONSE
    assert captured["request"] == _REUSE_STATEMENTS_REQUEST
    assert captured["request"]["intent"] == "reuse_only"
    assert captured["timeout_seconds"] == 22.5


def test_query_statements_in_process_validates_response_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_root = tmp_path / "owner"
    wiki_root = _make_wiki_checkout(tmp_path)
    _write_ff_config(owner_root, wiki_root)

    class BadEnvelopeClient:
        def __init__(self, config_path: Path) -> None:
            self._config_path = config_path

        def query_statements(self, request: dict[str, Any]) -> dict[str, Any]:
            return {"schema_version": "financial-statements-response/999", "status": "complete"}

    _install_fake_cwp_module(
        monkeypatch,
        module_file=wiki_root / "src" / "company_wiki" / "public_read.py",
        client_cls=BadEnvelopeClient,
    )

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("bad in-process envelope must fail closed, never spawn subprocess")

    monkeypatch.setattr(subprocess, "Popen", _forbid)
    monkeypatch.setattr(public_read, "fetch_statements", _forbid)

    client = FilingFetchReadClient(owner_root)
    with pytest.raises(FilingFetchError) as excinfo:
        client.query_statements(_REUSE_STATEMENTS_REQUEST)
    assert excinfo.value.code == "upstream_error"
