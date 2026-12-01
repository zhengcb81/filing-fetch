"""P3-07C step-1 parent: drive the frozen owner code through real write failures.

One isolated publish() call per case, a fresh -I subprocess per case, real
filesystem faults only. The parent independently re-attempts the same write
primitive against each blocked location to record the true exception class, so
the alarms observed in the child can be compared with recoverable causes.

Run: python -I -B probe.py <repo>/scripts old-code
Archived run (2026-12-01, HEAD 36671df2f07235f40ed200b772e0e0c18d3d7654):
    old-code-observations.json
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROBE = Path(__file__).resolve().parent
SCRIPTS = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path("C:/Temp/s6a/ff-fb3/scripts")
EVIDENCE = PROBE / "old-code-observations.json"

CASES = {
    # case: (fault targets, description)
    "A1_simultaneous_both_fail": (
        lambda root: ([(root / "override", "file"), (root / "native", "file")]),
        "One publish() call; every runtime-log root and every packet root is unwritable.",
    ),
    "A2_runtime_log_only": (
        lambda root: ([(root / "native" / "logs", "file")]),
        "One publish() call; only the runtime-log sink is unwritable, packets deliver.",
    ),
    "A3_publication_only": (
        lambda root: ([(root / "native" / "observations", "file")]),
        "One publish() call; only the packet destination is unwritable, log delivers.",
    ),
    "A4_fallback_success": (
        lambda root: ([(root / "override", "file")]),
        "Override broken, native healthy; publish() called twice (duplicate delivery).",
    ),
    "A5_detail_and_publication_both_fail": (
        lambda root: ([(root / "override", "file")]),
        "Override broken and the native diagnostic slot is an occupied directory.",
    ),
}


def real_write_class(path: Path):
    """Re-attempt the same primitive the owner code uses; return the real class.

    The fault must already exist (created by build_faults); this probe creates
    nothing and only reports how a real write against it fails.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return type(error).__name__
    return "writable"


def build_faults(root: Path, targets):
    """Create each fault as a real file so a directory write against it fails."""
    created = []
    for path in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"blocked-destination")
        created.append(path)
    return created


def inventory(root: Path):
    rows = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        rows.append({"path": rel, "kind": "dir" if path.is_dir() else "file",
                     "size": path.stat().st_size if path.is_file() else None})
    return rows


def run_case(case, run_id):
    root = PROBE / "cases" / f"{case}-{run_id}"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    (root / "selfcheck").write_bytes(b"blocked")  # real failing write source for the detail

    faults, description = CASES[case]
    blocked = [str(path.relative_to(root)) for path, _ in faults(root)]
    if case == "A5_detail_and_publication_both_fail":
        # The child creates the occupied diagnostic slot itself (name needs the marker).
        blocked = ["override", "native/observations/<occupied-slot>.cause.json"]
    created = build_faults(root, [path for path, _ in faults(root)])
    blocked_classes = {str(path.relative_to(root)): real_write_class(path) for path in created}

    child = subprocess.run(
        [sys.executable, "-I", "-B", str(PROBE / "probe_child.py"), str(SCRIPTS), case, str(root), run_id],
        capture_output=True, text=True, encoding="utf-8", errors="backslashreplace",
        cwd=root, timeout=60,
        env={key: value for key, value in os.environ.items() if not key.startswith(("RESEARCH_FEEDBACK_", "PYTHON"))},
    )
    alarms = [line for line in child.stderr.splitlines() if line.startswith("warning: filing-fetch ")]
    payload = {
        "case": case,
        "description": CASES[case][1],
        "blocked_locations": blocked,
        "real_write_classes": blocked_classes,
        "child_returncode": child.returncode,
        "child_stdout": child.stdout.strip(),
        "child_stderr_tail": child.stderr[-2000:],
        "alarms_in_order": alarms,
        "end_state_inventory": inventory(root),
    }
    return root, payload


def main():
    run_id = sys.argv[2] if len(sys.argv) > 2 else "old-code"
    results = []
    for case in CASES:
        root, payload = run_case(case, run_id)
        results.append(payload)
        print(case, "->", payload["alarms_in_order"], "offered-report:", payload["child_stdout"][:200])
    evidence = {
        "probe": "p3-07c-step1-old-code",
        "scripts_dir": str(SCRIPTS),
        "run_id_label": run_id,
        "cases": results,
    }
    EVIDENCE.write_text(json.dumps(evidence, indent=1, ensure_ascii=True), encoding="utf-8")
    print("evidence:", EVIDENCE)


if __name__ == "__main__":
    main()
