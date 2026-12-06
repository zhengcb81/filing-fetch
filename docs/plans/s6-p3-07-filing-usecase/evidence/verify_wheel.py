"""Verify the built filing-fetch wheel from an empty directory against a local loopback fixture.

Three ways of running the published short-filing command are driven through
the same scenarios, each in its own fresh fixture root (a loopback company-wiki
stand-in plus the transcript-tool fixture; no network, no provider, no real
company-wiki, no production config, minimal environment, empty cwd):

    wheel-console    <venv>/Scripts/filing-fetch            (installed console script)
    wheel-module     <venv>/Scripts/python -I -m filing_fetch (isolated module start)
    checkout-entry   python -B <checkout>/scripts/fetch_filing.py (the old file CLI)

The wheel-console run is asserted on the card's invariants (pure reuse is
zero-download, an explicit miss downloads exactly once and is then reused,
a wrong-period identity never reuses a nearby original, truncation and
over-limit failures are explainable machine errors, the transcript chain
keeps its bounded request and the same original SHA).  The other two runs
are then compared with it: identical public JSON, exit codes and producer
calls (operation order, argv, stdin bytes).

Usage:
    python verify_wheel.py --venv-python <venv>/Scripts/python.exe \
        --console-script <venv>/Scripts/filing-fetch.exe [--output out.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent
CHECKOUT = EVIDENCE.parents[3]
FIXTURES = CHECKOUT / "tests" / "fixtures" / "public_operation_isolation"
SCRATCH = Path(os.environ.get("FF_VERIFY_SCRATCH", "C:/Temp/s6a"))
WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LIMITS = {"max_bytes": 5_000_000, "timeout_seconds": 30, "max_cost_usd": "1.00"}
TRANSCRIPT_SHA = hashlib.sha256(
    b'{"symbol":"AMD","period":"Q3","year":2026,'
    b'"content":"fixture transcript body"}'
).hexdigest()


def v2(*, kind="annual_report", year=2025, intent="reuse_only", limits=None,
       companion=None, **changes) -> dict:
    request = {
        "schema_version": "2.0", "company_query": "AMD", "market": "US",
        "document_kind": kind, "mode": "exact", "fiscal_year": year,
        "as_of_date": "2026-07-18", "filing_intent": intent,
    }
    if limits is not None:
        request["acquisition_limits"] = dict(limits)
    if companion is not None:
        request["companion_transcript"] = companion
    request.update(changes)
    return request


def isolated_environment(root: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"COMSPEC", "PATH", "PATHEXT", "SYSTEMDRIVE", "SYSTEMROOT", "WINDIR"}}
    home, temp = root / "home", root / "tmp"
    roaming, local = home / "AppData" / "Roaming", home / "AppData" / "Local"
    for path in (home, temp, roaming, local, root / "feedback", root / "feedback-state"):
        path.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home), USERPROFILE=str(home), APPDATA=str(roaming), LOCALAPPDATA=str(local),
        TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp),
        RESEARCH_FEEDBACK_DIR=str(root / "feedback"),
        RESEARCH_FEEDBACK_STATE_ROOT=str(root / "feedback-state"),
        MBFF_CALL_LOG=str(root / "calls.jsonl"),
    )
    return env


class Fixture:
    """One isolated deployment root for one runner."""

    def __init__(self, runner: str, name: str, child_python: str, *, args) -> None:
        self.runner, self.args = runner, args
        self.root = Path(tempfile.mkdtemp(prefix=f"ff-verify-{name}-", dir=SCRATCH))
        self.name = name
        for directory in ("service", "et-tools", "wiki", "empty-cwd"):
            (self.root / directory).mkdir()
        self.producer = self.root / "service" / "loopback_producer.py"
        shutil.copyfile(EVIDENCE / "loopback_producer.py", self.producer)
        self.et_tool = self.root / "et-tools" / "transcript_tool.py"
        shutil.copyfile(FIXTURES / "transcript_tool.py", self.et_tool)
        prefix = [child_python, "-B", str(self.producer), str(self.root)]
        commands = {operation: [*prefix, operation] for operation in (
            "catalog", "query", "local_prepare", "open", "transcript_import",
        )}
        self.config = self.root / "company_wiki.json"
        self.config.write_text(json.dumps({
            "schema_version": "1.0",
            "connection": {"cwd": str(self.root / "wiki"), "commands": commands},
            "earnings_transcripts_tool": str(self.et_tool),
        }, ensure_ascii=False), encoding="utf-8")
        self.env = isolated_environment(self.root)
        self.log = self.root / "calls.jsonl"

    def reset(self, scenario: dict) -> None:
        """New scenario and a clean producer: no downloads yet, empty call log."""
        state = self.root / "state.json"
        if state.exists():
            state.unlink()
        self.scenario(scenario)
        if self.log.exists():
            self.log.unlink()

    def scenario(self, scenario: dict) -> None:
        """Change the producer's replies while keeping its accumulated state."""
        (self.root / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")

    def downloads(self) -> int:
        state = self.root / "state.json"
        return json.loads(state.read_text(encoding="utf-8")).get("downloads", 0) if state.exists() else 0

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def ops(self) -> list[str]:
        return [f"{call['operation']}:{call['subcommand']}" if call.get("subcommand")
                else call["operation"] for call in self.calls()]

    def run(self, request: dict, *, extra: list[str] | None = None, timeout: float = 90) -> dict:
        command = [*self.args, "--config", str(self.config), "--jobs-dir", str(self.root / "jobs"),
                   "--timeout-seconds", "60", *(extra or [])]
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
        started = time.monotonic()
        completed = subprocess.run(
            command, input=payload, capture_output=True, cwd=str(self.root / "empty-cwd"),
            env=self.env, creationflags=WINDOW_FLAGS, timeout=timeout, check=False,
        )
        elapsed = time.monotonic() - started
        stdout = completed.stdout.decode("utf-8", "replace")
        try:
            out = json.loads(stdout)
        except ValueError:
            out = {"_raw_stdout": stdout[:400]}
        assert sorted(os.listdir(self.root / "empty-cwd")) == [], "the command wrote into its cwd"
        return {
            "exit": completed.exitcode if hasattr(completed, "exitcode") else completed.returncode,
            "out": out, "stderr": completed.stderr.decode("utf-8", "replace")[-400:],
            "elapsed_seconds": round(elapsed, 2), "ops": self.ops(), "calls": self.calls(),
            "producer_downloads": self.downloads(),
        }


def _filing(result: dict) -> dict:
    return result["out"].get("filing", {})


def _argv(result: dict, operation: str, subcommand: str | None = None) -> list[str]:
    for call in result["calls"]:
        if call["operation"] == operation and (subcommand is None or call.get("subcommand") == subcommand):
            return call["argv"]
    raise AssertionError(f"no producer call {operation}:{subcommand} in {result['ops']}")


def check(condition: bool, label: str, failures: list[str]) -> None:
    if not condition:
        failures.append(label)


SCENARIOS: list[tuple[str, object]] = []


def scenario(function):
    SCENARIOS.append((function.__name__, function))
    return function


@scenario
def s1_reuse_only_is_zero_download(f: Fixture, failures: list[str]) -> dict:
    f.reset({"query": "found"})
    result = f.run(v2())
    check(result["exit"] == 0 and result["out"].get("status") == "source_candidate", "exit/status", failures)
    check(result["out"].get("downloads") == 0 and _filing(result).get("download_events") == 0, "zero download", failures)
    check(_filing(result).get("resolution_outcome") == "reused_existing", "reused_existing", failures)
    check(result["ops"] == ["catalog:identify", "query"], f"ops {result['ops']}", failures)
    check(not any("--allow-download" in call["argv"] for call in result["calls"]), "no download flag", failures)
    return {"result": result}


@scenario
def s3_explicit_miss_downloads_once_then_reuses(f: Fixture, failures: list[str]) -> dict:
    f.reset({"query": "not_found", "ensure": "downloaded_new"})
    first = f.run(v2(kind="quarterly_report", intent="fetch_if_missing", limits=LIMITS))
    check(first["exit"] == 0 and _filing(first).get("resolution_outcome") == "downloaded_new", "downloaded_new", failures)
    check(_filing(first).get("download_events") == 1 and first["out"].get("downloads") == 1, "one download", failures)
    check(first["ops"] == ["catalog:identify", "catalog:ensure"], f"ops {first['ops']}", failures)
    ensure = _argv(first, "catalog", "ensure")
    for flag, value in (("--allow-download", None), ("--source-ref-v2", None),
                        ("--max-download-bytes", "5000000"), ("--max-download-seconds", "30"),
                        ("--max-download-cost-usd", "1.00")):
        check(flag in ensure and (value is None or ensure[ensure.index(flag) + 1] == value),
              f"ensure argv {flag}", failures)
    check(first["producer_downloads"] == 1, "producer downloaded once", failures)
    # Same producer state: the original is now indexed, the next lookup reuses it.
    f.scenario({"query": "found_quarterly"})
    if f.log.exists():
        f.log.unlink()
    second = f.run(v2(kind="quarterly_report"))
    check(second["exit"] == 0 and _filing(second).get("resolution_outcome") == "reused_existing", "reused after download", failures)
    check(second["out"].get("downloads") == 0 and second["ops"] == ["catalog:identify", "query"], "second is reuse", failures)
    check(_filing(second)["source_ref"]["content_sha256"] == _filing(first)["source_ref"]["content_sha256"],
          "same original sha", failures)
    check(second["producer_downloads"] == 1, "still exactly one download", failures)
    return {"first": first, "second": second}


@scenario
def s4_wrong_period_identity_and_ambiguity_reuse_nothing(f: Fixture, failures: list[str]) -> dict:
    f.reset({"query": "not_found", "local_prepare": "blocked"})
    wrong = f.run(v2(year=1999))
    annual_sha = hashlib.sha256(b"isolated metadata-only source").hexdigest()
    check(wrong["exit"] == 2 and wrong["out"].get("status") == "source_blocked", "wrong period blocked", failures)
    check("source_ref" not in _filing(wrong) and annual_sha not in json.dumps(wrong["out"]), "no nearby original", failures)
    check(_filing(wrong).get("retryable") is False and wrong["out"].get("downloads") == 0, "not retryable, zero download", failures)
    f.reset({"identity": "ambiguous"})
    ambiguous = f.run(v2())
    check(ambiguous["exit"] == 2 and ambiguous["out"].get("status") == "identity_error", "ambiguous identity", failures)
    check(len(_filing(ambiguous).get("candidates", [])) == 2, "two identity candidates", failures)
    check(ambiguous["ops"] == ["catalog:identify"], f"stops before source resolution {ambiguous['ops']}", failures)
    return {"wrong_period": wrong, "ambiguous": ambiguous}


@scenario
def s5_truncation_is_an_explainable_machine_error(f: Fixture, failures: list[str]) -> dict:
    f.reset({"faults": {"catalog.identify": "huge_output"}})
    over = f.run(v2(), timeout=150)
    check(over["exit"] == 2 and over["out"].get("status") == "upstream_error", "over cap status", failures)
    check(_filing(over).get("upstream_cause", {}).get("code") == "producer_output_exceeded", "over cap cause", failures)
    check(over["out"].get("calls") == 1 and over["out"].get("downloads") == 0, "over cap counts", failures)
    f.reset({"faults": {"catalog.identify": "truncated_json"}})
    cut = f.run(v2())
    # A cut-off producer reply is a schema failure: fail-closed, not retryable.
    check(cut["exit"] == 2 and cut["out"].get("status") == "fatal", "truncated status", failures)
    check(_filing(cut).get("upstream_cause", {}).get("code") == "invalid_producer_schema", "truncated cause", failures)
    check("stdout is not JSON" in _filing(cut).get("reason", ""), "truncated reason", failures)
    check(_filing(cut).get("stage") == "identify" and _filing(cut).get("retryable") is False, "truncated stage", failures)
    check(cut["out"].get("downloads") == 0, "truncated zero download", failures)
    return {"over_cap": over, "truncated_json": cut}


@scenario
def s6_over_limit_deadline_and_request_limits(f: Fixture, failures: list[str]) -> dict:
    f.reset({"faults": {"query": "hang"}})
    late = f.run(v2(), extra=["--timeout-seconds", "4"], timeout=60)
    check(late["exit"] == 2 and late["out"].get("status") == "upstream_error", "deadline status", failures)
    check(_filing(late).get("upstream_cause", {}).get("code") == "producer_deadline_exceeded", "deadline cause", failures)
    check(late["elapsed_seconds"] < 40 and late["out"].get("downloads") == 0, "bounded in time", failures)
    f.reset({"query": "found"})
    invalid = f.run(v2(intent="fetch_if_missing", limits={**LIMITS, "max_bytes": -1}))
    check(invalid["exit"] == 2 and invalid["out"].get("status") == "request_error", "invalid limits named", failures)
    check(invalid["ops"] == [], "invalid limits dispatch nothing", failures)
    return {"deadline": late, "invalid_limits": invalid}


@scenario
def s7_local_prepare_budget_is_visible_and_blocks_download(f: Fixture, failures: list[str]) -> dict:
    f.reset({"query": "not_found", "local_prepare": "budget_exceeded"})
    result = f.run(v2())
    # An exhausted local read budget is an upstream failure with zero downloads.
    check(result["exit"] == 2 and result["out"].get("status") == "upstream_error", "budget status", failures)
    check(_filing(result).get("upstream_cause", {}).get("code") == "budget_exceeded", "budget cause", failures)
    check(_filing(result).get("stage") == "local_prepare", "local_prepare stage", failures)
    check("local_preparation_observation" in result["out"], "local observation", failures)
    check(result["ops"] == ["catalog:identify", "query", "local_prepare"], f"ops {result['ops']}", failures)
    check(result["out"].get("downloads") == 0, "zero download", failures)
    return {"result": result}


@scenario
def s8_transcript_chain_keeps_bounded_request_and_original_sha(f: Fixture, failures: list[str]) -> dict:
    companion = {"intent": "fetch_if_missing", "fiscal_year": 2026, "fiscal_quarter": 3,
                 "acquisition_limits": {"max_bytes": 1_000_000, "timeout_seconds": 10, "max_cost_usd": "0.00"}}
    f.reset({"query": "found"})
    result = f.run(v2(companion=companion))
    transcript = result["out"].get("transcript", {})
    check(result["exit"] == 0 and transcript.get("status") == "downloaded", "transcript downloaded", failures)
    check(transcript.get("source_ref", {}).get("content_sha256") == TRANSCRIPT_SHA, "same original sha", failures)
    expected = ["catalog:identify", "query", "query", "et_tool", "transcript_import"]
    check(result["ops"] == expected, f"ops {result['ops']}", failures)
    tool = result["calls"][3]
    check(tool["argv"] == ["--request-stdin", "--include-source-payload", "--report-usage"], "et argv", failures)
    # The bounded request carries the companion's ceilings as flat fields.
    sent = tool["stdin"]
    check(sent.get("max_response_bytes") == 1_000_000 and sent.get("max_body_bytes") == 1_000_000, "bounded bytes", failures)
    check(sent.get("timeout_seconds") == 10 and sent.get("max_cost_usd") == "0.00", "bounded time and fee", failures)
    # G8 retired the "download_authorized" launch flag: the companion's intent
    # is carried by its own intent/provider fields, never by an authorization
    # bit the tool could read as a go-ahead. Assert its absence, not its value.
    check("download_authorized" not in sent, "no download authorization flag", failures)
    imported = result["calls"][4]["stdin"]
    check(imported.get("schema_version") == "company-wiki-transcript-import-request/2"
          and imported.get("candidate", {}).get("document_kind") == "investor_call_transcript", "import request", failures)
    check(result["out"].get("downloads") == 0, "filing stays zero-download", failures)
    return {"result": result}


def _normalise(value, replacements: list[tuple[str, str]]):
    if isinstance(value, dict):
        return {key: _normalise(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalise(item, replacements) for item in value]
    if isinstance(value, str):
        for old, new in replacements:
            value = value.replace(old, new)
        return value
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv-python", required=True)
    parser.add_argument("--console-script", required=True)
    parser.add_argument("--output", default=str(EVIDENCE / "wheel-verification.json"))
    arguments = parser.parse_args()
    venv_python = str(Path(arguments.venv_python).resolve())
    runners = {
        "wheel-console": [str(Path(arguments.console_script).resolve())],
        "wheel-module": [venv_python, "-I", "-m", "filing_fetch"],
        "checkout-entry": [sys.executable, "-B", str(CHECKOUT / "scripts" / "fetch_filing.py")],
    }
    report: dict = {"runners": {name: command for name, command in runners.items()}, "scenarios": {},
                    "comparisons": {}, "failures": []}
    captured: dict[str, dict[str, dict]] = {name: {} for name in runners}
    for name, command in runners.items():
        fixture = Fixture(name, name, venv_python, args=command)
        captured[name]["__fixture__"] = {"root": str(fixture.root)}
        for scenario_name, function in SCENARIOS:
            failures: list[str] = []
            captured[name][scenario_name] = function(fixture, failures)
            if name == "wheel-console":
                report["scenarios"][scenario_name] = {"ok": not failures, "failures": failures}
                report["failures"].extend(f"{scenario_name}: {item}" for item in failures)
    # The three ways of starting the command must agree on the public wire.
    def comparable(runner: str) -> dict:
        """The public wire with run-specific facts removed.

        Removed as non-semantic: elapsed time, process ids, interpreter and
        fixture paths, and the remaining-deadline seconds the request carries
        into local_prepare (that stdin hash is recomputed over the rest).
        """
        fixture_root = captured[runner]["__fixture__"]["root"]
        replacements = [(fixture_root, "<ROOT>"), (fixture_root.replace("\\", "/"), "<ROOT>")]
        wire = {}
        for scenario_name, labeled in captured[runner].items():
            if scenario_name.startswith("__"):
                continue
            normalised = {}
            for label, result in labeled.items():
                copy = json.loads(json.dumps(result, ensure_ascii=False))
                copy.pop("elapsed_seconds", None)
                limits = (copy["out"].get("local_preparation_observation") or {}).get("local_read_limits")
                if isinstance(limits, dict) and "timeout_seconds" in limits:
                    limits["timeout_seconds"] = "<remaining>"
                for call in copy["calls"]:
                    for field in ("pid", "executable", "cwd", "full_argv", "scenario", "pythonpath"):
                        call.pop(field, None)
                    stdin = call.get("stdin")
                    if (isinstance(stdin, dict) and isinstance(stdin.get("limits"), dict)
                            and "timeout_seconds" in stdin["limits"]):
                        stdin["limits"]["timeout_seconds"] = "<remaining>"
                        call["stdin_sha256"] = "normalised:" + hashlib.sha256(json.dumps(
                            stdin, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
                normalised[label] = _normalise(copy, replacements)
            wire[scenario_name] = normalised
        return wire

    wires = {name: comparable(name) for name in runners}
    base = wires["wheel-console"]
    for other in ("wheel-module", "checkout-entry"):
        equal = base == wires[other]
        report["comparisons"][f"wheel-console == {other}"] = "EQUAL" if equal else "DIFF"
        if not equal:
            report["failures"].append(f"wheel-console differs from {other}")
    for name in runners:
        report["runners"][name + " (fixture)"] = captured[name]["__fixture__"]["root"]
    report["ok"] = not report["failures"]
    for scenario_name, summary in report["scenarios"].items():
        print(f"{scenario_name}: {'ok' if summary['ok'] else summary['failures']}")
    for label, verdict in report["comparisons"].items():
        print(f"{label}: {verdict}")
    Path(arguments.output).write_text(json.dumps(
        {**report, "wire": wires}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("verify-wheel:", "PASS" if report["ok"] else "FAIL", "->", arguments.output)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
