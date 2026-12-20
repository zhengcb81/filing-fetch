"""Invocation environment shared by feedback owners and their child processes."""

from __future__ import annotations

import os

OUT_ENV = "RESEARCH_FEEDBACK_OUT"
DIR_ENV = "RESEARCH_FEEDBACK_DIR"
RUN_ENV = "RESEARCH_FEEDBACK_RUN_ID"
ATTEMPT_ENV = "RESEARCH_FEEDBACK_ATTEMPT_ID"


def owner_child_environment():
    """A downstream owner publishes to its own outbox, independently of its caller."""
    return {key: value for key, value in os.environ.items()
            if key not in {OUT_ENV, DIR_ENV, RUN_ENV, ATTEMPT_ENV}}
