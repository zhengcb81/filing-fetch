"""The single clock seam of the package.

Every monotonic read and retry sleep goes through ``clock.time`` so tests
pin the whole filing timeline (deadlines, orchestration remaining-time
checks, retry backoff) at one patch point, exactly as the pre-layering
monolith did with its module-level ``time`` binding.
"""

import time

__all__ = ["time"]
