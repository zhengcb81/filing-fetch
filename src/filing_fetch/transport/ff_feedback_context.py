"""Invocation environment and diagnostics context shared by feedback owners."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import uuid

OUT_ENV = "RESEARCH_FEEDBACK_OUT"
DIR_ENV = "RESEARCH_FEEDBACK_DIR"
RUN_ENV = "RESEARCH_FEEDBACK_RUN_ID"
ATTEMPT_ENV = "RESEARCH_FEEDBACK_ATTEMPT_ID"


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
        input_ref = hashlib.sha256(
            json.dumps(self.argv, ensure_ascii=True).encode("ascii")
        ).hexdigest()
        return {"surface": self.surface, "code_version": self.code_version, "input_ref": input_ref}

    def note(self, error):
        if error is not None:
            self.described_error = id(error)


def owner_child_environment():
    """A downstream owner publishes to its own outbox, independently of its caller."""
    return {key: value for key, value in os.environ.items()
            if key not in {OUT_ENV, DIR_ENV, RUN_ENV, ATTEMPT_ENV}}
