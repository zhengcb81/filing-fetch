"""Check that the wheel's inputs are the staged source bytes, and the wheel holds them.

Two comparisons, both byte-for-byte:

1. every file the wheel packages (the ``filing_fetch`` package and the listed
   ``py-modules`` under ``scripts/``) equals its staged git blob
   (``git show :<path>``), so a clean checkout of the commit builds the same
   wheel as the working tree;
2. with ``--wheel``, every code entry of the built wheel equals that same
   working-tree file.

Usage (from the checkout root):
    python docs/plans/s6-p3-07-filing-usecase/evidence/wheel_inputs.py [--wheel <path>]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def wheel_inputs() -> list[str]:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    settings = config["tool"]["setuptools"]
    package = Path("scripts") / "filing_fetch"
    names = {path.as_posix() for path in package.rglob("*.py") if "__pycache__" not in path.parts}
    names |= {"scripts/" + module + ".py" for module in settings["py-modules"]}
    declared = {"scripts/" + name.replace(".", "/") + "/__init__.py" for name in settings["packages"]}
    return sorted(names), sorted(declared - names)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, default=None)
    arguments = parser.parse_args()
    names, undeclared = wheel_inputs()
    differs_from_index = [
        name for name in names
        if subprocess.run(["git", "show", ":" + name], cwd=ROOT, capture_output=True).stdout
        != (ROOT / name).read_bytes()
    ]
    report = {
        "inputs": len(names),
        "declaredPackagesMissingOnDisk": undeclared,
        "inputsDifferingFromStagedBlob": differs_from_index,
    }
    if arguments.wheel is not None:
        archive = zipfile.ZipFile(arguments.wheel)
        entries = sorted(name for name in archive.namelist()
                         if not name.endswith("/") and ".dist-info/" not in name)
        # The wheel maps scripts/ to its root (package-dir), so every entry
        # name corresponds to the same path under scripts/.
        mapped = {entry: "scripts/" + entry for entry in entries}
        report["wheel"] = arguments.wheel.name
        report["wheelSha256"] = hashlib.sha256(arguments.wheel.read_bytes()).hexdigest()
        report["wheelCodeEntries"] = len(entries)
        report["wheelEntriesNotAmongInputs"] = [
            name for name in entries if mapped[name] not in names]
        report["inputsMissingFromWheel"] = [name for name in names if name not in mapped.values()]
        report["wheelEntriesDifferingFromInputs"] = [
            name for name in entries
            if mapped[name] in names and archive.read(name) != (ROOT / mapped[name]).read_bytes()
        ]
    print(json.dumps(report, indent=2))
    ok = not any(report[key] for key in report if isinstance(report[key], list))
    print("wheel-inputs:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
