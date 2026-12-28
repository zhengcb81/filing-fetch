"""Thin CLI shim; implementation: filing_fetch.transcripts.fetch_transcript."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __name__ == "__main__":
    from filing_fetch.transcripts.fetch_transcript import console_main

    raise SystemExit(console_main())
