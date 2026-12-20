"""The durable job facade's own refusal type.

``FFJobError`` is raised from every job-layer projection and validator, so it
lives in its own module: the request vocabulary (``ff_job_contracts``) and the
spend/retry rules (``ff_job_spend_contract``) both need it, and neither may
import the other (the facade's two halves must stay one-way importable).
"""

from __future__ import annotations

from filing_fetch.transport.ff_errors import FilingFetchError


class FFJobError(FilingFetchError):
    """Job-layer refusal. Codes stay inside the existing FF error taxonomy."""
