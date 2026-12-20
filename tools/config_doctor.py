"""Three-repo contract compatibility doctor (FC-1202).

The single policy source is company-wiki's ``config/source_catalog.yaml``
(RootPolicySnapshot); the filing-fetch and revenue configs only locate their
upstream repos.  This doctor hardcodes NO root paths — the pre-FC-1202 CI
block hardcoded three paths and read ``allowed_handle_roots``, a config key
FC-501 removed (that block was stale and would always fail).

Checks:

1. filing-fetch ``config/company_wiki.json``: required {schema_version,
   company_wiki_root}, optional fmp_api_key_file (location only, never contents);
   a legacy wiki root is absolute after token expansion and exists. Its local
   policy is only inspected by this explicit doctor. The config must NOT carry
   ``allowed_handle_roots`` (FC-501 / CONFIG-DBX-03).
2. Legacy local company-wiki ``source_catalog.yaml``: schema_version present;
   ``reusable_root_kinds`` is a non-empty list of non-empty strings;
   ``roots`` is a list. For an explicit public connection, company-wiki owns
   its separate provider-side diagnostics.
3. revenue ``config/filing_fetch.json`` (when ``--revenue-root`` is given):
   exactly {schema_version, filing_fetch_root}; absolute after expansion;
   the root carries ``scripts/fetch_filing.py``.  An older revenue checkout
   without the config file is skipped honestly (reported as a note, never a
   fabricated green verdict) — unless ``--require-revenue-config`` is given,
   which CI uses so the check can never silently degrade into a note.

CI note (2026-09-08 regression): the check only runs when the checked-out
revenue pin actually carries the config file.  CI therefore must materialize
the local sibling layout — ``${USER_PROFILE}/Projects/filing-fetch`` — before
running the doctor, otherwise a pin that adds the config turns a silent skip
into a red build for a purely environmental reason.

Exit code 0 = healthy, 1 = problems found.
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import site
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FILING_CONFIG = SKILL_ROOT / "config" / "company_wiki.json"

SCRIPTS = SKILL_ROOT / "scripts"
SRC = SKILL_ROOT / "src"
if importlib.util.find_spec("filing_fetch") is None and SRC.is_dir():
    site.addsitedir(str(SRC))
from filing_fetch.transport.ff_configuration import expand_config_path, read_json_object  # noqa: E402
from filing_fetch.jobs.fetch_filing import load_company_wiki_root  # noqa: E402
from filing_fetch.transport.ff_company_wiki_connection import WikiConnection, WikiEndpoint  # noqa: E402
from filing_fetch.transport.ff_redaction import redact_text  # noqa: E402
from filing_fetch.transport.filing_contracts import FilingFetchError  # noqa: E402

_LOGGER = logging.getLogger("filing_fetch.tools.config_doctor")


def _check_filing_config(path: Path, problems: list[str]) -> WikiEndpoint | None:
    """Diagnostics use the exact runtime parser rather than a second schema."""
    if not path.is_file():
        problems.append(f"filing-fetch config missing: {path}")
        return None
    try:
        return load_company_wiki_root(config_path=path)
    except FilingFetchError as exc:
        problems.append(f"filing-fetch config: {redact_text(str(exc))}")
        return None


def _check_wiki_policy(root: Path, problems: list[str]) -> None:
    """Structural checks on company-wiki's source_catalog.yaml."""
    catalog = root / "config" / "source_catalog.yaml"
    if not catalog.is_file():
        problems.append("legacy wiki source_catalog.yaml is missing")
        return
    raw = catalog.read_text(encoding="utf-8")
    if raw.lstrip().startswith("{") and "\n" not in raw.strip():
        problems.append(
            f"wiki source_catalog.yaml looks like a single-line JSON "
            f"fixture, not YAML: {catalog}"
        )
        return
    try:
        import yaml

        payload = yaml.safe_load(raw)
    except Exception as exc:  # noqa: BLE001 - report every failure mode
        _LOGGER.debug("wiki source_catalog.yaml parse failed: %s", type(exc).__name__, exc_info=True)
        problems.append(f"wiki source_catalog.yaml failed to parse: {redact_text(str(exc))}")
        return
    if not isinstance(payload, dict):
        problems.append("wiki source_catalog.yaml must be a mapping")
        return
    if "schema_version" not in payload:
        problems.append("wiki source_catalog.yaml lacks schema_version")
    kinds = payload.get("reusable_root_kinds")
    if (
        not isinstance(kinds, list)
        or not kinds
        or any(not isinstance(kind, str) or not kind.strip() for kind in kinds)
    ):
        problems.append(
            "wiki source_catalog.yaml reusable_root_kinds must be a "
            "non-empty list of non-empty strings"
        )
    if not isinstance(payload.get("roots"), list):
        problems.append("wiki source_catalog.yaml roots must be a list")


def _check_revenue_config(
    revenue_root: Path,
    problems: list[str],
    notes: list[str],
    *,
    require_config: bool = False,
) -> None:
    """Validate revenue's config/filing_fetch.json when present."""
    config = revenue_root / "config" / "filing_fetch.json"
    if not config.is_file():
        message = (
            f"revenue config/filing_fetch.json not present at "
            f"{revenue_root} — revenue-filing check skipped (older checkout?)"
        )
        if require_config:
            problems.append(
                f"{message} (FC-1202: CI requires a revenue checkout that "
                f"carries config/filing_fetch.json)"
            )
        else:
            notes.append(f"NOTE: {message}")
        return
    try:
        payload = read_json_object(config, label="revenue config")
    except FilingFetchError as exc:
        problems.append(f"revenue config unreadable: {config}: {redact_text(str(exc))}")
        return
    if set(payload) != {"schema_version", "filing_fetch_root"}:
        problems.append(
            "revenue config must contain exactly schema_version/"
            "filing_fetch_root"
        )
        return
    if payload["schema_version"] != "1.0":
        problems.append(
            f"revenue config schema_version must be 1.0, got "
            f"{payload['schema_version']!r}"
        )
        return
    configured = payload["filing_fetch_root"]
    if not isinstance(configured, str) or not configured.strip():
        problems.append(
            "revenue config filing_fetch_root must be non-empty text"
        )
        return
    try:
        root = expand_config_path(configured, field="revenue config filing_fetch_root",
                                  skill_root=SKILL_ROOT, absolute=True)
    except FilingFetchError as exc:
        problems.append(redact_text(str(exc)))
        return
    if not (root / "scripts" / "fetch_filing.py").is_file():
        problems.append(
            f"revenue config filing_fetch_root lacks scripts/fetch_filing.py: "
            f"{root} (expected a filing-fetch checkout at the configured "
            f"sibling path; CI must materialize it before running the doctor)"
        )


def diagnose(
    filing_config: Path | None = None,
    revenue_root: Path | None = None,
    *,
    require_revenue_config: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (problems, notes); healthy when problems is empty."""
    problems: list[str] = []
    notes: list[str] = []
    wiki_root = _check_filing_config(
        filing_config or DEFAULT_FILING_CONFIG, problems
    )
    if isinstance(wiki_root, Path):
        _check_wiki_policy(wiki_root, problems)
    elif isinstance(wiki_root, WikiConnection):
        notes.append("NOTE: use company-wiki owner diagnostics for configured public commands")
    if revenue_root is not None:
        _check_revenue_config(
            revenue_root,
            problems,
            notes,
            require_config=require_revenue_config,
        )
    return problems, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Three-repo contract compatibility doctor (FC-1202)."
    )
    parser.add_argument(
        "--filing-config",
        type=Path,
        default=None,
        help="filing-fetch config/company_wiki.json "
        "(default: <skill-root>/config/company_wiki.json)",
    )
    parser.add_argument(
        "--revenue-root",
        type=Path,
        default=None,
        help="revenue-forecast checkout to check config/filing_fetch.json "
        "(skipped when absent)",
    )
    parser.add_argument(
        "--require-revenue-config",
        action="store_true",
        help="fail when the revenue checkout lacks config/filing_fetch.json "
        "(CI uses this so the three-repo check cannot silently degrade)",
    )
    args = parser.parse_args(argv)
    problems, notes = diagnose(
        filing_config=args.filing_config,
        revenue_root=args.revenue_root,
        require_revenue_config=args.require_revenue_config,
    )
    for note in notes:
        print(note)
    for problem in problems:
        print(f"CONFIG-PROBLEM: {problem}")
    if not problems:
        print("OK: three-repo configs healthy")
    return 1 if problems else 0


if __name__ == "__main__":
    try:
        from cli_bootstrap import cli_bootstrap
    except ImportError:
        from tools.cli_bootstrap import cli_bootstrap

    raise SystemExit(cli_bootstrap(main))
