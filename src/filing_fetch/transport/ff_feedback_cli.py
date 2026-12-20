"""Owner of filing-fetch process-entry observation for feedback runs.

The CLI shell binds one process entry, keeps argparse's exit and usage
protocol, and routes a failed entry to the feedback delivery owner. Exception
text and machine inputs never reach the final traceback.

The owner lives beside the flat feedback runtime modules: the adapter package
eagerly imports the catalog adapter, so a module under it would pull the
company-wiki connection into every pure feedback import.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import NoReturn

from filing_fetch.transport.ff_feedback_context import OUT_ENV
from filing_fetch.transport.ff_runtime_log import redact_text, safe_identity
from filing_fetch.transport.ff_feedback_delivery import identity, publish, record_runtime_failure
from filing_fetch.transport.ff_feedback_diagnostic import cause_details


class OwnerArgumentParser(argparse.ArgumentParser):
    """Retain argparse's exit and usage protocol without reflecting a credential."""

    def error(self, message: str) -> NoReturn:
        super().error(redact_text(message))


@dataclass
class CliDiagnostics:
    surface: str
    argv: tuple[str, ...]
    code_version: str
    occurrence: str = field(default_factory=lambda: uuid.uuid4().hex)
    described_error: int | None = None
    warned_steps: set[tuple] = field(default_factory=set)

    def jobs_dir(self):
        for index, arg in enumerate(self.argv):
            if arg == "--jobs-dir" and index + 1 < len(self.argv):
                return self.argv[index + 1]
            if arg.startswith("--jobs-dir="):
                return arg.partition("=")[2]
        return None

    def execution(self):
        input_ref = hashlib.sha256(json.dumps(self.argv, ensure_ascii=True).encode("ascii")).hexdigest()
        return {"surface": self.surface, "code_version": self.code_version, "input_ref": input_ref}

    def note(self, error):
        if error is not None:
            self.described_error = id(error)


STATIC_IMPLEMENTATION_VERSION = "filing-fetch/1.2.0"


def source_package_hashes(root: Path, packages: tuple[str, ...]):
    """Hash a package's installed source with stable relative path identity."""
    for package in packages:
        for path in sorted((root / package).rglob("*.py")):
            logical_path = path.relative_to(root).as_posix().encode("utf-8")
            yield logical_path + b"\0" + hashlib.sha256(path.read_bytes()).digest()


def implementation_version(
    source: str, fallback: str, *, related: tuple[str, ...] = (), packages: tuple[str, ...] = (),
) -> str:
    """Return a deterministic 64-char hex version token without walking source files."""
    _ = (related, packages)
    source_name = Path(source).name if source else ""
    token = f"{STATIC_IMPLEMENTATION_VERSION}:{fallback}:{source_name}"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def observed_cli(surface, *, local_only=False, version: Callable[[], str] | None = None):
    """Bind one process entry, including owner-side validation after argument parsing."""
    def decorate(function):
        static_version = (
            None if version is not None
            else implementation_version(function.__code__.co_filename, "ff-cli/1")
        )

        @wraps(function)
        def run(argv=None):
            code_version = version() if version is not None else (static_version or "ff-cli/1")
            invocation = CliDiagnostics(surface, tuple(sys.argv[1:] if argv is None else argv), code_version)
            try:
                return function(argv, diagnostics=invocation)
            except SystemExit as error:
                if error.code and id(error) != invocation.described_error:
                    _entry_failure(invocation, "argument_error", error, local_only=local_only, no_dispatch=True)
                raise
            except Exception as error:
                if id(error) != invocation.described_error:
                    _entry_failure(invocation, "fatal", error, local_only=local_only)
                raise

        return run
    return decorate


def cli_exit(entry) -> int:
    """Render the final CLI-only traceback without exception text or machine inputs."""
    try:
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors="backslashreplace")
        return entry()
    except Exception as error:
        if sys.stderr is not None:
            try:
                sys.stderr.write("Traceback (most recent call last):\n")
                trace = error.__traceback__
                while trace is not None:
                    code = trace.tb_frame.f_code
                    filename = safe_identity(Path(code.co_filename).name)
                    sys.stderr.write(f'  File "{filename}", line {trace.tb_lineno}\n')
                    trace = trace.tb_next
                sys.stderr.write(f"{safe_identity(type(error).__name__)}\n")
            except (OSError, ValueError):
                # The ingress already retained the original cause through its own sinks.
                pass
        return 1


def _entry_failure(invocation, reason, error, *, local_only, no_dispatch=False):
    if local_only:
        record_runtime_failure(invocation.surface, reason, error, jobs_dir=invocation.jobs_dir(),
                               diagnostics=invocation)
    else:
        cli_failure(invocation.surface, reason, error, jobs_dir=invocation.jobs_dir(), no_dispatch=no_dispatch,
                    diagnostics=invocation)


def cli_failure(surface, reason, error=None, *, jobs_dir=None, no_dispatch=False, diagnostics=None):
    if diagnostics:
        diagnostics.note(error)
    op = diagnostics.occurrence if diagnostics else uuid.uuid4().hex
    base = identity(op, 1, f"{surface}/{op}", f"ff-cli/1/{op}", "ff-cli/1")
    row = dict(
        base,
        check_id="execution-outcome",
        expected="completed",
        actual=reason,
        disposition="deviation",
        issue_key=reason,
    )
    rows = [row]
    if no_dispatch:
        rows.append(
            dict(
                base,
                check_id="provider-start",
                expected="not_started",
                actual="not_started",
                disposition="expected",
            )
        )
        rows.append(
            dict(
                base,
                check_id="provider-usage",
                expected="accounted",
                actual="not_applicable",
                disposition="expected",
            )
        )
    detail = cause_details(error, reason=reason)
    publish(rows, file=os.environ.get(OUT_ENV), jobs_dir=jobs_dir, detail=detail, diagnostics=diagnostics)
    return base["evidence_ref"]
