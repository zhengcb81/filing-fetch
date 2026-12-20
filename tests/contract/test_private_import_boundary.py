"""P3-07D boundary guard: no source file reaches into another file's private surface.

The layered package used to share a dozen ``_private`` helpers across module
boundaries (domain -> adapters -> usecases), which meant every rename silently
broke a caller in a different layer and no test could see the coupling.  The
helpers are now published under their real names, so this guard pins the result
at zero instead of documenting an allowance.

A *cross-file private import* is:

* a private symbol  -- ``from module import _name`` (single underscore, not dunder)
* a private module  -- ``from package._module import name`` or ``import package._module``

A private LOCAL alias (``from module import public as _private``) is deliberately
NOT counted: it renames a name the exporting module already publishes, so it
hides no provenance and creates no cross-layer coupling.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SRC = ROOT / "src"


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _private_parts(module: str) -> list[str]:
    return [part for part in module.split(".") if _is_private(part)]


def _scan_source(relative: str, source: str) -> list[str]:
    found: list[str] = []
    tree = ast.parse(source, filename=relative)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            origin = ("." * node.level) + module
            for part in _private_parts(module):
                found.append(f"{relative}:{node.lineno}: private module '{part}' from '{origin}'")
            for alias in node.names:
                if _is_private(alias.name):
                    found.append(f"{relative}:{node.lineno}: private symbol '{alias.name}' from '{origin}'")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                for part in _private_parts(alias.name):
                    found.append(f"{relative}:{node.lineno}: private module '{part}' in 'import {alias.name}'")
    return found


def _scan() -> list[str]:
    found: list[str] = []
    for base in (SCRIPTS, SRC):
        for path in sorted(base.rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            found.extend(_scan_source(relative, path.read_text(encoding="utf-8")))
    return found


def test_scripts_have_no_cross_file_private_imports() -> None:
    violations = _scan()
    assert violations == [], "cross-file private imports:\n" + "\n".join(violations)


def test_private_import_scanner_catches_absolute_and_relative_violations() -> None:
    """Positive control proving the AST boundary scanner rejects private imports."""
    sample = (
        "from filing_fetch._clock import monotonic\n"
        "from fetch_filing import _private_helper\n"
        "from ._host import host_path\n"
        "from .requests import _hidden_flag\n"
        "import filing_fetch._secret\n"
        "from filing_fetch.clock import monotonic as _local_alias\n"
    )
    violations = _scan_source("scripts/synthetic_probe.py", sample)
    assert len(violations) == 5, violations
    assert any("'_clock'" in item for item in violations)
    assert any("'_private_helper'" in item for item in violations)
    assert any("'_host'" in item for item in violations)
    assert any("'_hidden_flag'" in item for item in violations)
    assert any("'_secret'" in item for item in violations)
    assert not any("_local_alias" in item for item in violations)


def test_adapters_package_does_not_eagerly_import_the_catalog() -> None:
    """``adapters.catalog`` imports ``adapters.transport``; an eager re-export cycles."""
    source = (SRC / "filing_fetch" / "adapters" / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    eager = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.ImportFrom)
            and (node.module or "").endswith("adapters.catalog")
        )
        or (
            isinstance(node, ast.Import)
            and any(alias.name.endswith("adapters.catalog") for alias in node.names)
        )
    ]
    assert eager == [], "adapters/__init__.py must resolve catalog names lazily"


def test_promoted_helpers_keep_their_public_names() -> None:
    """The published names must exist as real definitions, not as private aliases."""
    expected = {
        "src/filing_fetch/domain/identity.py": (
            "resolved_company_identity",
            "resolved_source_identity",
            "same_issuer_identity",
        ),
        "src/filing_fetch/domain/requests.py": ("download_intent", "use_source_query"),
        "src/filing_fetch/domain/resolutions.py": ("resolution_trace", "source_candidate"),
        "src/filing_fetch/domain/stats.py": ("normalize_stats", "record_download_events"),
        "src/filing_fetch/adapters/legacy_resolution.py": ("handle_from_resolution",),
        "src/filing_fetch/adapters/catalog.py": ("run_source_query", "run_legacy_filing_command"),
    }
    for relative, names in expected.items():
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        defined = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
        missing = sorted(set(names) - defined)
        assert missing == [], f"{relative} lost public definitions: {missing}"
