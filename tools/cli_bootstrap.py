"""Shared CLI bootstrap and credential-safe exception formatting for repository tools."""

from __future__ import annotations

from collections.abc import Callable
import importlib.util
import logging
from pathlib import Path
import site
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
_LOGGER = logging.getLogger("filing_fetch.tools.cli_bootstrap")


def ensure_scripts_on_path() -> None:
    """Expose sibling scripts/ when running a tool from an uninstalled source checkout."""
    if importlib.util.find_spec("ff_redaction") is None and SCRIPTS_DIR.is_dir():
        site.addsitedir(str(SCRIPTS_DIR))


ensure_scripts_on_path()
from ff_redaction import redact_text as redact_text  # noqa: E402


def configure_utf8_streams() -> None:
    """Ensure Windows consoles never crash while reporting UTF-8 diagnostics."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError) as exc:
            _LOGGER.debug("stream utf-8 reconfigure skipped: %s", type(exc).__name__)


def cli_bootstrap(entry: Callable[..., int | None], *args: Any, **kwargs: Any) -> int:
    """Run a tool entrypoint with UTF-8 console setup and redacted failure reporting."""
    configure_utf8_streams()
    try:
        code = entry(*args, **kwargs)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - top-level CLI boundary
        _LOGGER.debug("tool entrypoint failed: %s", type(exc).__name__, exc_info=True)
        stream = sys.stderr
        if stream is not None:
            try:
                stream.write(f"error: {type(exc).__name__}: {redact_text(str(exc))}\n")
                stream.flush()
            except (OSError, ValueError) as write_err:
                _LOGGER.debug("tool stderr write failed: %s", type(write_err).__name__)
        return 1
    return 0 if code is None else int(code)
