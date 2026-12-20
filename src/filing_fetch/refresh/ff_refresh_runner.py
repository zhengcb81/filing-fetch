"""Compatibility entry for the local scheduled-refresh runner."""

from datetime import datetime

from filing_fetch.refresh.ff_refresh_contracts import Deployment
from filing_fetch.refresh.ff_refresh_feedback import NativeRefreshFeedback
from filing_fetch.refresh.ff_refresh_store import RefreshStore
from filing_fetch.usecases.refresh_ports import RefreshOwners as Ports
from filing_fetch.usecases.refresh_ports import ResumeExistingRead
from filing_fetch.usecases.scheduled_refresh import run_tick as run_scheduled_tick

__all__ = ["Ports", "run_tick"]


def run_tick(
    store: RefreshStore, ports: Ports, options: Deployment, *,
    now: datetime, resume_read: ResumeExistingRead | None = None,
) -> None:
    run_scheduled_tick(
        store, ports, options, feedback=NativeRefreshFeedback(store), now=now, resume_read=resume_read,
    )
