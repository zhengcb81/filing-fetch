"""Deprecated CLI shim; implementation: filing_fetch.jobs.fetch_filing."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __name__ == "__main__":
    from filing_fetch.cli.short_filing import main as _cli_main
    from filing_fetch.transport.ff_runtime_feedback import cli_exit

    raise SystemExit(cli_exit(_cli_main))
