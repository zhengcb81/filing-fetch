"""Move the anti-trick ratchet baseline with the short-filing use case.

``tests/contract/ratchet_baseline.json`` binds the S6 static findings, the
tracked constant shapes and the scanned inventory to paths under ``scripts/``.
Moving the use case from ``scripts/fetch_filing.py`` into the package
``scripts/filing_fetch/`` moves its findings too.

Three inputs are compared:

    saved   the baseline file as committed
    base    a fresh scan of the baseline commit (``--baseline-root``)
    current a fresh scan of the working tree

The differences that matter are the ones this work causes, i.e. ``base`` ->
``current``.  The script recomputes the baseline from ``current`` and refuses
to write unless every ``base -> current`` difference is one of:

  * a finding at ``scripts/filing_fetch/<...>.py`` matching a finding that
    disappeared from ``scripts/fetch_filing.py`` - same rule, same signal,
    same total count (a path move of an already accepted item);
  * a constant shape at ``scripts/filing_fetch/<...>.py`` with the same name
    and digest as one that disappeared from ``scripts/fetch_filing.py``;
  * the inventory growing by exactly the new package files.

Genuinely new constant shapes in the package (new module surfaces such as a
package ``__all__``) are listed for review and are accepted only with
``--accept-new-constants``.  Any other difference caused by this work - a new
finding anywhere, a finding that vanished without a successor, a changed
digest, a file outside the package appearing or disappearing - is reported
and nothing is written.

``saved -> base`` is pre-existing drift between the committed baseline file
and the committed sources.  It is not this work's doing; it is reported so the
reviewer can see it, and a sanity check confirms the committed baseline
already covered every finding of the baseline commit.

Usage (from the checkout root):
    python docs/plans/s6-p3-07-filing-usecase/evidence/relocate_ratchet_baseline.py \\
        --baseline-root <clean worktree at the baseline commit> \\
        [--accept-new-constants] [--write]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from tools.anti_trick_gate_spec.evidence import baseline  # noqa: E402
from tools.anti_trick_gate_spec.static_scan import scan  # noqa: E402

BASELINE = ROOT / "tests" / "contract" / "ratchet_baseline.json"
SOURCES = ("scripts", "tools/ci_tests.py")
ENTRYPOINTS = (
    "scripts/fetch_filing.py",
    "scripts/fetch_statements.py",
    "scripts/ff_job.py",
    "scripts/ff_scheduled_refresh.py",
    "scripts/ff_t3_receipt.py",
)
OLD = "scripts/fetch_filing.py"
PACKAGE = "scripts/filing_fetch/"


def _scan(root: Path) -> dict:
    result = scan(root, SOURCES, entry=ENTRYPOINTS)
    return {
        "findings": baseline(result.findings)["findings"],
        "shapes": dict(result.constant_shapes),
        "files": sorted(result.files),
    }


def _counts(findings: list[dict]) -> Counter:
    return Counter({(item["rule"], item["path"], item["signal"]): item["count"] for item in findings})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", type=Path, required=True,
                        help="a clean checkout of the baseline commit, for comparison only")
    parser.add_argument("--accept-new-constants", action="store_true")
    parser.add_argument("--regenerate", action="store_true",
                        help="write the full working-tree scan instead of the minimal move")
    parser.add_argument("--write", action="store_true")
    arguments = parser.parse_args()

    saved_text = BASELINE.read_text(encoding="utf-8")
    saved = json.loads(saved_text)
    assert json.dumps(saved, indent=2, sort_keys=True) + "\n" == saved_text, "baseline format changed"
    base = _scan(arguments.baseline_root.resolve(strict=True))
    current = _scan(ROOT)

    problems: list[str] = []
    moved: list[str] = []

    # --- findings: every change must be a path move out of the old monolith.
    base_counts, new_counts = _counts(base["findings"]), _counts(current["findings"])
    removed, added = base_counts - new_counts, new_counts - base_counts
    by_signal_removed: Counter = Counter()
    for (rule, path, signal), count in removed.items():
        if path != OLD:
            problems.append(f"this work removed a finding elsewhere: {rule} {path} {signal} x{count}")
        else:
            by_signal_removed[(rule, signal)] += count
    by_signal_added: Counter = Counter()
    for (rule, path, signal), count in added.items():
        if not path.startswith(PACKAGE):
            problems.append(f"this work added a finding outside the package: {rule} {path} {signal} x{count}")
            continue
        by_signal_added[(rule, signal)] += count
        moved.append(f"finding {rule} {signal}: {OLD} -> {path} x{count}")
    for key in sorted(set(by_signal_removed) | set(by_signal_added)):
        if by_signal_removed[key] != by_signal_added[key]:
            problems.append(f"finding count changed for {key[0]} {key[1]}: "
                            f"-{by_signal_removed[key]} +{by_signal_added[key]}")

    # --- sanity: apart from the moved items, the committed baseline already
    # covered every finding of the baseline commit (nothing unaccepted slips in).
    accepted = _counts(saved["findings"])
    for (rule, path, signal), count in (_counts(base["findings"]) - accepted).items():
        if path == OLD and (rule, signal) in by_signal_removed:
            continue  # moved by this work; its successor is checked above
        problems.append(f"baseline commit has a finding the saved baseline never accepted: "
                        f"{rule} {path} {signal} x{count}")

    # --- constant shapes: moved (same name and digest) or explicitly listed.
    base_shapes, new_shapes = base["shapes"], current["shapes"]
    removed_shapes = {key: value for key, value in base_shapes.items() if key not in new_shapes}
    added_shapes = {key: value for key, value in new_shapes.items() if key not in base_shapes}
    new_constants: list[str] = []
    for key in sorted(removed_shapes):
        if not key.startswith(OLD + ":"):
            problems.append(f"this work removed a constant shape elsewhere: {key}")
    for key, digest in sorted(added_shapes.items()):
        path, _, name = key.rpartition(":")
        if not path.startswith(PACKAGE):
            problems.append(f"this work added a constant shape outside the package: {key}")
            continue
        if base_shapes.get(f"{OLD}:{name}") == digest:
            moved.append(f"constant {name}: {OLD} -> {path}")
        else:
            new_constants.append(f"{key} {digest[:16]}")
    for key in sorted(removed_shapes):
        if key.startswith(OLD + ":") and not any(
                candidate.endswith(":" + key.rpartition(":")[2]) for candidate in added_shapes):
            problems.append(f"accepted constant has no successor in the package: {key}")
    if new_constants and not arguments.accept_new_constants:
        problems.append(f"{len(new_constants)} genuinely new constant shape(s) need "
                        "--accept-new-constants after review")

    # --- inventory: may only grow by the package files.
    base_files, new_files = set(base["files"]), set(current["files"])
    outside = sorted(base_files - new_files) + sorted(
        path for path in new_files - base_files if not path.startswith(PACKAGE))
    if outside:
        problems.append(f"this work changed the inventory outside the package: {outside}")

    # --- pre-existing drift between the committed baseline file and the baseline commit.
    saved_counts = _counts(saved["findings"])
    stale = saved_counts - _counts(base["findings"])
    stale_shapes = {key: value for key, value in saved["constant_shapes"].items()
                    if base["shapes"].get(key) != value}

    print(f"scanned files: baseline commit {len(base_files)}, working tree {len(new_files)} "
          f"(package files: {sum(path.startswith(PACKAGE) for path in new_files)}); "
          f"saved baseline listed {len(saved['source_files'])}")
    for line in moved:
        print("  moved:", line)
    for line in new_constants:
        print("  NEW constant shape:", line)
    print(f"pre-existing drift (saved -> baseline commit, not this work): "
          f"{sum(stale.values())} stale finding(s), {len(stale_shapes)} constant shape(s) differing")
    for (rule, path, signal), count in sorted(stale.items()):
        print(f"  stale in saved: {rule} {path} {signal} x{count}")
    for line in problems:
        print("  PROBLEM:", line)
    if problems:
        print("ratchet-baseline: NOT WRITTEN")
        return 1
    if not arguments.write:
        print("ratchet-baseline: differences caused by this work are path moves only (dry run; pass --write)")
        return 0
    if arguments.regenerate:
        updated = {"schema": saved["schema"], "findings": current["findings"],
                   "constant_shapes": current["shapes"], "source_files": current["files"]}
        print("mode: regenerate from the working-tree scan (absorbs the pre-existing drift)")
    else:
        # Minimal change: re-key exactly the moved items inside the committed
        # baseline and leave its pre-existing drift to its own owner.
        moved_signals = {(rule, signal) for (rule, signal), count in by_signal_added.items() if count}
        findings = [dict(item) for item in saved["findings"]
                    if not (item["path"] == OLD and (item["rule"], item["signal"]) in moved_signals)]
        findings += [
            {"rule": rule, "path": path, "signal": signal, "count": count}
            for (rule, path, signal), count in sorted(added.items())
        ]
        findings.sort(key=lambda item: (item["rule"], item["path"], item["signal"]))
        shapes = dict(saved["constant_shapes"])
        for key in sorted(removed_shapes):
            if key.startswith(OLD + ":"):
                name = key.rpartition(":")[2]
                successor = next(candidate for candidate in added_shapes
                                 if candidate.endswith(":" + name))
                shapes.pop(key, None)
                shapes[successor] = current["shapes"][successor]
        files = sorted(set(saved["source_files"]) | set(current["files"]))
        updated = {"schema": saved["schema"], "findings": findings,
                   "constant_shapes": shapes, "source_files": files}
        print("mode: minimal (only the moved items are re-keyed)")
    BASELINE.write_text(json.dumps(updated, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")
    print(f"ratchet-baseline: written {BASELINE.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
