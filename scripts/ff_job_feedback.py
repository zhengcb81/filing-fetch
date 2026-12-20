"""Deprecated CLI shim; implementation: filing_fetch.jobs.ff_job_feedback."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __name__ == "__main__":
    from filing_fetch.jobs.ff_job_feedback import main
    from filing_fetch.transport.ff_runtime_feedback import cli_exit

    raise SystemExit(cli_exit(main))
