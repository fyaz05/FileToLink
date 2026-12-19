"""Cancel and join background tasks."""

import asyncio
from collections.abc import Iterable


async def cancel_and_join(
    tasks: Iterable[asyncio.Task],
    *,
    reraise_cancel: bool = False,
) -> None:
    """Cancel tasks, consume outcomes, and optionally re-raise cancellation."""
    probes = list(tasks)
    cancelled: asyncio.CancelledError | None = None
    for task in probes:
        if not task.done():
            task.cancel()
    while True:
        pending = {task for task in probes if not task.done()}
        if not pending:
            break
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError as exc:
            if reraise_cancel and cancelled is None:
                cancelled = exc
            for task in pending:
                task.cancel()
    fatal: BaseException | None = None
    for task in probes:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None and not isinstance(exc, Exception) and fatal is None:
                fatal = exc
    if cancelled is not None:
        raise cancelled
    if fatal is not None:
        raise fatal
