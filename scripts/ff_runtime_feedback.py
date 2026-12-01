"""Owner delivery and reproducible, data-minimal diagnostics for ordinary filing-fetch runs.

The runtime feedback responsibilities live with their actual callers:
`ff_feedback_cli` binds one process entry and routes a failed entry,
`ff_feedback_delivery` owns the journal and native packet delivery, and
`ff_feedback_diagnostic` keeps every distinct sink failure visible without an
alarm storm. The owners stay flat beside this module because the adapter
package eagerly imports the catalog adapter, whose connection owner imports
this module; a module under that package would close the cycle and pull the
company-wiki runtime into every pure feedback import.

This module is the published surface of the run protocol. The environment
vocabulary and the child-owner environment stay defined here; forwarding the
rest resolves lazily on an explicit request for its published name.
"""

from __future__ import annotations

import os
from importlib import import_module
from typing import Any

OUT_ENV = "RESEARCH_FEEDBACK_OUT"
DIR_ENV = "RESEARCH_FEEDBACK_DIR"
RUN_ENV = "RESEARCH_FEEDBACK_RUN_ID"
ATTEMPT_ENV = "RESEARCH_FEEDBACK_ATTEMPT_ID"
RULE_CODES = frozenset(
    {"budget_exceeded", "byte_budget_exceeded", "cost_budget_exceeded", "acquisition_budget_exceeded"}
)

FORWARDED_FROM_PACKETS = (
    "FEEDBACK_FIELDS",
    "DetailUnavailable",
    "feedback_wire",
    "find_packet",
    "offer_explicit",
    "read_cli_failure",
    "read_native_diagnostic",
    "restore_native_detail",
    "stage_explicit_detail",
    "write_packet",
)
FORWARDED_TO_OWNERS = {
    "ff_feedback_cli": (
        "CliDiagnostics",
        "OwnerArgumentParser",
        "cli_exit",
        "cli_failure",
        "implementation_version",
        "observed_cli",
        "source_package_hashes",
    ),
    "ff_feedback_delivery": (
        "FeedbackRouting",
        "identity",
        "observation_directories",
        "publish",
        "record_runtime_failure",
        "retained_identity",
        "start_was_offered",
        "terminal_was_offered",
    ),
    "ff_feedback_diagnostic": (
        "cause_details",
        "warn_diagnostic_unavailable",
    ),
}
_OWNER_FOR = {
    name: module
    for module, names in FORWARDED_TO_OWNERS.items()
    for name in names
}
_RUNTIME_API = {**{name: "ff_feedback_packets" for name in FORWARDED_FROM_PACKETS}, **_OWNER_FOR}

DEFAULT_JOBS_DIR = import_module("ff_owner_paths").DEFAULT_JOBS_DIR


def owner_child_environment():
    """Each downstream owner publishes in its own outbox, never into the caller's exclusive files."""
    return {
        key: value for key, value in os.environ.items() if key not in {OUT_ENV, DIR_ENV, RUN_ENV, ATTEMPT_ENV}
    }


def __getattr__(name: str) -> Any:
    """Load the original owner only on an explicit request for its published name."""
    owner = _RUNTIME_API.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(owner), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | _RUNTIME_API.keys())
