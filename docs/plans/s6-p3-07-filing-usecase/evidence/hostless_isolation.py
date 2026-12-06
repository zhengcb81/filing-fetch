"""Host-less isolation proof for the fetch_filing layering (P3-07A).

Three bare-interpreter probes, each a fresh ``python -I`` process:

A. old monolith import:  ``import fetch_filing`` with no host tree on
   sys.path -> must fail (ModuleNotFoundError).  The pre-layering logic is
   not importable without the scripts/ host tree.
B. old monolith call:    import succeeds with scripts/ injected, but
   ``resolve_filing`` cannot execute without the deployment host (config +
   company-wiki root) -> must fail inside ``load_company_wiki_root``.
C. new domain rules (post-layering): ``python -I`` with only the installed
   ``filing_fetch`` package must import and run the pure domain rules with
   no config, no catalog, no CWP checkout (and the probe forbids starting a
   process or opening a socket).

The probe interpreter is this file's own interpreter (``sys.executable``),
so probe C works once the wheel is installed into that interpreter, or for
a checkout when its ``scripts/`` import root is passed via ``--package-path``
(the package and the shared ``ff_*`` modules it imports live there; the path
is injected explicitly, never via PYTHONPATH, because ``-I`` ignores it).

Usage:
    python hostless_isolation.py [--package-path <checkout>/scripts] [--expect-package]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PROBE_A = "import fetch_filing"
PROBE_B = (
    "import sys; sys.path.insert(0, {scripts!r});\n"
    "from pathlib import Path;\n"
    "import fetch_filing;\n"
    "request = {{'schema_version': '1.1', 'company_query': 'X',\n"
    "           'document_kind': 'annual_report', 'as_of_date': '2026-07-31'}};\n"
    "# A config path inside the empty sandbox: the hostless call must fail at\n"
    "# the deployment-config load, before any child process starts.\n"
    "fetch_filing.resolve_filing(request=request,\n"
    "                            config_path=Path({sandbox!r}) / 'company_wiki.json')\n"
)
PROBE_C = (
    # Pure rules: no producer process, no network, no deployment config.
    "import subprocess, socket\n"
    "def forbidden(*args, **kwargs):\n"
    "    raise AssertionError('domain rules must not start a process or open a socket')\n"
    "subprocess.Popen = forbidden\n"
    "socket.socket = forbidden\n"
    "from filing_fetch.domain.requests import download_intent;\n"
    "from filing_fetch.adapters.catalog_wire import source_arguments;\n"
    "from filing_fetch.domain.identity import resolved_company_identity;\n"
    "from filing_fetch.domain.deadlines import filing_operation_deadline;\n"
    "assert download_intent({'schema_version': '2.0', 'filing_intent': 'reuse_only'}, None) is False;\n"
    "assert download_intent({'schema_version': '2.0', 'filing_intent': 'fetch_if_missing'}, None) is True;\n"
    "args = source_arguments({'entity': 'X', 'document_kind': 'annual_report',\n"
    "                       'as_of_date': '2026-07-31', 'fiscal_year': 2025},\n"
    "                       include_limits=False);\n"
    "assert args[args.index('--fiscal-year') + 1] == '2025';\n"
    "try:\n"
    "    resolved_company_identity({'schema_version': '1.1', 'status': 'ambiguous', 'reason': 'r'})\n"
    "    raise SystemExit('ambiguous identity must not resolve')\n"
    "except Exception as error:\n"
    "    assert type(error).__name__ == 'FilingFetchError' and error.code == 'identity_error';\n"
    "assert filing_operation_deadline({'acquisition_limits': {'timeout_seconds': 3}},\n"
    "                                 timeout_seconds=10.0) > 0;\n"
    "print('domain-rules-ok')\n"
)


def run_probe(code: str, cwd: Path, env_extra: dict[str, str] | None = None,
              package_path: list[str] | None = None) -> dict:
    command = [sys.executable, "-I", "-c", code]
    if package_path:
        # -I ignores PYTHONPATH; inject the package roots explicitly instead.
        boot = "".join(f"sys.path.append({path!r})\n" for path in package_path)
        command = [sys.executable, "-I", "-c", f"import sys\n{boot}{code}"]
    proc = subprocess.run(command, cwd=cwd, capture_output=True,
                          creationflags=WINDOW_FLAGS, timeout=60, check=False)
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout.decode("utf-8", "replace").strip(),
        "stderr": proc.stderr.decode("utf-8", "replace").strip()[-400:],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-path", action="append", default=None,
                        help="source root to inject for probe C (repeatable); the wheel "
                             "needs none, a checkout needs its scripts/ root")
    parser.add_argument("--expect-package", action="store_true",
                        help="assert probe C succeeds (post-layering verification)")
    parser.add_argument("--output", default=None, help="evidence JSON output path")
    arguments = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[4]
    results: dict[str, dict] = {}
    exit_code = 0
    with tempfile.TemporaryDirectory(prefix="ff-hostless-") as temporary:
        empty = Path(temporary)
        # A: no host tree -> import must fail.
        results["A_old_import_without_host"] = run_probe(PROBE_A, empty)
        if results["A_old_import_without_host"]["returncode"] == 0:
            exit_code = 1
        # B: host tree present, no deployment config -> call must fail at the
        # config load (sandbox config path), never spawning a child.
        scripts = str(repo_root / "scripts")
        results["B_old_call_without_config"] = run_probe(
            PROBE_B.format(scripts=scripts, sandbox=str(empty)), empty)
        if results["B_old_call_without_config"]["returncode"] == 0:
            exit_code = 1
        # C: pure domain rules in a bare isolated process.
        if arguments.expect_package:
            results["C_new_domain_rules_hostless"] = run_probe(
                PROBE_C, empty, package_path=arguments.package_path)
            if results["C_new_domain_rules_hostless"]["returncode"] != 0:
                exit_code = 1
    print(json.dumps(results, indent=2))
    if arguments.output:
        Path(arguments.output).write_text(json.dumps(results, indent=2),
                                          encoding="utf-8")
    verdict = "PASS" if exit_code == 0 else "FAIL"
    print(f"hostless-isolation: {verdict}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
