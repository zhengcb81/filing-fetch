"""Explicit, scoped filing-fetch installation; never sweep an installed tree.

``--check`` reports package drift; ``--plan`` is a zero-write preview;
``--install`` is the only writing action. Repeat ``--file`` to select an
exact subset, and use ``--json`` for one structured stdout value. Existing
configuration, output, credentials and unknown files are user state: they
are never removed. The public config template only initializes a missing
configuration. An interrupted install reports its actual partial writes;
running it again writes only the remaining differences.

Plan/result rows additionally diagnose the full package-owned runtime (excluding
preserved user configuration). These reads never widen the requested write scope
or scan installed unknown files. ``completed`` and ``--check`` remain scope-only
copy results; ``runtime_byte_complete`` says only whether owned bytes match the
current canonical package. Fresh-process execution is always NOT_EVALUATED here.
Outside-scope read errors stay diagnostic and never become a new copy gate.
Pass ``--check-orphans`` (or call ``detect_orphan_files``) to explicitly report
retired files in owned ``src/``, ``scripts/`` and ``references/`` subtrees that are no
longer in the canonical manifest, without reading their bytes or touching user
configuration or credentials.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import stat as stat_mod
import sys
import time
from typing import Any
import uuid

SKILL = "filing-fetch"
CANONICAL = Path(__file__).resolve().parents[1]
ROOT_FILES = ("SKILL.md", "CHANGELOG.md")
ROOT_DIRS = ("references", "scripts", "src")
CONFIG_FILES = ("config/company_wiki.json",)
IGNORED_DIRS = {
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".codegraph",
    ".codex",
    ".git",
    ".runs",
    ".env",
}
CREDENTIAL_MARKERS = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "credential",
    "private_key",
    "passphrase",
    "password",
)
CREDENTIAL_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".log")
DEFAULT_DESTINATION_PARTS: tuple[tuple[str, ...], ...] = (
    (".agents", "skills"),
    (".claude", "skills"),
    (".codex", "skills"),
    (".gemini", "config", "skills"),
)
TRANSIENT_REPLACE_WINERRORS = frozenset({5, 32, 33})
_REPLACE_RETRY_ATTEMPTS = 6
_REPLACE_RETRY_DELAY_SECONDS = 0.05
_STAGING_PREFIX = ".ff-install-"


def default_destinations(home: Path | None = None) -> tuple[Path, ...]:
    """Resolve the four default global skill roots lazily."""
    base = Path.home() if home is None else home
    return tuple(base.joinpath(*parts) for parts in DEFAULT_DESTINATION_PARTS)


class TargetConflict(OSError):
    """The requested target changed after observing its original bytes."""


def _excluded(relative: Path) -> bool:
    name = relative.name.lower()
    return (
        name.startswith(".env")
        or any(marker in name for marker in CREDENTIAL_MARKERS)
        or name.endswith(CREDENTIAL_SUFFIXES)
        or bool(set(relative.parts) & IGNORED_DIRS)
        or relative.suffix in {".pyc", ".pyo"}
    )


def installable(canonical: Path) -> list[Path]:
    files = [canonical / name for name in (*ROOT_FILES, *CONFIG_FILES)]
    for directory in ROOT_DIRS:
        base = canonical / directory
        if base.is_dir():
            files.extend(
                path
                for path in base.rglob("*")
                if path.is_file() and not _excluded(path.relative_to(canonical))
            )
    return sorted(set(files))


def _safe_path(root: Path, relative: str) -> Path:
    """Root aliases are supported; links below a selected root are not followed."""
    if root.resolve() != root.absolute():
        raise ValueError("physical install/source root changed")
    current = root
    for part in PurePosixPath(relative).parts:
        current /= part
        try:
            stat = current.lstat()
        except FileNotFoundError:
            continue
        if current.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"linked selected path: {relative}")
    if not current.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"selected path escaped root: {relative}")
    return current


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _target_sha(path: Path) -> str | None:
    return _sha(path) if path.exists() else None


def manifest(
    canonical: Path, *, include_config: bool = True, errors: list[dict[str, str]] | None = None
) -> dict[str, str]:
    """One ownership/hash implementation; diagnostics may retain read failures."""
    result: dict[str, str] = {}
    for path in installable(canonical):
        relative = path.relative_to(canonical).as_posix()
        if not include_config and relative in CONFIG_FILES:
            continue
        try:
            result[relative] = _sha(_safe_path(canonical, relative))
        except (OSError, ValueError) as error:
            if errors is None:
                raise
            errors.append({"path": relative, "reason": str(error), "stage": "source"})
    return result


def _runtime_snapshot() -> tuple[dict[str, str], list[dict[str, str]]]:
    errors: list[dict[str, str]] = []
    return manifest(CANONICAL, include_config=False, errors=errors), errors


def _is_windows() -> bool:
    return os.name == "nt"


def _lstat_link_or_reparse(path: Path) -> tuple[bool, os.stat_result | None]:
    """Single-lstat check for symlink or Windows reparse point."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, None
    reparse_flag = getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    is_link = stat_mod.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & reparse_flag
    )
    return is_link, info


def _scan_owned_subtree_orphans(
    root: Path, expected_manifest: set[str]
) -> tuple[list[str], list[dict[str, str]]]:
    """Detect files in owned src/, scripts/ & references/ subtrees absent from current manifest.

    Pure read-only path scan: never reads file bytes, never enters config/ or
    credential files, never follows symlinks/reparse points, never deletes files.
    """
    orphans: list[str] = []
    errors: list[dict[str, str]] = []
    try:
        root_link, root_stat = _lstat_link_or_reparse(root)
    except OSError as error:
        errors.append({"path": ".", "reason": str(error), "stage": "orphan_scan"})
        return orphans, errors
    if root_stat is None:
        return orphans, errors
    if root_link or root.resolve() != root.absolute():
        errors.append(
            {"path": ".", "reason": "physical install root changed", "stage": "orphan_scan"}
        )
        return orphans, errors
    resolved_root = root.resolve()
    for directory in ROOT_DIRS:
        base = root / directory
        try:
            is_link, base_stat = _lstat_link_or_reparse(base)
        except OSError as error:
            errors.append({"path": directory, "reason": str(error), "stage": "orphan_scan"})
            continue
        if is_link:
            errors.append(
                {
                    "path": directory,
                    "reason": f"linked owned subtree: {directory}",
                    "stage": "orphan_scan",
                }
            )
            continue
        if base_stat is None or not stat_mod.S_ISDIR(base_stat.st_mode):
            continue
        stack: list[Path] = [base]
        while stack:
            current = stack.pop()
            try:
                entries = sorted(current.iterdir(), key=lambda p: p.name)
            except OSError as error:
                rel_dir = current.relative_to(root).as_posix()
                errors.append({"path": rel_dir, "reason": str(error), "stage": "orphan_scan"})
                continue
            for entry in entries:
                relative = entry.relative_to(root)
                rel_posix = relative.as_posix()
                if entry.name.startswith(_STAGING_PREFIX) or _excluded(relative):
                    continue
                try:
                    entry_is_link, entry_stat = _lstat_link_or_reparse(entry)
                except OSError as error:
                    errors.append(
                        {"path": rel_posix, "reason": str(error), "stage": "orphan_scan"}
                    )
                    continue
                if entry_is_link:
                    errors.append(
                        {
                            "path": rel_posix,
                            "reason": f"linked orphan candidate: {rel_posix}",
                            "stage": "orphan_scan",
                        }
                    )
                    continue
                if entry_stat is None:
                    continue
                try:
                    if not entry.resolve().is_relative_to(resolved_root):
                        errors.append(
                            {
                                "path": rel_posix,
                                "reason": f"path escaped root: {rel_posix}",
                                "stage": "orphan_scan",
                            }
                        )
                        continue
                except OSError as error:
                    errors.append({"path": rel_posix, "reason": str(error), "stage": "orphan_scan"})
                    continue
                if stat_mod.S_ISDIR(entry_stat.st_mode):
                    stack.append(entry)
                elif stat_mod.S_ISREG(entry_stat.st_mode) and rel_posix not in expected_manifest:
                    orphans.append(rel_posix)
    return sorted(orphans), errors


def detect_orphan_files(destination: Path, *, canonical: Path | None = None) -> list[str]:
    """Report files under owned src/, scripts/ & references/ absent from canonical manifest."""
    source_root = CANONICAL if canonical is None else canonical
    expected = {path.relative_to(source_root).as_posix() for path in installable(source_root)}
    root = (destination / SKILL).resolve()
    orphans, errors = _scan_owned_subtree_orphans(root, expected)
    if errors:
        raise ValueError(errors[0]["reason"])
    return orphans


def _orphan_diagnostics(
    root: Path, expected_paths: set[str], *, enabled: bool
) -> dict[str, Any]:
    if not enabled:
        return {
            "orphan_files": None,
            "orphan_check_errors": [],
            "orphan_scan": "NOT_EVALUATED",
        }
    orphans, errors = _scan_owned_subtree_orphans(root, expected_paths)
    return {
        "orphan_files": orphans,
        "orphan_check_errors": errors,
        "orphan_scan": "EVALUATED",
    }


def _runtime_diagnostics(
    root: Path,
    scope: list[str],
    expected: dict[str, str],
    source_errors: list[dict[str, str]],
    *,
    check_orphans: bool = False,
) -> dict[str, Any]:
    """Read only known owned files, without following links or claiming execution."""
    errors = list(source_errors)
    drift = {error["path"] for error in source_errors}
    for relative, digest in expected.items():
        try:
            if _target_sha(_safe_path(root, relative)) != digest:
                drift.add(relative)
        except (OSError, ValueError) as error:
            drift.add(relative)
            errors.append({"path": relative, "reason": str(error), "stage": "target"})
    result: dict[str, Any] = {
        "full_runtime_drift": sorted(drift),
        "outside_scope_runtime_drift": sorted(drift - set(scope)),
        "runtime_diagnostic_errors": errors,
        "runtime_byte_complete": not drift and not errors,
        "runtime_execution_validation": "NOT_EVALUATED",
    }
    known_owned_paths = set(expected) | {error["path"] for error in source_errors}
    result.update(_orphan_diagnostics(root, known_owned_paths, enabled=check_orphans))
    return result


def _scope(files: list[str] | None) -> list[str]:
    available = {path.relative_to(CANONICAL).as_posix() for path in installable(CANONICAL)}
    if files is None:
        return sorted(available)
    for relative in files:
        parsed = PurePosixPath(relative)
        if (
            not relative
            or not parsed.parts
            or "\\" in relative
            or parsed.is_absolute()
            or ".." in parsed.parts
            or str(parsed) != relative
            or ":" in parsed.parts[0]
            or relative not in available
        ):
            raise ValueError(f"not an installable relative file: {relative!r}")
    return sorted(set(files))


def plan_installations(
    destinations: tuple[Path, ...],
    files: list[str] | None = None,
    *,
    check_orphans: bool = False,
) -> dict[str, Any]:
    scope = _scope(files)
    expected = {name: _sha(_safe_path(CANONICAL, name)) for name in scope}
    runtime, runtime_errors = _runtime_snapshot()
    targets: dict[str, dict[str, Any]] = {}
    for destination in destinations:
        root = (destination / SKILL).resolve()
        key = os.path.normcase(str(root))
        if key in targets:
            targets[key]["destinations"].append(str(destination))
            continue
        row: dict[str, Any] = {
            "physical_target": str(root),
            "destinations": [str(destination)],
            "needs_update": [],
            "preserved_config": [],
            "before_sha256": {},
            "errors": [],
        }
        for relative in scope:
            path = root / relative
            # Never read or replace existing user configuration, even when a
            # template's bytes differ. Missing configuration is initialized.
            if relative in CONFIG_FILES and (path.exists() or path.is_symlink()):
                row["preserved_config"].append(relative)
                continue
            try:
                actual = _target_sha(_safe_path(root, relative))
                row["before_sha256"][relative] = actual
                if actual != expected[relative]:
                    row["needs_update"].append(relative)
            except (OSError, ValueError) as error:
                row["needs_update"].append(relative)
                row["errors"].append({"path": relative, "reason": str(error)})
        row.update(
            _runtime_diagnostics(
                root, scope, runtime, runtime_errors, check_orphans=check_orphans
            )
        )
        targets[key] = row
    return {
        "schema_version": "ff-install-plan/1",
        "scope": scope,
        "source_sha256": expected,
        "check_orphans": check_orphans,
        "targets": list(targets.values()),
    }


def installation_diff(destination: Path, files: list[str] | None = None) -> list[str]:
    """Compare only package-owned files; user configuration/residue is not drift."""
    plan = plan_installations((destination,), files)
    row = plan["targets"][0]
    if row["errors"]:
        raise ValueError(row["errors"][0]["reason"])
    return row["needs_update"]


def _stage_file(parent: Path) -> tuple[int, Path]:
    """Exclusive same-directory staging with finite collision handling.

    Windows tempfile treats some PermissionErrors as name collisions and may
    spin through TMP_MAX candidates. Permissions are not collisions: surface
    them immediately, retaining the real error and selected-file scope.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for _ in range(8):
        name = parent / (_STAGING_PREFIX + uuid.uuid4().hex[:12] + ".tmp")
        try:
            return os.open(name, flags, 0o600), name
        except FileExistsError:
            continue
    raise FileExistsError("install staging collision limit reached (8 attempts)")


def _is_existing_directory(path: Path) -> bool:
    try:
        return stat_mod.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _replace_with_retry(
    source: Path,
    target: Path,
    *,
    max_attempts: int = _REPLACE_RETRY_ATTEMPTS,
    base_delay_seconds: float = _REPLACE_RETRY_DELAY_SECONDS,
) -> None:
    """Retry atomic os.replace on transient Windows sharing locks (WinError 5/32/33)."""
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be an integer >= 1")
    if isinstance(base_delay_seconds, bool) or not isinstance(base_delay_seconds, (int, float)):
        raise ValueError("base_delay_seconds must be a finite number >= 0")
    try:
        base_delay = float(base_delay_seconds)
    except OverflowError as exc:
        raise ValueError("base_delay_seconds must be a finite number >= 0") from exc
    if not math.isfinite(base_delay) or base_delay < 0:
        raise ValueError("base_delay_seconds must be a finite number >= 0")
    max_delay = 0.25
    for attempt in range(1, max_attempts + 1):
        try:
            os.replace(source, target)
            return
        except OSError as error:
            winerror = getattr(error, "winerror", None)
            if (
                not _is_windows()
                or winerror not in TRANSIENT_REPLACE_WINERRORS
                or (winerror == 5 and _is_existing_directory(target))
                or attempt >= max_attempts
            ):
                raise
            if base_delay == 0.0:
                delay = 0.0
            elif base_delay >= max_delay:
                delay = max_delay
            else:
                try:
                    delay = min(base_delay * attempt, max_delay)
                except OverflowError:
                    delay = max_delay
            time.sleep(delay)


def _apply(plan: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    check_orphans = bool(plan.get("check_orphans", False))
    for planned in plan["targets"]:
        root = Path(planned["physical_target"])
        row: dict[str, Any] = {
            "physical_target": str(root),
            "destinations": planned["destinations"],
            "written": [],
            "not_written": list(planned["needs_update"]),
            "conflicts": [],
            "preserved_config": planned["preserved_config"],
            "errors": list(planned["errors"]),
        }
        rows.append(row)
        if row["errors"]:
            continue
        for relative in planned["needs_update"]:
            temporary = None
            descriptor: int | None = None
            try:
                source = _safe_path(CANONICAL, relative)
                content = source.read_bytes()
                expected = plan["source_sha256"][relative]
                if hashlib.sha256(content).hexdigest() != expected:
                    raise ValueError(f"source changed: {relative}")
                target = _safe_path(root, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary = _stage_file(target.parent)
                stream = os.fdopen(descriptor, "wb")
                descriptor = None
                with stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                shutil.copystat(source, temporary)
                if _sha(temporary) != expected or _sha(_safe_path(CANONICAL, relative)) != expected:
                    raise ValueError(f"source changed during staging: {relative}")
                target = _safe_path(root, relative)
                if _target_sha(target) != planned["before_sha256"][relative]:
                    raise TargetConflict(f"target changed: {relative}")
                _replace_with_retry(temporary, target)
                row["written"].append(relative)
                row["not_written"].remove(relative)
            except (OSError, ValueError) as error:
                row["errors"].append({"path": relative, "reason": str(error)})
                if isinstance(error, TargetConflict):
                    row["conflicts"].append(relative)
            finally:
                if descriptor is not None:
                    with contextlib.suppress(OSError):
                        os.close(descriptor)
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError as error:
                        row["errors"].append(
                            {
                                "path": relative,
                                "reason": f"temporary cleanup failed: {error}",
                                "temporary_path": str(temporary),
                            }
                        )
            if row["errors"]:
                break
    # Re-read after actual writes, including outside-scope changes since plan.
    # Diagnostics never feed copy failure/exit status or mutate the write list.
    runtime, runtime_errors = _runtime_snapshot()
    for row in rows:
        row.update(
            _runtime_diagnostics(
                Path(row["physical_target"]),
                plan["scope"],
                runtime,
                runtime_errors,
                check_orphans=check_orphans,
            )
        )
    failed = any(row["errors"] for row in rows)
    written = any(row["written"] for row in rows)
    status = "partial" if failed and written else "failed" if failed else "completed"
    return {
        "schema_version": "ff-install-result/1",
        "status": status,
        "scope": plan["scope"],
        "targets": rows,
    }


def sync(
    destination: Path,
    files: list[str] | None = None,
    *,
    check_orphans: bool = False,
) -> dict[str, Any]:
    return _apply(plan_installations((destination,), files, check_orphans=check_orphans))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check, plan or install the filing-fetch skill")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="read-only selected-scope check; exit 1 on scoped drift, full runtime separately diagnosed",
    )
    mode.add_argument(
        "--plan", action="store_true", help="zero-write plan with current byte differences"
    )
    mode.add_argument(
        "--install", action="store_true", help="write only changed selected package files"
    )
    parser.add_argument(
        "--dest",
        "--destination",
        dest="dest",
        type=Path,
        action="append",
        help="skill parent directory; repeatable",
    )
    parser.add_argument("--file", action="append", help="installable relative file; repeatable")
    parser.add_argument(
        "--check-orphans",
        action="store_true",
        help="detect retired files under owned src/, scripts/ & references/ not in canonical manifest (read-only)",
    )
    parser.add_argument("--json", action="store_true", help="exactly one structured stdout value")
    args = parser.parse_args(argv)
    destinations = tuple(args.dest) if args.dest else default_destinations()
    try:
        plan = plan_installations(destinations, args.file, check_orphans=args.check_orphans)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    errors = any(row["errors"] or row["orphan_check_errors"] for row in plan["targets"])
    if args.install:
        value = _apply(plan)
        code = 0 if value["status"] == "completed" else 1
    else:
        value = plan
        changed = any(
            row["needs_update"] or (args.check_orphans and bool(row["orphan_files"]))
            for row in plan["targets"]
        )
        code = 2 if errors else 1 if args.check and changed else 0
    if args.json:
        # ASCII JSON is independent of a Windows console's current code page.
        print(json.dumps(value))
    else:
        for row in value["targets"]:
            if args.install:
                print(
                    f"{value['status']} {row['physical_target']}: {len(row['written'])} written, {len(row['not_written'])} not written, {len(row['preserved_config'])} config preserved"
                )
            else:
                has_orphans = row["orphan_scan"] == "EVALUATED" and bool(row["orphan_files"])
                label = "DIFF" if (row["needs_update"] or has_orphans) else "MATCH"
                orphan_suffix = (
                    f", {len(row['orphan_files'])} orphan(s)"
                    if row["orphan_scan"] == "EVALUATED"
                    else ""
                )
                print(
                    f"{label} {row['physical_target']}: {len(row['needs_update'])} drift"
                    f"{orphan_suffix}, {len(row['preserved_config'])} config preserved"
                )
                for relative in row["needs_update"][:20]:
                    print(f"  {relative}")
            state = "MATCH" if row["runtime_byte_complete"] else "INCOMPLETE"
            print(
                f"  full owned runtime bytes: {state}; "
                f"{len(row['outside_scope_runtime_drift'])} outside-scope drift; "
                "execution NOT_EVALUATED"
            )
            if row["orphan_scan"] == "EVALUATED":
                orphans = row["orphan_files"] or []
                print(f"  orphan files in owned subtrees: {len(orphans)}")
                for relative in orphans[:20]:
                    print(f"    orphan: {relative}")
    for row in value["targets"]:
        for err in (*row["errors"], *row["orphan_check_errors"]):
            print(f"{err['path']}: {err['reason']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    try:
        from cli_bootstrap import cli_bootstrap
    except ImportError:
        from tools.cli_bootstrap import cli_bootstrap

    raise SystemExit(cli_bootstrap(main))
