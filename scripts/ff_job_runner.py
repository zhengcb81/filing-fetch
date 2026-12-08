"""Bind the published durable job entrypoints to the existing owner implementations."""

from __future__ import annotations

import os
from pathlib import Path

import ff_job_engines
from ff_job_observation import JobObservations
from ff_job_store import JobStore
from ff_runtime_feedback import ATTEMPT_ENV, FEEDBACK_SOURCE_FILES, RUN_ENV, implementation_version
from ff_runtime_log import safe_identity
from filing_fetch.domain.settings import FFSettings
from filing_fetch.usecases import job_actions, job_execution
from filing_fetch.usecases.job_state import RunCoordinates


_RUNNER_VERSION = implementation_version(
    __file__, "ff-job/1",
    related=(
        ff_job_engines.__file__, *FEEDBACK_SOURCE_FILES, "ff_job_recovery.py", "ff_job_contracts.py",
        "ff_job_errors.py", "ff_job_spend_contract.py",
        "ff_job_observation.py", "ff_job_store.py", "ff_configuration.py",
        "ff_transcript_entrypoint.py", "transcript_companion.py", "transcript_tool_transport.py",
        "transcript_view_transport.py",
        "ff_et_process.py", "ff_et_configuration.py", "ff_deployment_files.py",
        "transcript_reuse_selection.py",
        "ff_catalog_retry.py", "ff_provider_cause.py", "ff_request_diagnostic_contract.py",
        "ff_source_failure.py", "ff_operation_usage.py",
        "ff_financial_statements.py", "ff_statement_usecase.py", "ff_statement_feedback.py",
    ),
    packages=("filing_fetch",),
)


def run_job(
    store: JobStore,
    owner_job_id: str,
    *,
    config_path: Path | None,
    timeout_seconds: float | None = None,
    settings: FFSettings | None = None,
) -> tuple[dict, bool]:
    """Keep all durable state on the selected owner's existing store."""
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    effective_timeout = (
        effective_settings.filing_timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    run_id, attempt_id = os.environ.get(RUN_ENV), os.environ.get(ATTEMPT_ENV)
    coordinates = RunCoordinates(
        owner_pid=os.getpid(), code_version=_RUNNER_VERSION,
        run_id=safe_identity(run_id) if run_id else None,
        attempt_id=safe_identity(attempt_id) if attempt_id else None,
    )
    return job_execution.run_job(
        store, owner_job_id, engine=ff_job_engines.ConfiguredJobExecutor(config_path),
        diagnostics=JobObservations(store), coordinates=coordinates,
        timeout_seconds=effective_timeout, settings=effective_settings,
    )


def act(
    store: JobStore,
    owner_job_id: str,
    *,
    action: str,
    idempotency_key: str,
    config_path: Path | None = None,
    timeout_seconds: float | None = None,
    expected_attempt: int | None = None,
    settings: FFSettings | None = None,
) -> tuple[dict, bool]:
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    effective_timeout = (
        effective_settings.job_action_timeout_seconds
        if timeout_seconds is None
        else timeout_seconds
    )
    return job_actions.act(
        store, owner_job_id, action=action, idempotency_key=idempotency_key,
        sources=ff_job_engines.OwnerRecoverySources(config_path, effective_timeout),
        diagnostics=JobObservations(store), expected_attempt=expected_attempt,
        settings=effective_settings,
    )


def reconcile(
    store: JobStore,
    owner_job_id: str,
    *,
    idempotency_key: str,
    config_path: Path | None,
    timeout_seconds: float | None = None,
    expected_attempt: int | None = None,
    settings: FFSettings | None = None,
) -> tuple[dict, bool]:
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    effective_timeout = (
        effective_settings.job_action_timeout_seconds
        if timeout_seconds is None
        else timeout_seconds
    )
    return job_actions.reconcile(
        store, owner_job_id, idempotency_key=idempotency_key,
        sources=ff_job_engines.OwnerRecoverySources(config_path, effective_timeout),
        diagnostics=JobObservations(store), expected_attempt=expected_attempt,
        settings=effective_settings,
    )


__all__ = ["act", "reconcile", "run_job"]
