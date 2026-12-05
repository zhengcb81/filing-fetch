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
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import uuid

HOME = Path.home()
SKILL = "filing-fetch"
CANONICAL = Path(__file__).resolve().parents[1]
ROOT_FILES = ("SKILL.md", "CHANGELOG.md")
ROOT_DIRS = ("references", "scripts")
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
DESTINATIONS = tuple(HOME / name / "skills" for name in (".agents", ".claude", ".codex"))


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
    canonical: Path, *, include_config: bool = True, errors: list[dict] | None = None
) -> dict[str, str]:
    """One ownership/hash implementation; diagnostics may retain read failures."""
    result = {}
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


def _runtime_snapshot() -> tuple[dict[str, str], list[dict]]:
    errors: list[dict] = []
    return manifest(CANONICAL, include_config=False, errors=errors), errors


def _runtime_diagnostics(
    root: Path, scope: list[str], expected: dict[str, str], source_errors: list[dict]
) -> dict:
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
    return {
        "full_runtime_drift": sorted(drift),
        "outside_scope_runtime_drift": sorted(drift - set(scope)),
        "runtime_diagnostic_errors": errors,
        "runtime_byte_complete": not drift and not errors,
        "runtime_execution_validation": "NOT_EVALUATED",
    }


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


def plan_installations(destinations: tuple[Path, ...], files: list[str] | None = None) -> dict:
    scope = _scope(files)
    expected = {name: _sha(_safe_path(CANONICAL, name)) for name in scope}
    runtime, runtime_errors = _runtime_snapshot()
    targets: dict[str, dict] = {}
    for destination in destinations:
        root = (destination / SKILL).resolve()
        key = os.path.normcase(str(root))
        if key in targets:
            targets[key]["destinations"].append(str(destination))
            continue
        row = {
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
        row.update(_runtime_diagnostics(root, scope, runtime, runtime_errors))
        targets[key] = row
    return {
        "schema_version": "ff-install-plan/1",
        "scope": scope,
        "source_sha256": expected,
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
        name = parent / (".ff-install-" + uuid.uuid4().hex[:12])
        try:
            return os.open(name, flags, 0o600), name
        except FileExistsError:
            continue
    raise FileExistsError("install staging collision limit reached (8 attempts)")


def _apply(plan: dict) -> dict:
    rows = []
    for planned in plan["targets"]:
        root = Path(planned["physical_target"])
        row = {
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
            try:
                source = _safe_path(CANONICAL, relative)
                content = source.read_bytes()
                expected = plan["source_sha256"][relative]
                if hashlib.sha256(content).hexdigest() != expected:
                    raise ValueError(f"source changed: {relative}")
                target = _safe_path(root, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary = _stage_file(target.parent)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                shutil.copystat(source, temporary)
                if _sha(temporary) != expected or _sha(_safe_path(CANONICAL, relative)) != expected:
                    raise ValueError(f"source changed during staging: {relative}")
                target = _safe_path(root, relative)
                if _target_sha(target) != planned["before_sha256"][relative]:
                    raise TargetConflict(f"target changed: {relative}")
                os.replace(temporary, target)
                row["written"].append(relative)
                row["not_written"].remove(relative)
            except (OSError, ValueError) as error:
                row["errors"].append({"path": relative, "reason": str(error)})
                if isinstance(error, TargetConflict):
                    row["conflicts"].append(relative)
            finally:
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
                Path(row["physical_target"]), plan["scope"], runtime, runtime_errors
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


def sync(destination: Path, files: list[str] | None = None) -> dict:
    return _apply(plan_installations((destination,), files))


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
        "--dest", type=Path, action="append", help="skill parent directory; repeatable"
    )
    parser.add_argument("--file", action="append", help="installable relative file; repeatable")
    parser.add_argument("--json", action="store_true", help="exactly one structured stdout value")
    args = parser.parse_args(argv)
    destinations = tuple(args.dest) if args.dest else DESTINATIONS
    try:
        plan = plan_installations(destinations, args.file)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    errors = any(row["errors"] for row in plan["targets"])
    if args.install:
        value = _apply(plan)
        code = 0 if value["status"] == "completed" else 1
    else:
        value = plan
        changed = any(row["needs_update"] for row in plan["targets"])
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
                print(
                    f"{'DIFF' if row['needs_update'] else 'MATCH'} {row['physical_target']}: {len(row['needs_update'])} drift, {len(row['preserved_config'])} config preserved"
                )
                for relative in row["needs_update"][:20]:
                    print(f"  {relative}")
            state = "MATCH" if row["runtime_byte_complete"] else "INCOMPLETE"
            print(
                f"  full owned runtime bytes: {state}; "
                f"{len(row['outside_scope_runtime_drift'])} outside-scope drift; "
                "execution NOT_EVALUATED"
            )
    for row in value["targets"]:
        for error in row["errors"]:
            print(f"{error['path']}: {error['reason']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    try:
        from cli_bootstrap import cli_bootstrap
    except ImportError:
        from tools.cli_bootstrap import cli_bootstrap

    raise SystemExit(cli_bootstrap(main))
