"""Cancel and join background tasks without leaking exceptions."""

import asyncio
from collections.abc import Iterable


async def cancel_and_join(
    tasks: Iterable[asyncio.Task],
    *,
    reraise_cancel: bool = False,
) -> None:
    """Cancel pending tasks, wait for them, consume outcomes, optionally re-raise cancellation."""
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
    for task in probes:
        if not task.cancelled():
            task.exception()
    if cancelled is not None:
        raise cancelled
