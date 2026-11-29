"""Print where ``filing_fetch`` is imported from and whether its bytes match a checkout.

Run with any interpreter that has the package (installed wheel or a checkout
on ``sys.path``).  Every installed package file is compared with the file of
the same relative path under ``<checkout>/scripts/filing_fetch``.

Usage:
    python installed_digest.py --checkout <checkout root> [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import filing_fetch


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--json", action="store_true")
    arguments = parser.parse_args()
    installed = Path(filing_fetch.__file__).resolve().parent
    reference = arguments.checkout.resolve(strict=True) / "scripts" / "filing_fetch"
    installed_files = sorted(path for path in installed.rglob("*.py") if "__pycache__" not in path.parts)
    reference_files = sorted(path for path in reference.rglob("*.py") if "__pycache__" not in path.parts)
    installed_names = [path.relative_to(installed).as_posix() for path in installed_files]
    reference_names = [path.relative_to(reference).as_posix() for path in reference_files]
    same_names = installed_names == reference_names
    differing = [
        path.relative_to(installed).as_posix() for path in installed_files
        if not (reference / path.relative_to(installed)).is_file()
        or _digest(path) != _digest(reference / path.relative_to(installed))
    ]
    report = {
        "interpreter": sys.executable,
        "python": sys.version.split()[0],
        "package": installed.as_posix(),
        "files": len(installed_files),
        "same_file_names": same_names,
        "differing_files": differing,
        # One digest over every package file, in sorted order.
        "package_sha256": hashlib.sha256(
            "".join(_digest(path) for path in installed_files).encode("ascii")).hexdigest(),
    }
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report, ensure_ascii=False))
    return 0 if same_names and not differing else 1


if __name__ == "__main__":
    raise SystemExit(main())
