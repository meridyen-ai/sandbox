"""Stop working for a caller that has gone away.

Starlette does not cancel a request's handler when the client disconnects, so
an abandoned query or Python run would go on to the end.
"""

from __future__ import annotations

import asyncio
from typing import Any, Coroutine

_POLL_SECONDS = 0.5


async def while_connected(request: Any, work: Coroutine) -> Any:
    """The result of ``work``; it is cancelled when the client disconnects."""
    task = asyncio.ensure_future(work)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_POLL_SECONDS)
            if done:
                return task.result()
            if await request.is_disconnected():
                raise asyncio.CancelledError("the caller disconnected")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
