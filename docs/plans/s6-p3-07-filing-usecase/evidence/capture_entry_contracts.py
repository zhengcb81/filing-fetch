"""Freeze the real fetch_filing CLI wire contracts (reuse / miss / error).

Drives the published entry ``python scripts/fetch_filing.py`` as a real
subprocess against a hermetic IsolatedWiki (pinned CWP code, synthetic
documents, noop acquisition adapters) so every external provider request
and fee is zero.  Each scenario writes one evidence bundle:

    evidence/entry-contracts/<scenario>.json = {
        scenario, request, extra_args, exit_code, stdout, stderr
    }

Run again with ``--post`` after the src/filing_fetch layering; the runner
compares the two bundle sets pairwise for JSON equality (after masking the
per-run temporary wiki root path).  Any byte difference is a public-contract
regression this card must explain.

Usage:
    COMPANY_WIKI_REPO=<pinned cwp checkout> python capture_entry_contracts.py \
        [--post]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(SKILL_ROOT / "tests"))

from e2e_support.cwp_runtime import isolated_environment, run_quiet  # noqa: E402
from e2e_support.isolated_wiki import (  # noqa: E402
    IsolatedWiki,
    _synthetic_security_master,
    cleanup_temporary,
)

AS_OF = "2026-07-31"
ROOT_MASK = "<WIKI_ROOT>"


def _v2_request(**changes: object) -> dict:
    request = {
        "schema_version": "2.0", "company_query": "宁德时代", "market": "CN",
        "document_kind": "annual_report", "mode": "exact", "fiscal_year": 2024,
        "as_of_date": AS_OF, "filing_intent": "reuse_only",
    }
    request.update(changes)
    return request


def _v1_request(**changes: object) -> dict:
    request = {
        "schema_version": "1.1", "company_query": "宁德时代", "market": "CN",
        "document_kind": "annual_report", "fiscal_year": 2024,
        "as_of_date": AS_OF,
    }
    request.update(changes)
    return request


def _ambiguous_master(wiki: IsolatedWiki) -> None:
    """Two CN records share one alias: identity must fail with candidates."""
    baseline = _synthetic_security_master("cn")["records"][0]
    payload = _synthetic_security_master("cn")
    payload["records"] = [
        dict(baseline, aliases=["万科"], canonical_name="深圳万科股份", security_id="000002",
             ticker="000002", source_record_id="synthetic-vi"),
        dict(baseline, aliases=["万科"], canonical_name="广州万科股份", security_id="000004",
             ticker="000004", source_record_id="synthetic-vii"),
    ]
    payload["record_count"] = len(payload["records"])
    master = wiki.catalog_dir / "security_master" / "cn.json"
    master.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    wiki.scan()


def _build_scenarios() -> list[dict]:
    """One dict per scenario; `setup` runs on a fresh wiki before the call."""
    return [
        {
            "scenario": "v2_reuse_cn",
            "request": _v2_request(),
            "setup": "seed_all",
        },
        {
            "scenario": "v1_reuse_cn",
            "request": _v1_request(),
            "setup": "seed_all",
        },
        {
            "scenario": "v2_scope_mismatch_year",
            "request": _v2_request(fiscal_year=1999),
            "setup": "seed_all",
        },
        {
            "scenario": "v1_not_found_quarterly",
            "request": _v1_request(document_kind="quarterly_report"),
            "setup": "seed_all",
        },
        {
            "scenario": "v2_identity_ambiguous",
            "request": _v2_request(company_query="万科"),
            "setup": "ambiguous",
        },
        {
            "scenario": "v2_fetch_if_missing_quarterly",
            "request": _v2_request(
                document_kind="quarterly_report", filing_intent="fetch_if_missing",
                acquisition_limits={"max_bytes": 50_000, "timeout_seconds": 20,
                                    "max_cost_usd": "0"},
            ),
            "setup": "seed_all",
        },
        {
            "scenario": "v1_allow_download_quarterly",
            "request": _v1_request(document_kind="quarterly_report"),
            "extra_args": ["--allow-download"],
            "setup": "seed_all",
        },
        {
            "scenario": "v2_request_error_missing_as_of",
            "request": {key: value for key, value in _v2_request().items()
                        if key != "as_of_date"},
            "setup": "seed_all",
        },
        {
            "scenario": "v1_deadline_exhausted",
            "request": _v1_request(),
            "timeout": 0.001,
            "setup": "seed_all",
        },
        {
            "scenario": "v2_hk_legacy_sidecar_no_fiscal_year",
            "request": _v2_request(company_query="腾讯", market="HK", fiscal_year=2024),
            "setup": "seed_all",
        },
        {
            "scenario": "v2_fatal_missing_security_master",
            "request": _v2_request(company_query="Apple", market="US"),
            "setup": "no_master",
        },
    ]


def _mask(text: str, root: Path) -> str:
    masked = text.replace(str(root), ROOT_MASK).replace(root.as_posix(), ROOT_MASK)
    # The isolated wiki lives under a per-run temporary directory whose random
    # suffix also reaches the legacy handle path; one mask for every run.
    return re.sub(r"ff-contract-[A-Za-z0-9_]+-[A-Za-z0-9_]{8}", "ff-contract-<RUN>", masked)


# Fields that legitimately change on every run. Each one is shape-checked
# before it is masked, so masking can never hide a structural change.
_HEX64 = re.compile(r"[0-9a-f]{64}")
_ISO_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_RUN_ROOT = re.compile(r"^.*?\\companies\\\\?", re.IGNORECASE)


def _shape_ok(path: tuple[str, ...], value: object) -> bool:
    if path == ("stdout", "handle", "resolution_envelope", "policy_hash"):
        return isinstance(value, str) and _HEX64.fullmatch(value) is not None
    if path == ("stdout", "handle", "retrieved_at"):
        return isinstance(value, str) and _ISO_UTC.fullmatch(value) is not None
    if path == ("stdout", "handle", "canonical_path"):
        # An absolute path under the run root; what follows companies\ stays.
        return isinstance(value, str) and _RUN_ROOT.search(value) is not None
    return isinstance(value, float) and value > 0


def _normalise(bundle: dict) -> tuple[dict, list[str]]:
    """Return the bundle with run-specific facts replaced by stable tokens."""
    masked: list[str] = []
    stdout = bundle.get("stdout")
    if not isinstance(stdout, dict):
        return bundle, masked
    handle = stdout.get("handle")
    if isinstance(handle, dict):
        for path, token in (
            (("stdout", "handle", "resolution_envelope", "policy_hash"), "<sha256 over the run root>"),
            (("stdout", "handle", "retrieved_at"), "<scan timestamp>"),
        ):
            node = bundle
            for key in path[:-1]:
                node = node.get(key) if isinstance(node, dict) else None
                if node is None:
                    break
            if isinstance(node, dict) and path[-1] in node:
                if not _shape_ok(path, node[path[-1]]):
                    raise AssertionError(f"volatile field lost its shape: {path} = {node[path[-1]]!r}")
                node[path[-1]] = token
                masked.append(".".join(path[1:]))
        if "canonical_path" in handle:
            if not _shape_ok(("stdout", "handle", "canonical_path"), handle["canonical_path"]):
                raise AssertionError(f"handle.canonical_path lost its shape: {handle['canonical_path']!r}")
            # Keep the reused original's identity below the run root.
            handle["canonical_path"] = "<RUN>" + handle["canonical_path"][
                handle["canonical_path"].lower().index("\\companies\\"):]
            masked.append("handle.canonical_path (run root only)")
    observation = stdout.get("local_preparation_observation")
    if isinstance(observation, dict):
        limits = observation.get("local_read_limits")
        if isinstance(limits, dict) and "timeout_seconds" in limits:
            if not _shape_ok((), limits["timeout_seconds"]):
                raise AssertionError("local_read_limits.timeout_seconds lost its shape")
            limits["timeout_seconds"] = "<remaining>"
            masked.append("local_preparation_observation.local_read_limits.timeout_seconds")
        for operation in observation.get("operations") or []:
            consumed = (operation.get("consumed") or {}) if isinstance(operation, dict) else {}
            op_limits = (operation.get("limits") or {}) if isinstance(operation, dict) else {}
            if "elapsed_seconds" in consumed:
                if not _shape_ok((), consumed["elapsed_seconds"]) and consumed["elapsed_seconds"] != 0:
                    raise AssertionError("consumed.elapsed_seconds lost its shape")
                consumed["elapsed_seconds"] = "<elapsed>"
                masked.append("local_preparation_observation.operations[*].consumed.elapsed_seconds")
            if "timeout_seconds" in op_limits:
                if not _shape_ok((), op_limits["timeout_seconds"]):
                    raise AssertionError("operations[*].limits.timeout_seconds lost its shape")
                op_limits["timeout_seconds"] = "<remaining>"
                masked.append("local_preparation_observation.operations[*].limits.timeout_seconds")
    return bundle, sorted(set(masked))


def _launch(wiki: IsolatedWiki, prefix: list[str], request: dict, *, timeout: float,
            extra_args: list[str] | None) -> tuple[int, str, str]:
    """The same argv, cwd, environment and stdin IsolatedWiki.run_fetch uses,
    behind a different command prefix (the installed wheel's entry)."""
    command = [
        *prefix,
        "--config",
        str(wiki.root / "company_wiki.json"),
        "--timeout-seconds",
        str(timeout),
        "--jobs-dir",
        str(wiki.root / "ff-jobs"),
    ]
    if extra_args:
        command.extend(extra_args)
    proc = run_quiet(
        command, cwd=wiki.root, env=isolated_environment(wiki.root, wiki.src),
        input=json.dumps(request, ensure_ascii=False).encode("utf-8"), timeout=timeout + 15,
    )
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8", "replace")


def capture(output_dir: Path, prefix: list[str] | None = None) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    for spec in _build_scenarios():
        temporary = tempfile.TemporaryDirectory(prefix=f"ff-contract-{spec['scenario']}-")
        try:
            wiki = IsolatedWiki(Path(temporary.name))
            setup = spec["setup"]
            if setup == "seed_all":
                for market in ("CN", "HK", "US"):
                    wiki.seed_market(market)
                wiki.scan()
            elif setup == "ambiguous":
                for market in ("CN", "HK", "US"):
                    wiki.seed_market(market)
                _ambiguous_master(wiki)
            elif setup == "no_master":
                wiki.seed_market("CN")  # identity master absent on purpose
                wiki.scan()
            timeout = spec.get("timeout", 60.0)
            if prefix is None:
                code, out, err = wiki.run_fetch(
                    spec["request"], timeout=timeout, extra_args=spec.get("extra_args"),
                )
            else:
                code, out, err = _launch(
                    wiki, prefix, spec["request"], timeout=timeout, extra_args=spec.get("extra_args"),
                )
            bundle = {
                "scenario": spec["scenario"],
                "request": spec["request"],
                "extra_args": spec.get("extra_args", []),
                "timeout": timeout,
                "exit_code": code,
                "stdout": json.loads(_mask(out, wiki.root)),
                "stderr": _mask(err, wiki.root),
            }
            target = output_dir / f"{spec['scenario']}.json"
            target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2),
                              encoding="utf-8")
            summary = bundle["stdout"].get("status") if isinstance(bundle["stdout"], dict) else "?"
            print(f"{spec['scenario']}: exit={code} status={summary}")
        finally:
            cleanup_temporary(temporary)


def _volatile(value: object, path: str = "") -> tuple:
    """Fields allowed to differ across runs (documented in handoff.md)."""
    if isinstance(value, dict):
        return tuple(sorted((key, _volatile(item, f"{path}.{key}"))
                            for key, item in value.items()))
    if isinstance(value, list):
        return tuple(_volatile(item, f"{path}[{i}]") for i, item in enumerate(value))
    return value


def compare(pre_dir: Path, post_dir: Path) -> int:
    failures = 0
    for pre_bundle_path in sorted(pre_dir.glob("*.json")):
        post_bundle_path = post_dir / pre_bundle_path.name
        if not post_bundle_path.is_file():
            print(f"MISSING post bundle: {pre_bundle_path.name}")
            failures += 1
            continue
        pre, pre_masked = _normalise(json.loads(pre_bundle_path.read_text(encoding="utf-8")))
        post, post_masked = _normalise(json.loads(post_bundle_path.read_text(encoding="utf-8")))
        if pre == post:
            print(f"EQUAL  {pre_bundle_path.name}  (volatile masked: {len(pre_masked)})")
            continue
        differences = []
        for field in ("exit_code", "stdout", "stderr", "request", "extra_args", "timeout"):
            if pre[field] != post[field]:
                differences.append(field)
        print(f"DIFF   {pre_bundle_path.name}: {differences}")
        failures += 1
    print("PASS" if failures == 0 else f"FAIL ({failures})")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post", action="store_true",
                        help="write post-refactor bundles next to the frozen ones")
    parser.add_argument("--launcher", choices=["file", "wheel-console", "wheel-module"],
                        default="file", help="which published entry launches the request")
    parser.add_argument("--venv", default=None,
                        help="the venv that has the wheel installed (wheel-* launchers)")
    parser.add_argument("--compare-only", action="store_true",
                        help="compare already captured bundles; launch nothing")
    arguments = parser.parse_args()
    evidence = Path(__file__).resolve().parent
    target = evidence / ("entry-contracts-post" if arguments.post else "entry-contracts")
    if arguments.launcher != "file":
        target = evidence / f"entry-contracts-{arguments.launcher}"
    if arguments.compare_only:
        return compare(evidence / "entry-contracts", target)
    prefix: list[str] | None = None
    if arguments.launcher != "file":
        if not arguments.venv:
            parser.error("--venv is required for a wheel launcher")
        scripts = Path(arguments.venv) / "Scripts"
        if arguments.launcher == "wheel-console":
            prefix = [str(scripts / "filing-fetch.exe")]
        else:
            prefix = [str(scripts / "python.exe"), "-I", "-m", "filing_fetch"]
    capture(target, prefix)
    if arguments.post or arguments.launcher != "file":
        return compare(evidence / "entry-contracts", target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
