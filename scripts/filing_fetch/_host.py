"""Host binding for the filing_fetch package.

The published CLI runs from the repository's ``scripts/`` tree; the shared
``ff_*`` modules, the deployment config and the CWP connection live there.
This module derives the repository root statically while the package is the
in-repo source checkout (``scripts/filing_fetch``). A wheel installed away
from the repository has no default deployment config: callers pass
``--config`` or an explicit root, which is also how the hermetic
verifications run.
"""

from __future__ import annotations

from pathlib import Path

# scripts/filing_fetch/_host.py -> parents[0] is the package, [1] scripts/, [2] the repository root.
SKILL_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_COMPANY_WIKI_CONFIG = SKILL_ROOT / "config" / "company_wiki.json"
