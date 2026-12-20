"""Deprecated compatibility shim; implementation: filing_fetch.statements.ff_financial_statements."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from filing_fetch.statements.ff_financial_statements import *  # noqa: E402,F401,F403
