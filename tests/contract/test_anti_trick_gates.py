"""S6 v2.0.0 static, manifest, CI contract, and AT-12 policy gates for filing-fetch."""

from __future__ import annotations

import json
from pathlib import Path

from tools.anti_trick_gate_spec.ci_contract import check_ci_contract
from tools.anti_trick_gate_spec.evidence import (
    baseline,
    changed_inventory,
    compare,
    cycle_metrics_mismatch,
    renamed_waivers,
    repo_coverage_findings,
    slack,
    stale_sources,
    unregistered_sources,
    verify_manifest,
    zero_rule_violations,
)
from tools.anti_trick_gate_spec.static_scan import scan_v2

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    "src",
    "scripts",
    "tools/ci_tests.py",
    "tools/cli_bootstrap.py",
    "tools/complexity_diagnostics.py",
    "tools/config_doctor.py",
    "tools/host_assumption_guard.py",
    "tools/offline_contract_matrix",
    "tools/pre_push_gate.py",
    "tools/pytest_shards.py",
    "tools/sync_installs_b3.py",
    "tools/verify_plan_claims.py",
)
MACHINE_ENTRYPOINTS = (
    "src/filing_fetch/jobs/fetch_filing.py",
    "src/filing_fetch/statements/fetch_statements.py",
    "src/filing_fetch/jobs/ff_job.py",
    "src/filing_fetch/jobs/ff_job_feedback.py",
    "src/filing_fetch/refresh/ff_scheduled_refresh.py",
    "src/filing_fetch/refresh/ff_scheduled_windows.py",
    "src/filing_fetch/transcripts/ff_t3_receipt.py",
    "src/filing_fetch/cli/short_filing.py",
)
LOG_SINKS = (
    "warn_diagnostic_unavailable",
    "record_runtime_failure",
    "cli_failure",
    "publish_statement_response",
)
BOOTSTRAP_FNS = ("cli_exit", "cli_bootstrap")
STORAGE_OWNERS = (
    "src/filing_fetch/refresh/ff_refresh_store.py",
    "src/filing_fetch/jobs/ff_job_store.py",
)


def test_anti_trick_spec_manifest_v2_is_verified() -> None:
    errors = verify_manifest(ROOT / "tools/anti_trick_gate_spec", expected_version="2.0.0")
    assert errors == ()


def test_anti_trick_baseline_covers_real_filing_fetch_sources() -> None:
    result = scan_v2(
        ROOT,
        SOURCES,
        storage=STORAGE_OWNERS,
        entry=MACHINE_ENTRYPOINTS,
        pyproject=ROOT / "pyproject.toml",
        log_sinks=LOG_SINKS,
        bootstrap_fns=BOOTSTRAP_FNS,
        enforce_entrypoints=True,
    )
    expected = (
        {path.relative_to(ROOT).as_posix() for path in (ROOT / "src").rglob("*.py")}
        | {path.relative_to(ROOT).as_posix() for path in (ROOT / "scripts").rglob("*.py")}
        | {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "tools/offline_contract_matrix").rglob("*.py")
        }
        | {
            "tools/ci_tests.py",
            "tools/cli_bootstrap.py",
            "tools/complexity_diagnostics.py",
            "tools/config_doctor.py",
            "tools/host_assumption_guard.py",
            "tools/pre_push_gate.py",
            "tools/pytest_shards.py",
            "tools/sync_installs_b3.py",
            "tools/verify_plan_claims.py",
        }
    )
    assert expected == set(result.files)
    assert result.internal_import_edges > 0
    assert result.cycle_metrics == {
        "scc_count": 0,
        "cycle_node_count": 0,
        "cycle_edge_count": 0,
    }
    assert zero_rule_violations(result.findings, ("AT-11", "AT-13", "AT-14")) == ()

    saved = json.loads((ROOT / "tests/contract/ratchet_baseline.json").read_text(encoding="utf-8"))
    assert saved["schema"] == "s6-static-baseline/2"
    current = baseline(result)
    assert not changed_inventory(result, saved, ROOT)
    assert not compare(current, saved)
    assert not renamed_waivers(current, saved)
    assert not slack(current, saved)
    assert not unregistered_sources(result, saved)
    assert not stale_sources(result, saved)
    assert cycle_metrics_mismatch(current, saved) is None


def test_ci_contract_and_test_policy_v2_are_valid() -> None:
    contract_cfg = json.loads((ROOT / "ci_contract.json").read_text(encoding="utf-8"))
    contract_report = check_ci_contract(ROOT, contract_cfg)
    assert contract_report["valid"] is True, contract_report["errors"]

    policy = json.loads((ROOT / "tools/ci_test_policy.json").read_text(encoding="utf-8"))
    assert policy["schema"] == "s6-test-policy/2"
    findings = repo_coverage_findings(ROOT, policy)
    assert findings == (), findings
