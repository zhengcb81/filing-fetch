"""Shared real-process harness for the P5 seven-dimension offline E2E matrix.

Every helper here keeps the *product* boundary real: the CLI runs as its own
child process with an isolated environment, configuration is loaded by the
product itself, and acquisition transport reaches a ``127.0.0.1:0``
``ThreadingHTTPServer`` double through the same adapter command contract the
deployed configuration uses.  Nothing in this module imports product code.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from e2e_support.isolated_wiki import IsolatedWiki
from e2e_support.cwp_runtime import isolated_environment

FF_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = FF_ROOT / "scripts"
ADAPTER = FF_ROOT / "tests" / "e2e_support" / "loopback_provider.py"
WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# The v2 request the main-chain dimension uses.  ``as_of_date`` is fixed so a
# replayed run cannot depend on the wall clock.
AS_OF = "2026-07-31"


def run_process(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdin: bytes | None = None,
    timeout: float = 180,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        argv,
        cwd=cwd,
        env=dict(env),
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True,
        creationflags=WINDOW_FLAGS,
        timeout=timeout,
    )


def cli_environment(wiki: IsolatedWiki, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    environment = isolated_environment(wiki.root, wiki.src)
    if extra:
        environment.update(extra)
    return environment


def stdout_json(process: subprocess.CompletedProcess[bytes]) -> dict[str, Any]:
    text = process.stdout.decode("utf-8")
    payload = json.loads(text)
    assert isinstance(payload, dict), payload
    return payload


def stdout_is_one_json_object(process: subprocess.CompletedProcess[bytes]) -> dict[str, Any]:
    """The machine surface is exactly one JSON object and no other bytes."""
    text = process.stdout.decode("utf-8")
    assert text.endswith("\n"), text
    stripped = text.strip()
    assert stripped.startswith("{") and stripped.endswith("}"), text[:200]
    payload = json.loads(stripped)
    assert isinstance(payload, dict)
    return payload


def run_fetch_filing(
    wiki: IsolatedWiki,
    request: Mapping[str, Any] | bytes,
    *,
    config: Path | None = None,
    allow_download: bool = False,
    jobs_dir: Path | None = None,
    timeout_seconds: float = 120,
    extra_args: tuple[str, ...] = (),
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    payload = request if isinstance(request, bytes) else json.dumps(
        request, ensure_ascii=False
    ).encode("utf-8")
    argv = [
        sys.executable,
        "-B",
        str(SCRIPTS / "fetch_filing.py"),
        "--config",
        str(config or (wiki.root / "company_wiki.json")),
        "--timeout-seconds",
        str(timeout_seconds),
        "--jobs-dir",
        str(jobs_dir or (wiki.root / "ff-jobs")),
        *extra_args,
    ]
    if allow_download:
        argv.append("--allow-download")
    return run_process(
        argv,
        cwd=wiki.root,
        env=cli_environment(wiki, extra_env),
        stdin=payload,
        timeout=timeout_seconds + 30,
    )


def run_fetch_statements(
    wiki: IsolatedWiki,
    request: Mapping[str, Any] | bytes,
    *,
    config: Path | None = None,
    jobs_dir: Path | None = None,
    timeout_seconds: float = 60,
    extra_args: tuple[str, ...] = (),
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    payload = request if isinstance(request, bytes) else json.dumps(
        request, ensure_ascii=False
    ).encode("utf-8")
    argv = [
        sys.executable,
        "-B",
        str(SCRIPTS / "fetch_statements.py"),
        "--config",
        str(config or (wiki.root / "company_wiki.json")),
        "--timeout-seconds",
        str(timeout_seconds),
        "--jobs-dir",
        str(jobs_dir or (wiki.root / "ff-jobs")),
        *extra_args,
    ]
    return run_process(
        argv,
        cwd=wiki.root,
        env=cli_environment(wiki, extra_env),
        stdin=payload,
        timeout=timeout_seconds + 30,
    )


def run_ff_job(
    wiki: IsolatedWiki,
    arguments: list[str],
    *,
    jobs_dir: Path,
    stdin: bytes | None = None,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess[bytes]:
    argv = [
        sys.executable,
        "-B",
        str(SCRIPTS / "ff_job.py"),
        "--jobs-dir",
        str(jobs_dir),
        *arguments,
    ]
    return run_process(
        argv,
        cwd=wiki.root,
        env=cli_environment(wiki, extra_env),
        stdin=stdin,
        timeout=timeout,
    )


def run_scheduled_refresh(
    wiki: IsolatedWiki,
    arguments: list[str],
    *,
    jobs_dir: Path,
    config: Path | None = None,
    stdin: bytes | None = None,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess[bytes]:
    argv = [
        sys.executable,
        "-B",
        str(SCRIPTS / "ff_scheduled_refresh.py"),
        "--config",
        str(config or (wiki.root / "company_wiki.json")),
        "--jobs-dir",
        str(jobs_dir),
        *arguments,
    ]
    return run_process(
        argv,
        cwd=wiki.root,
        env=cli_environment(wiki, extra_env),
        stdin=stdin,
        timeout=timeout,
    )


def original_files(wiki: IsolatedWiki) -> dict[str, str]:
    """Map every stored original (no provenance sidecar) to its SHA-256."""
    root = wiki.root / "companies"
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(".source.json")
    }


def seed_document(
    wiki: IsolatedWiki,
    parts: tuple[str, ...],
    filename: str,
    body: bytes,
    sidecar: Mapping[str, Any],
) -> Path:
    target = wiki.root.joinpath(*parts)
    target.mkdir(parents=True, exist_ok=True)
    original = target / filename
    original.write_bytes(body)
    (target / f"{filename}.source.json").write_text(
        json.dumps(dict(sidecar), ensure_ascii=False), encoding="utf-8"
    )
    return original


def write_launcher_config(wiki: IsolatedWiki, **fields: Any) -> Path:
    """Rewrite ``company_wiki.json`` with the real optional config fields."""
    payload = {"schema_version": "1.0", "company_wiki_root": str(wiki.root), **fields}
    path = wiki.root / "company_wiki.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def write_statements_connection_config(
    wiki: IsolatedWiki,
    *,
    stub: Path,
    schema_version: str = "1.0",
) -> Path:
    """A real connection config that routes ``financial_statements`` to a stub child.

    ``connection.commands`` is the product's own deployment seam for a CWP
    operation; the FF CLI still loads this file itself and still launches one
    bounded child process.  Only the provider boundary behind that child is a
    double, exactly like the loopback adapter in the filing chain.
    """
    payload = {
        "schema_version": schema_version,
        "connection": {
            "cwd": str(wiki.root),
            "commands": {
                "financial_statements": [
                    sys.executable,
                    "-B",
                    str(stub),
                    "--wiki-root",
                    str(wiki.root),
                ]
            },
        },
    }
    path = wiki.root / "statements_connection.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class ProviderState:
    """Mutable behaviour of the loopback acquisition double."""

    def __init__(self) -> None:
        self.candidates: list[dict[str, Any]] = []
        self.fetches: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.unavailable = False
        self.fault: str | None = None
        self.fault_scope = "all"
        self.hold = False
        self.hold_roster = False
        self.fetch_payload: Any = None
        self.fetch_started = threading.Event()
        self.release_fetch = threading.Event()
        self.roster_started = threading.Event()
        self.release_roster = threading.Event()
        self._lock = threading.Lock()

    def record(self, operation: str, request: dict[str, Any]) -> None:
        with self._lock:
            self.calls.append((operation, request))
            if operation == "fetch":
                self.fetches.append(request)

    def count(self, operation: str | None = None) -> int:
        with self._lock:
            if operation is None:
                return len(self.calls)
            return sum(name == operation for name, _ in self.calls)


def install_loopback_acquisition(wiki: IsolatedWiki, port: int) -> None:
    command = [sys.executable, "-B", str(ADAPTER), f"http://127.0.0.1:{port}"]
    config = {
        "schema_version": "1.1",
        "staging_root": str(wiki.catalog_dir / "staging"),
        "timeout_seconds": 15,
        "adapters": {
            market: {
                "name": "ff-loopback-fixture",
                "version": "1.0.0",
                "interface": "json_command_v1" if market == "cn" else "dayu_sdk_bounded_v1",
                "supports_acquisition_budget": True,
                "project_root": str(wiki.root),
                "config_root": None,
                "command": command,
            }
            for market in ("cn", "hk", "us")
        },
    }
    (wiki.root / "config" / "source_acquisition.yaml").write_text(
        json.dumps(config, ensure_ascii=False), encoding="utf-8"
    )


class LoopbackAcquisition:
    """A ``127.0.0.1:0`` provider double plus the isolated wiki it serves."""

    def __init__(self, root: Path, *, paused: bool = False) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        Path(root).mkdir(parents=True, exist_ok=True)
        self.wiki = IsolatedWiki(root, paused=paused)
        self.state = ProviderState()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                operation = self.path.lstrip("/")
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    request = json.loads(raw.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    request = {"_unparsed": True}
                outer.state.record(operation, request)
                if outer.state.hold and operation == "fetch":
                    outer.state.fetch_started.set()
                    outer.state.release_fetch.wait(60)
                if outer.state.unavailable:
                    self.send_error(503)
                    return
                fault = outer.state.fault
                if outer.state.fault_scope not in {"all", operation}:
                    fault = None
                if fault == "drop_after_headers":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "1024")
                    self.end_headers()
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if fault == "truncated_content_length":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    self.wfile.write(b'{"partial": true')
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if fault == "malformed_json":
                    payload = b'{"status": "ok", "truncated": '
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self.wfile.flush()
                    return
                if operation == "discover":
                    data = json.dumps(outer.state.candidates).encode()
                elif operation == "fetch":
                    data = outer.fetch_bytes(request)
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                outer.state.record("roster", {"path": self.path})
                if outer.state.hold_roster:
                    outer.state.roster_started.set()
                    outer.state.release_roster.wait(120)
                query = parse_qs(urlsplit(self.path).query)
                universe_id = (query.get("universe_id") or ["d3-universe"])[0]
                payload = json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "universe": {"universe_id": universe_id},
                            "members": [],
                            "member_count": 0,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        install_loopback_acquisition(self.wiki, self._server.server_port)
        self.port = int(self._server.server_address[1])

    # The provider payload is derived by the owning test.
    def fetch_bytes(self, request: dict[str, Any]) -> bytes:
        payload = self.state.fetch_payload
        if payload is None:
            raise AssertionError("test did not set state.fetch_payload")
        if callable(payload):
            return payload(request)
        return payload

    def __enter__(self) -> "LoopbackAcquisition":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.state.release_fetch.set()
        self.state.release_roster.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)
        assert not self._thread.is_alive()


def candidate(
    *,
    security_id: str,
    entity: str,
    market: str,
    fiscal_year: int,
    filing_date: str = "2026-04-15",
    document_kind: str = "annual_report",
    accession: str | None = None,
) -> dict[str, Any]:
    accession = accession or f"fixture-{market.lower()}-{security_id}-{fiscal_year}"
    return {
        "candidate_id": accession,
        "provider": {"CN": "cninfo", "HK": "hkexnews", "US": "sec"}[market],
        "provider_document_id": accession,
        "entity": entity,
        "market": market,
        "security_id": security_id,
        "title": f"{entity} {fiscal_year} annual report",
        "source_url": f"https://example.invalid/{accession}.pdf",
        "document_kind": document_kind,
        "form_type": "FY",
        "fiscal_year": fiscal_year,
        "fiscal_period": "FY",
        "filing_date": filing_date,
        "amended": False,
        "language": "zh" if market == "CN" else "en",
    }


def v2_request(
    *,
    company_query: str,
    market: str,
    fiscal_year: int | None,
    intent: str = "fetch_if_missing",
    document_kind: str = "annual_report",
    companion: Mapping[str, Any] | None = None,
    as_of: str = AS_OF,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "schema_version": "2.0",
        "company_query": company_query,
        "market": market,
        "document_kind": document_kind,
        "mode": "exact" if fiscal_year is not None else "latest_as_of",
        "as_of_date": as_of,
        "filing_intent": intent,
    }
    if fiscal_year is not None:
        request["fiscal_year"] = fiscal_year
    if intent != "reuse_only":
        request["acquisition_limits"] = {
            "max_bytes": 80_000,
            "timeout_seconds": 30,
            "max_cost_usd": "0",
        }
    if companion is not None:
        request["companion_transcript"] = dict(companion)
    return request


def home_entry_names() -> set[str]:
    """Names directly under the real ``Path.home()`` (cheap write detector)."""
    home = Path.home()
    try:
        return {path.name for path in home.iterdir()}
    except OSError:
        return set()
