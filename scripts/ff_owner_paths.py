"""Select the deployment owner once, independently of the installed code location."""

from __future__ import annotations

from argparse import ArgumentParser
import os
from pathlib import Path

from ff_errors import FilingFetchError


OWNER_ENV = "FILING_FETCH_OWNER_ROOT"
_CODE_DIR = Path(__file__).resolve().parent


def _source_root() -> Path | None:
    checkout = _CODE_DIR.parent
    if _CODE_DIR.name.casefold() != "scripts":
        return None
    if any(_CODE_DIR.glob("filing_fetch-*.dist-info")):
        return None
    if (checkout / "SKILL.md").is_file() or (checkout / ".git").exists():
        return checkout
    return None


SOURCE_ROOT = _source_root()


def _deployment_root() -> Path | None:
    configured = os.environ.get(OWNER_ENV)
    if configured:
        try:
            root = Path(configured).expanduser()
        except (RuntimeError, ValueError):
            return None
        return root if root.is_absolute() else None
    return SOURCE_ROOT


OWNER_ROOT = _deployment_root()
DEFAULT_JOBS_DIR = None if OWNER_ROOT is None else OWNER_ROOT / ".ff_jobs"
DEFAULT_CONFIG = None if OWNER_ROOT is None else OWNER_ROOT / "config" / "company_wiki.json"
DEFAULT_T3_DIR = None if OWNER_ROOT is None else OWNER_ROOT / ".ff_t3_assurance"


def require_jobs_for_dispatch(jobs_dir: Path | None) -> None:
    if jobs_dir is None and DEFAULT_JOBS_DIR is None:
        raise FilingFetchError(
            f"--jobs-dir or {OWNER_ENV} is required to start acquisition", code="config_error",
        )


def require_owner_path(parser: ArgumentParser, selected: Path | None, flag: str) -> Path:
    if selected is None:
        parser.error(f"{flag} or {OWNER_ENV} is required for this installed command")
    return selected


def configured_wiki_path(config: Path | None) -> Path:
    selected = config or DEFAULT_CONFIG
    if selected is None:
        raise FilingFetchError(
            f"--config or {OWNER_ENV} is required for company-wiki", code="config_error",
        )
    return selected


def config_owner_base(config: Path | None) -> Path | None:
    return OWNER_ROOT or (config.expanduser().resolve().parent if config is not None else None)
