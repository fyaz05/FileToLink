"""Wall-clock budgets shared by bounded operations.

Every awaited PyMongo operation runs under a client-side operations timeout
(CSOT) below the outer ``asyncio.wait_for`` that guards it, so the driver
raises its classified error instead of being cancelled mid-flight. The client
carries ``DB_OPERATION_TIMEOUT_SECONDS`` as a safety net for every call site;
per-call contexts only differ for unusually slow or unusually strict work.
"""

from contextlib import AbstractContextManager
from typing import Any

from pymongo import timeout

DB_OPERATION_TIMEOUT_SECONDS = 8.0
# Preflight's sample lookup has its own ~2 s wait_for; the driver must lose first.
DB_SAMPLE_TIMEOUT_SECONDS = 1.0
DB_SAMPLE_MAX_TIME_MS = 1000
DB_SAMPLE_WAIT_SECONDS = 2.0
# Whole-result listings (to_list) are one CSOT operation, not one per batch.
DB_BULK_TIMEOUT_SECONDS = 30.0
# Index builds on a large collection legitimately outlast a normal operation.
# One absolute budget for the whole build; a slow build degrades readiness but
# never blocks serving.
DB_INDEX_TIMEOUT_SECONDS = 300.0


def db_timeout(seconds: float = DB_OPERATION_TIMEOUT_SECONDS) -> AbstractContextManager[Any]:
    """Bound one awaited database operation: selection, checkout, I/O and execution."""
    return timeout(seconds)
