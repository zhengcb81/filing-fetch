"""Fast pre-push quality gate for filing-fetch: ruff, mypy, and offline pytest."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    py = sys.executable
    steps = [
        ("ruff", [py, "-B", "-m", "ruff", "check", "src", "scripts", "tests", "tools"]),
        ("mypy", [py, "-B", "-m", "mypy", "src"]),
        (
            "pytest",
            [py, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests", "-m", "not live and not posix_only"],
        ),
    ]
    for label, cmd in steps:
        print(f"[pre_push_gate] {label}...", flush=True)
        rc = subprocess.run(cmd, cwd=PROJECT_ROOT, check=False).returncode
        if rc != 0:
            print(f"[pre_push_gate] {label}: FAIL ({rc})", file=sys.stderr)
            return rc
        print(f"[pre_push_gate] {label}: PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
