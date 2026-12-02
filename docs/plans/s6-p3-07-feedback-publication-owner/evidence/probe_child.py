"""P3-07C step-1 child: isolated real write failures against the frozen owner code.

Runs with -I under a per-case temporary root. Every fault below is a real
filesystem failure (a file or occupied slot where a writable slot is required);
nothing is mocked. The optional detail is built from another real failing write
inside the same case root.
argv: <scripts-dir> <case> <case-root> <run-id>
"""
import json
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, sys.argv[1])

from ff_runtime_feedback import (  # noqa: E402
    CliDiagnostics,
    cause_details,
    identity,
    publish,
)
from ff_feedback_packets import FEEDBACK_FIELDS  # noqa: E402

case = sys.argv[2]
root = Path(sys.argv[3])
run_id = sys.argv[4]

diagnostics = CliDiagnostics("probe", (), "ff-cli/1")


def deviation_row():
    base = identity(run_id, 1, "probe/step", "ff-probe/1", "ff-cli/1")
    return dict(base, check_id="job-outcome", expected="completed", actual="probe_failure",
                disposition="deviation", issue_key="probe_failure")


def real_detail():
    """A diagnostic built from a real failing write inside this case root."""
    try:
        (root / "selfcheck" / "deeper").mkdir(parents=True)
    except OSError as error:
        return cause_details(error, reason="probe_failure")
    return {"schema_version": "ff-failure-detail/1", "reason": "probe_failure", "causes": []}


def packet_name(marker_key, phase):
    key = json.dumps([*marker_key, phase], separators=(",", ":"), ensure_ascii=True)
    return "feedback-" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex


def marker_key():
    row = deviation_row()
    return tuple(row[field] for field in FEEDBACK_FIELDS)


def report(offered, extra):
    print(json.dumps({"case": case, "offered": offered, **extra}, ensure_ascii=True, sort_keys=True))


if case == "A1_simultaneous_both_fail":
    # Both destinations are files: every runtime-log root and every packet root fails.
    offered = publish([deviation_row()], jobs_dir=root / "native", file=None,
                      detail=real_detail(), diagnostics=diagnostics)
    report(offered, {})

elif case == "A2_runtime_log_only":
    # Native dir writable; native/logs is a file. Packets can still be delivered.
    offered = publish([deviation_row()], jobs_dir=root / "native", file=None,
                      detail=real_detail(), diagnostics=diagnostics)
    report(offered, {})

elif case == "A3_publication_only":
    # Native dir writable; native/observations is a file. The log can still be written.
    offered = publish([deviation_row()], jobs_dir=root / "native", file=None,
                      detail=real_detail(), diagnostics=diagnostics)
    report(offered, {})

elif case == "A4_fallback_success":
    # Override (RESEARCH_FEEDBACK_DIR) is a file; the native destination is healthy.
    # Call twice to observe duplicate delivery on the fallback path.
    os.environ["RESEARCH_FEEDBACK_DIR"] = str(root / "override")
    first = publish([deviation_row()], jobs_dir=root / "native", file=None,
                    detail=real_detail(), diagnostics=diagnostics)
    files_first = sorted(path.name for path in (root / "native" / "observations").rglob("*"))
    second = publish([deviation_row()], jobs_dir=root / "native", file=None,
                     detail=real_detail(), diagnostics=diagnostics)
    files_second = sorted(path.name for path in (root / "native" / "observations").rglob("*"))
    report(first, {"offered_second": second, "files_after_first": files_first,
                   "files_after_second": files_second, "delta": files_second == files_first})

elif case == "A5_detail_and_publication_both_fail":
    # Frozen packet: the override diagnostic slot is a directory and the native
    # observations slot is a file. Two truly different causes inside one component.
    observations = root / "native" / "observations"
    observations.mkdir(parents=True)
    occupied = observations / (packet_name(marker_key(), "complete") + ".cause.json")
    occupied.mkdir()
    override = root / "override"
    override.write_bytes(b"blocked")
    os.environ["RESEARCH_FEEDBACK_DIR"] = str(override)
    offered = publish([deviation_row()], jobs_dir=root / "native", file=None,
                      detail=real_detail(), diagnostics=diagnostics)
    report(offered, {})

else:
    raise SystemExit(f"unknown case {case}")
