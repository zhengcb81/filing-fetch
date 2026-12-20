"""W07 safe configured credential launch contracts; no live provider calls."""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import filing_fetch.transcripts.transcript_tool_transport as transport_module  # noqa: E402

SENTINEL = "w07-synthetic-credential-never-public"


@pytest.fixture(autouse=True)
def isolated_launch_environment(monkeypatch, tmp_path):
    # A failing mock must never expose the host process environment.
    safe = {name: transport_module.os.environ[name] for name in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "PYTHONUTF8", "W07_ET_TOOL") if name in transport_module.os.environ}
    safe["USERPROFILE"] = str(tmp_path / "synthetic-profile")
    safe["HOME"] = str(tmp_path / "synthetic-profile")
    monkeypatch.setattr(transport_module.os, "environ", safe)


def _request():
    return {"request_id": "w07", "security_id": "MSFT", "exchange": "NASDAQ",
            "fiscal_year": 2026, "fiscal_quarter": 4, "as_of_date": "2026-10-08"}


def _limits():
    return {"timeout_seconds": 10, "max_bytes": 1000000, "max_cost_usd": "0.00"}


def _transport(tmp_path):
    tool = tmp_path / "transcript_tool.py"
    tool.write_text("# injected fixture", encoding="utf-8")
    return transport_module.EarningsTranscriptsTransport(
        wiki_root=tmp_path, transcript_tool=tool, deadline=time.monotonic() + 30)


def _failure(error_code="provider_entitlement_required"):
    result = {"schema_version": "earnings-transcript-result/2", "request_id": "w07",
              "status": "unavailable", "provider": "fmp", "error_code": error_code}
    usage = {"schema_version": "earnings-retrieval-usage/1", "request_id": "w07",
             "usage_complete": True, "usage": {"requests_used": 1, "response_bytes_used": 12}}
    return json.dumps(result).encode(), json.dumps(usage).encode(), 0


def test_explicit_key_file_reaches_only_et_environment(tmp_path, monkeypatch):
    key_file = tmp_path / "sentinel.key"
    key_file.write_text(SENTINEL + "\n", encoding="utf-8")
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.setenv("FMP_API_KEY_FILE", str(key_file))
    seen = []
    def run(command, *, env, input_bytes, **kwargs):
        seen.append((command, env, input_bytes))
        assert bool(env.get("FMP_API_KEY") == SENTINEL)
        assert "FMP_API_KEY_FILE" not in env
        assert SENTINEL.encode() not in input_bytes
        assert SENTINEL not in " ".join(command)
        return _failure()
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    transport = _transport(tmp_path)
    result = transport._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_entitlement_required"
    assert result["provider_requests"] == 1
    assert SENTINEL not in json.dumps(result)
    assert len(seen) == 1
    wiki_env = transport._wiki_env()
    assert "FMP_API_KEY" not in wiki_env
    assert "FMP_API_KEY_FILE" not in wiki_env
    assert key_file.read_text(encoding="utf-8").strip() == SENTINEL


@pytest.mark.parametrize("kind,reason", [("absent", "provider_credentials_file_unavailable"),
    ("empty", "provider_credentials_file_empty"), ("invalid", "provider_credentials_file_invalid")])
def test_bad_explicit_source_does_not_fall_back_or_start_et(tmp_path, monkeypatch, kind, reason):
    key_file = tmp_path / "configured.key"
    if kind == "empty":
        key_file.write_text(" \n", encoding="utf-8")
    if kind == "invalid":
        key_file.write_bytes(b"first\nsecond")
    monkeypatch.setenv("FMP_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("FMP_API_KEY", "unused-synthetic-fallback")
    def forbidden(*args, **kwargs):
        pytest.fail("invalid explicit credentials must not launch a child")
    monkeypatch.setattr(transport_module, "_run_bounded_json", forbidden)
    result = _transport(tmp_path)._et_result(request=_request(), limits=_limits())
    assert result["reason"] == reason
    assert result["provider_requests"] == 0 and result["provider_response_bytes"] == 0
    assert result["provider_usage_complete"] is True
    assert str(key_file) not in json.dumps(result)


@pytest.mark.parametrize("stream", ["stdout", "stderr", "payload"])
def test_child_secret_echo_is_rejected_without_exposing_or_rewriting_bytes(tmp_path, monkeypatch, stream):
    monkeypatch.delenv("FMP_API_KEY_FILE", raising=False)
    monkeypatch.setenv("FMP_API_KEY", SENTINEL)
    def run(*args, **kwargs):
        out, err, code = _failure()
        if stream == "stdout":
            out = out[:-1] + b',"detail":"' + SENTINEL.encode() + b'"}'
        elif stream == "payload":
            out = json.dumps({"status": "fetched", "provider_payload_base64":
                base64.b64encode(SENTINEL.encode()).decode()}).encode()
        else:
            err += SENTINEL.encode()
        return out, err, code
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    result = _transport(tmp_path)._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_credentials_leaked"
    assert SENTINEL not in json.dumps(result)
    assert result["retryable"] is False
    assert result["provider_started"] is (None if stream == "stderr" else True)
    assert result["provider_requests"] == (None if stream == "stderr" else 1)


def test_no_configured_key_remains_et_measured_missing_not_fabricated_auth(tmp_path, monkeypatch):
    monkeypatch.delenv("FMP_API_KEY_FILE", raising=False)
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    def run(command, *, env, **kwargs):
        assert "FMP_API_KEY" not in env
        out, _, code = _failure("provider_credentials_missing")
        usage = {"schema_version": "earnings-retrieval-usage/1", "request_id": "w07",
                 "usage_complete": True, "usage": {"requests_used": 0, "response_bytes_used": 0}}
        return out, json.dumps(usage).encode(), code
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    result = _transport(tmp_path)._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_credentials_missing"
    assert result["provider_requests"] == 0


def test_selected_ff_config_reuses_the_previously_configured_known_file(tmp_path, monkeypatch):
    config_dir = tmp_path / "configuration"
    config_dir.mkdir()
    config = config_dir / "company_wiki.json"
    config.write_text('{"schema_version":"1.0"}', encoding="utf-8")
    key = config_dir / "FMP_API_KEY.txt"
    key.write_text(SENTINEL, encoding="utf-8")
    transport = _transport(tmp_path)
    transport.config_path = config
    def run(command, *, env, input_bytes, **kwargs):
        assert bool(env.get("FMP_API_KEY") == SENTINEL)
        assert SENTINEL.encode() not in input_bytes
        return _failure()
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    result = transport._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_entitlement_required"
    assert result["provider_started"] is True


def test_configured_relative_file_resolves_against_selected_config_not_cwd(tmp_path, monkeypatch):
    directory = tmp_path / "configured"
    directory.mkdir()
    config = directory / "company_wiki.json"
    config.write_text('{"fmp_api_key_file":"keys/test.key"}', encoding="utf-8")
    key = directory / "keys" / "test.key"
    key.parent.mkdir()
    key.write_text(SENTINEL, encoding="utf-8")
    transport = _transport(tmp_path)
    transport.config_path = config
    env, credential = transport._et_environment()
    assert bool(credential == SENTINEL)
    assert bool(env.get("FMP_API_KEY") == SENTINEL)
    assert "FMP_API_KEY_FILE" not in env


@pytest.mark.parametrize("started", [None, False, True])
def test_usage_started_survives_companion_and_public_v2_serializer(started):
    from filing_fetch.transcripts.transcript_companion import resolve_companion_transcript
    from filing_fetch.transport.ff_v2_envelope import success_envelope
    from test_transcript_companion_transport import _request as companion_request, _filing
    class Port:
        def lookup_exact(self, **kwargs):
            return None
        def acquire_exact(self, **kwargs):
            return {"status": "provider_unavailable", "reason": "unsupported_market",
                    "provider_calls": 0, "provider_requests": None if started is None else int(started),
                    "provider_response_bytes": None if started is None else 0,
                    "provider_usage_complete": started is not None, "provider_started": started}
    filing = _filing()
    filing["download_events"] = 0
    result = resolve_companion_transcript(request=companion_request(), filing_handle=filing, transport=Port())
    assert result["provider_started"] is started
    envelope = success_envelope(companion_request(), filing, result, {"calls": 1, "downloads": 0})
    assert envelope["status"] == "source_candidate"
    assert envelope["transcript"]["provider_started"] is started
    assert envelope["filing"]["source_ref"] == filing["source_ref"]




def test_real_ff_config_loader_accepts_only_additive_credential_source_path(tmp_path):
    from filing_fetch.jobs.fetch_filing import load_company_wiki_root
    wiki = tmp_path / "wiki"
    (wiki / "config").mkdir(parents=True)
    (wiki / "config" / "source_catalog.yaml").write_text("fixture", encoding="utf-8")
    config = tmp_path / "company_wiki.json"
    config.write_text(json.dumps({"schema_version": "1.0", "company_wiki_root": str(wiki),
                                 "fmp_api_key_file": "keys/explicit.key"}), encoding="utf-8")
    assert load_company_wiki_root(config_path=config) == wiki.resolve()


@pytest.mark.parametrize("invalid", [None, {}, "", "  "])
def test_real_ff_config_loader_rejects_malformed_source_without_reading_keys(tmp_path, invalid):
    from filing_fetch.jobs.fetch_filing import load_company_wiki_root
    from filing_fetch.transport.filing_contracts import FilingFetchError
    config = tmp_path / "company_wiki.json"
    config.write_text(json.dumps({"schema_version": "1.0", "company_wiki_root": str(tmp_path),
                                 "fmp_api_key_file": invalid}), encoding="utf-8")
    with pytest.raises(FilingFetchError) as caught:
        load_company_wiki_root(config_path=config)
    assert caught.value.code == "config_error"


def test_config_doctor_and_runtime_accept_the_same_optional_source_field(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("w07_config_doctor",
        Path(__file__).resolve().parents[1] / "tools" / "config_doctor.py")
    doctor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor)
    wiki = tmp_path / "wiki"
    (wiki / "config").mkdir(parents=True)
    (wiki / "config" / "source_catalog.yaml").write_text(
        "schema_version: '1.0'\nreusable_root_kinds: [company_raw]\nroots: []\n", encoding="utf-8",
    )
    config = tmp_path / "company_wiki.json"
    payload = {"schema_version": "1.0", "company_wiki_root": str(wiki), "fmp_api_key_file": "keys/explicit.key"}
    config.write_text(json.dumps(payload), encoding="utf-8")
    problems, notes = doctor.diagnose(config)
    assert problems == []
    assert notes == []
    payload["fmp_api_key_file"] = {}
    config.write_text(json.dumps(payload), encoding="utf-8")
    problems, notes = doctor.diagnose(config)
    assert notes == []
    assert len(problems) == 1
    assert "fmp_api_key_file" in problems[0]


@pytest.mark.parametrize("status,reason", [("unsupported", "unsupported_market"),
    ("unsupported", "unsupported_exchange"),
    ("unavailable", "provider_credentials_file_unavailable"),
    ("unavailable", "provider_credentials_file_empty"),
    ("unavailable", "provider_credentials_file_invalid"),
    ("unavailable", "provider_credentials_rejected"),
    ("provider_error", "provider_credentials_leaked")])
def test_wire_validator_accepts_typed_capability_and_credential_failures(status, reason):
    from filing_fetch.transcripts.et_v2_contract import normalize_et_v2_result
    result = {"schema_version": "earnings-transcript-result/2", "request_id": "w07",
              "status": status, "error_code": reason, "provider": "fmp"}
    request = {"schema_version": "earnings-transcript-request/1", "request_id": "w07", "provider": "fmp"}
    validated = normalize_et_v2_result(result, request)
    assert validated["status"] == "provider_unavailable"
    assert validated["reason"] == reason



def _unicode_wire(value, key=SENTINEL):
    escaped = "".join("\\u%04x" % ord(char) for char in key)
    return json.dumps(value).replace(key, escaped).encode()


@pytest.mark.parametrize("location", ["reason", "object_key", "array", "provider_json", "duplicate_key"])
def test_decoded_credential_anywhere_rejects_original_preserves_clean_usage(tmp_path, monkeypatch, location):
    monkeypatch.setenv("FMP_API_KEY", SENTINEL)
    out, receipt, code = _failure()
    result = json.loads(out)
    if location == "reason":
        result["error_code"] = SENTINEL
    elif location == "object_key":
        result[SENTINEL] = "safe"
    elif location == "array":
        result["metadata"] = [{"nested": [SENTINEL]}]
    elif location == "provider_json":
        payload = _unicode_wire([{"nested": {SENTINEL: ["safe"]}}])
        result = {"status": "fetched", "provider_payload_base64": base64.b64encode(payload).decode()}
    elif location == "duplicate_key":
        out = _unicode_wire({"status": "provider_error", "detail": SENTINEL})[:-1] + b',"detail":"clean"}'
    if location != "duplicate_key":
        out = _unicode_wire(result)
    monkeypatch.setattr(transport_module, "_run_bounded_json", lambda *args, **kwargs: (out, receipt, code))
    result = _transport(tmp_path)._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_credentials_leaked"
    assert SENTINEL not in json.dumps(result)
    assert "provider_payload_base64" not in result
    assert result["provider_requests"] == 1
    assert result["provider_response_bytes"] == 12
    assert result["provider_usage_complete"] is True
    assert result["provider_started"] is True


@pytest.mark.parametrize("location", ["plain_detail", "escaped_detail", "escaped_counter_metadata", "duplicate_key"])
def test_contaminated_valid_receipt_cannot_claim_complete_measured_usage(tmp_path, monkeypatch, location):
    monkeypatch.setenv("FMP_API_KEY", SENTINEL)
    out, raw, code = _failure()
    receipt = json.loads(raw)
    if location == "escaped_counter_metadata":
        receipt["usage"]["exhausted"] = SENTINEL
    else:
        receipt["detail"] = SENTINEL
    contaminated = json.dumps(receipt).encode() if location == "plain_detail" else _unicode_wire(receipt)
    if location == "duplicate_key":
        contaminated = contaminated[:-1] + b',"detail":"clean"}'
    monkeypatch.setattr(transport_module, "_run_bounded_json", lambda *args, **kwargs: (out, contaminated, code))
    result = _transport(tmp_path)._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_credentials_leaked"
    assert SENTINEL not in json.dumps(result)
    assert result["provider_requests"] is None
    assert result["provider_response_bytes"] is None
    assert result["provider_started"] is None
    assert result["provider_usage_complete"] is False


def test_child_chosen_safe_looking_text_is_not_a_public_diagnostic_enum(tmp_path, monkeypatch):
    out, receipt, code = _failure("not_a_real_provider_error")
    monkeypatch.setattr(transport_module, "_run_bounded_json", lambda *args, **kwargs: (out, receipt, code))
    result = _transport(tmp_path)._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_unavailable"
    assert "not_a_real_provider_error" not in json.dumps(result)
    assert result["provider_requests"] == 1



@pytest.mark.parametrize("contaminated_receipt", [False, True])
def test_real_child_unicode_error_code_cannot_escape_public_reason(tmp_path, monkeypatch, contaminated_receipt):
    key = "w07syntheticAlphanumericCredential012345"
    monkeypatch.setenv("FMP_API_KEY", key)
    tool = tmp_path / "unicode_child.py"
    tool.write_text(
        "import json,os,sys\n"
        "r=json.loads(sys.stdin.read())\n"
        "key=os.environ['FMP_API_KEY']\n"
        "escaped=''.join('\\\\u%04x'%ord(c) for c in key)\n"
        "result={'schema_version':'earnings-transcript-result/2','request_id':r['request_id'],"
        "'provider':'fmp','status':'provider_error','error_code':key}\n"
        "print(json.dumps(result).replace(key,escaped))\n"
        "receipt={'schema_version':'earnings-retrieval-usage/1','request_id':r['request_id'],"
        "'usage_complete':True,'usage':{'requests_used':1,'response_bytes_used':12}}\n"
        f"contaminated={contaminated_receipt!r}\n"
        "if contaminated: receipt['detail']=key\n"
        "print(json.dumps(receipt).replace(key,escaped),file=sys.stderr)\n", encoding="utf-8")
    transport = transport_module.EarningsTranscriptsTransport(wiki_root=tmp_path,
        transcript_tool=tool, deadline=time.monotonic()+20)
    result = transport._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "provider_credentials_leaked"
    assert key not in json.dumps(result)
    assert result["provider_requests"] == (None if contaminated_receipt else 1)
    assert result["provider_started"] is (None if contaminated_receipt else True)
    assert result["provider_usage_complete"] is (not contaminated_receipt)


# MAIN: the public configured launch must work without per-run environment setup.
def _persistent_launch_config(tmp_path, *, tool_value=None):
    wiki = tmp_path / "wiki"
    (wiki / "config").mkdir(parents=True)
    (wiki / "config/source_catalog.yaml").write_text(
        "schema_version: '1.0'\nreusable_root_kinds: [company_raw]\nroots: []\n", encoding="utf-8",
    )
    tool = tmp_path / "tools" / "et.py"
    tool.parent.mkdir()
    tool.write_text(
        "import json, sys\n"
        "r=json.load(sys.stdin)\n"
        "print(json.dumps({'schema_version':'earnings-transcript-result/2',"
        "'request_id':r['request_id'],'status':'unsupported','provider':'fmp',"
        "'error_code':'unsupported_exchange'}))\n"
        "sys.stderr.write(json.dumps({'schema_version':'earnings-retrieval-usage/1',"
        "'request_id':r['request_id'],'usage_complete':True,'usage':"
        "{'requests_used':0,'response_bytes_used':0}})+'\\n')\n", encoding="utf-8")
    config = tmp_path / "company_wiki.json"
    config.write_text(json.dumps({"schema_version":"1.0", "company_wiki_root":str(wiki),
        "earnings_transcripts_tool":tool_value if tool_value is not None else "tools/et.py"}), encoding="utf-8")
    return wiki, tool, config


def test_persistent_tool_path_starts_real_child_without_launch_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("EARNINGS_TRANSCRIPTS_TOOL", raising=False)
    wiki, tool, config = _persistent_launch_config(tmp_path)
    transport = transport_module.EarningsTranscriptsTransport(wiki_root=wiki,
        config_path=config, deadline=time.monotonic()+20)
    assert transport.transcript_tool == tool.resolve()
    result = transport._et_result(request=_request(), limits=_limits())
    assert result["reason"] == "unsupported_exchange"
    assert result["provider_calls"] == 0 and result["provider_requests"] == 0
    assert result["provider_started"] is False and result["provider_usage_complete"] is True
    assert str(tool) not in json.dumps(result)


def test_persistent_tool_user_profile_token_uses_configured_profile(tmp_path, monkeypatch):
    monkeypatch.delenv("EARNINGS_TRANSCRIPTS_TOOL", raising=False)
    wiki, tool, config = _persistent_launch_config(tmp_path,
        tool_value="${USER_PROFILE}/tools/et.py")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    transport = transport_module.EarningsTranscriptsTransport(wiki_root=wiki,
        config_path=config, deadline=time.monotonic()+20)
    assert transport.transcript_tool == tool.resolve()


def test_explicit_tool_override_preserves_precedence_over_persistent_tool(tmp_path, monkeypatch):
    wiki, tool, config = _persistent_launch_config(tmp_path, tool_value="absent/et.py")
    monkeypatch.setenv("EARNINGS_TRANSCRIPTS_TOOL", str(tool))
    transport = transport_module.EarningsTranscriptsTransport(wiki_root=wiki,
        config_path=config, deadline=time.monotonic()+20)
    assert transport.transcript_tool == tool.resolve()


@pytest.mark.parametrize("tool_value,reason", [
    ("absent/et.py", "transcript_tool_unavailable"),
    ("${UNKNOWN}/et.py", "transcript_tool_config_invalid"),
])
def test_bad_persistent_tool_has_measured_pre_http_zero(tmp_path, monkeypatch, tool_value, reason):
    monkeypatch.delenv("EARNINGS_TRANSCRIPTS_TOOL", raising=False)
    wiki, _, config = _persistent_launch_config(tmp_path, tool_value=tool_value)
    def forbidden(*args, **kwargs):
        pytest.fail("unavailable configured tool must not start a child")
    monkeypatch.setattr(transport_module, "_run_bounded_json", forbidden)
    transport = transport_module.EarningsTranscriptsTransport(wiki_root=wiki,
        config_path=config, deadline=time.monotonic()+20)
    result = transport._et_result(request=_request(), limits=_limits())
    assert result["reason"] == reason
    assert result["provider_calls"] == 0 and result["provider_requests"] == 0
    assert result["provider_started"] is False and result["provider_usage_complete"] is True
    assert str(config) not in json.dumps(result)


def test_public_loader_and_doctor_accept_persistent_tool_without_reading_key(tmp_path):
    import importlib.util
    from filing_fetch.jobs.fetch_filing import load_company_wiki_root
    wiki, _, config = _persistent_launch_config(tmp_path)
    assert load_company_wiki_root(config_path=config) == wiki.resolve()
    spec=importlib.util.spec_from_file_location("main_launch_doctor",
        Path(__file__).resolve().parents[1]/"tools/config_doctor.py")
    doctor=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor)
    problems, notes = doctor.diagnose(config)
    assert problems == []
    assert notes == []


@pytest.mark.parametrize("invalid", [None, {}, "", "  "])
def test_public_loader_rejects_malformed_persistent_tool(tmp_path, invalid):
    from filing_fetch.jobs.fetch_filing import load_company_wiki_root
    from filing_fetch.transport.filing_contracts import FilingFetchError
    wiki, _, config = _persistent_launch_config(tmp_path)
    payload=json.loads(config.read_text(encoding="utf-8"))
    payload["earnings_transcripts_tool"]=invalid
    config.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(FilingFetchError) as error:
        load_company_wiki_root(config_path=config)
    assert error.value.code == "config_error"



@pytest.mark.parametrize("schema,diagnostic,reason", [
    ("earnings-transcript-result/2", "call_after_as_of", "call_after_as_of"),
    ("earnings-transcript-result/1", "publication_after_as_of", "publication_after_as_of"),
    ("earnings-transcript-result/2", None, "exact_transcript_missing"),
    ("earnings-transcript-result/1", None, "exact_transcript_missing"),
    ("earnings-transcript-result/2", "child_free_text_never_public", "exact_transcript_missing"),
    ("earnings-transcript-result/2", ["call_after_as_of"], "exact_transcript_missing"),
    ("earnings-transcript-result/2", "provider_deadline", "exact_transcript_missing"),
])
@pytest.mark.parametrize("usage_complete", [True, False])
def test_not_found_result_preserves_date_cause_without_claiming_provider_outage(
    tmp_path, monkeypatch, schema, diagnostic, reason, usage_complete,
):
    result = {"schema_version": schema, "request_id": "w07", "provider": "fmp",
              "status": "not_found", "fiscal_period": "2026-Q4", "candidate_count": 0}
    if diagnostic is not None:
        result["error_code"] = diagnostic
    usage = {"schema_version": "earnings-retrieval-usage/1", "request_id": "w07",
             "usage_complete": True, "usage": {"requests_used": 1, "response_bytes_used": 512}}
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return json.dumps(result).encode(), json.dumps(usage).encode() if usage_complete else b"", 0
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    # A synthetic environment seam; never resolve/read any host credential.
    transport = _transport(tmp_path)
    monkeypatch.setattr(transport, "_et_environment", lambda _provider: ({}, None))
    public = transport._et_result(request=_request(), limits=_limits())
    assert public["status"] == "not_found"
    assert public["reason"] == reason
    assert public["retryable"] is False
    assert len(calls) == 1
    assert public["provider_calls"] == 1
    assert public["provider_usage_complete"] is usage_complete
    assert public["provider_requests"] == (1 if usage_complete else None)
    assert public["provider_response_bytes"] == (512 if usage_complete else None)
    assert public["provider_started"] is (True if usage_complete else None)
    assert "child_free_text_never_public" not in json.dumps(public)
    assert "source_ref" not in public



@pytest.mark.parametrize("field,value,exit_code,reason", [
    ("request_id", "unrelated-request", 0, "provider_result_invalid"),
    ("schema_version", "earnings-transcript-result/3", 0, "provider_result_invalid"),
    ("schema_version", ["earnings-transcript-result/2"], 0, "provider_result_invalid"),
    ("schema_version", {"version": "earnings-transcript-result/2"}, 0, "provider_result_invalid"),
    ("provider", "unrelated-provider", 0, "provider_result_invalid"),
    ("fiscal_period", "2026-Q3", 0, "provider_result_invalid"),
    ("candidate_count", 1, 0, "provider_result_invalid"),
    ("candidate_count", True, 0, "provider_result_invalid"),
    ("candidate_count", "0", 0, "provider_result_invalid"),
    (None, None, 2, "provider_tool_failed"),
])
def test_not_found_envelope_cannot_claim_cutoff_for_unrelated_or_failed_child(
    tmp_path, monkeypatch, field, value, exit_code, reason,
):
    result = {"schema_version": "earnings-transcript-result/2", "request_id": "w07",
              "provider": "fmp", "status": "not_found", "fiscal_period": "2026-Q4",
              "candidate_count": 0, "error_code": "call_after_as_of"}
    if field is not None:
        result[field] = value
    receipt = {"schema_version": "earnings-retrieval-usage/1", "request_id": "w07",
               "usage_complete": True, "usage": {"requests_used": 1, "response_bytes_used": 512}}
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return json.dumps(result).encode(), json.dumps(receipt).encode(), exit_code
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    transport = _transport(tmp_path)
    monkeypatch.setattr(transport, "_et_environment", lambda _provider: ({}, None))
    public = transport._et_result(request=_request(), limits=_limits())
    assert public["status"] == "provider_unavailable"
    assert public["reason"] == reason
    assert public["retryable"] is False
    assert public["provider_requests"] == 1
    assert public["provider_response_bytes"] == 512
    assert public["provider_usage_complete"] is True
    assert public["provider_started"] is True
    assert public["provider_calls"] == 1
    assert "call_after_as_of" not in json.dumps(public)
    assert "source_ref" not in public
    assert len(calls) == 1


@pytest.mark.parametrize("stdout", [b"{broken-json", b"[]", b"null"])
def test_malformed_stdout_preserves_independently_verified_usage(
    tmp_path, monkeypatch, stdout,
):
    receipt = {"schema_version": "earnings-retrieval-usage/1", "request_id": "w07",
               "usage_complete": True,
               "usage": {"requests_used": 1, "response_bytes_used": 987}}
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return stdout, json.dumps(receipt).encode("utf-8"), 0
    monkeypatch.setattr(transport_module, "_run_bounded_json", run)
    transport = _transport(tmp_path)
    monkeypatch.setattr(transport, "_et_environment", lambda _provider: ({}, None))
    public = transport._et_result(request=_request(), limits=_limits())
    assert public["status"] == "provider_unavailable"
    assert public["reason"] == "provider_result_invalid"
    assert public["provider_requests"] == 1
    assert public["provider_response_bytes"] == 987
    assert public["provider_usage_complete"] is True
    assert public["provider_started"] is True
    assert public["provider_calls"] == 1
    assert public["retryable"] is False
    assert "source_ref" not in public
    assert len(calls) == 1


def test_native_transcript_acquisition_has_no_company_wiki_import(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    child = tmp_path / "native_transcript.py"
    child.write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "assert request['ticker'] == 'OTHER' and request['exchange'] == 'nasdaq'\n"
        "assert request['max_response_bytes'] == 7000\n"
        "assert request['timeout_seconds'] == 5\n"
        "print(json.dumps({'schema_version': 'earnings-transcript-result/2', "
        "'status': 'not_found', 'request_id': request['request_id'], "
        "'provider': 'fmp', 'fiscal_period': '2025-Q3', 'candidate_count': 0}))\n"
        "print(json.dumps({'schema_version': 'earnings-retrieval-usage/1', "
        "'request_id': request['request_id'], 'usage_complete': True, "
        "'usage': {'requests_used': 1, 'response_bytes_used': 17}}), file=sys.stderr)\n",
        encoding="utf-8",
    )
    script = r"""
from importlib.abc import MetaPathFinder
import os
from pathlib import Path
import sys

blocked = {"filing_fetch.transport.ff_company_wiki_connection", "company_wiki",
           "filing_fetch.jobs.ff_job_runner"}
class Boundary(MetaPathFinder):
    def find_spec(self, name, *args):
        if name in blocked or any(name.startswith(item + ".") for item in blocked):
            raise AssertionError("CWP_OR_RUNNER_IMPORTED:" + name)
        return None
sys.meta_path.insert(0, Boundary())
try:
    import filing_fetch.transport.ff_company_wiki_connection as ff_company_wiki_connection
except AssertionError as exc:
    assert str(exc) == "CWP_OR_RUNNER_IMPORTED:filing_fetch.transport.ff_company_wiki_connection"
else:
    raise AssertionError("The import blocker did not execute")

from filing_fetch.transcripts.ff_et_process import TranscriptProcess

process = TranscriptProcess(
    tool_location=(Path(sys.argv[1]), "transcript_tool_unavailable"),
    remaining=lambda: 60.0, environment=lambda: (dict(os.environ), None),
)
value = process.fetch(
    request={"request_id": "native-et-port", "provider": "fmp", "security_id": "OTHER", "exchange": "NASDAQ",
             "fiscal_year": 2025, "fiscal_quarter": 3, "as_of_date": "2025-12-01"},
    limits={"max_bytes": 7000, "timeout_seconds": 5, "max_cost_usd": "0.00"},
)
assert value["status"] == "not_found"
assert value["provider_requests"] == 1 and value["provider_response_bytes"] == 17
assert process.usage["provider_usage_complete"] is True
assert not blocked.intersection(sys.modules)
"""
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.delenv("FMP_API_KEY_FILE", raising=False)
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(child)],
        cwd=tmp_path, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("change", [{"request_id":"other"}, {"provider":"other_provider"}])
def test_unrelated_failure_cannot_offer_retry_for_measured_usage(tmp_path, monkeypatch, change):
    transport = _transport(tmp_path)
    raw, receipt, code = _failure("provider_http_503")
    result = dict(json.loads(raw), status="provider_error", **change)
    monkeypatch.setattr(transport_module, "_run_bounded_json",
                        lambda *a, **kw: (json.dumps(result).encode(), receipt, code))
    actual = transport._et_result(request=_request(), limits=_limits())
    assert actual["reason"] == "provider_result_invalid" and actual["retryable"] is False
    assert actual["provider_calls"] == actual["provider_requests"] == 1 and actual["provider_started"]


def test_disabled_description_does_not_erase_measured_provider_activity(tmp_path, monkeypatch):
    transport = _transport(tmp_path)
    measured = _failure("provider_disabled")
    monkeypatch.setattr(transport_module, "_run_bounded_json", lambda *a, **kw: measured)
    actual = transport._et_result(request=_request(), limits=_limits())
    assert actual["provider_calls"] == actual["provider_requests"] == 1 and actual["provider_started"]
    assert actual["reason"] == "provider_disabled" and actual["retryable"] is False

def test_untagged_error_remains_visible_but_cannot_authorize_a_second_request(tmp_path, monkeypatch):
    transport = _transport(tmp_path)
    raw, receipt, code = _failure("provider_http_503")
    error = json.loads(raw)
    error.update(status="provider_error")
    del error["request_id"]
    monkeypatch.setattr(transport_module, "_run_bounded_json",
                        lambda *a, **kw: (json.dumps(error).encode(), receipt, code))
    actual = transport._et_result(request=_request(), limits=_limits())
    assert actual["reason"] == "provider_http_503" and actual["retryable"] is False
    assert actual["provider_requests"] == 1
