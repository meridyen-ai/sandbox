"""
One worker thread per connection, for the synchronous drivers.

A driver's connection must not be used by two threads at once. FreeTDS aborts
the whole process ("tds_free_connection: Assertion `conn->in_net_tds == NULL'
failed") when a connection is freed while another thread is inside a net read
on it: a shared pool produced exactly that when a timeout unwound and closed a
connection whose query was still running on another worker, and it took the
sandbox down for every space. hdbcli, oracledb and the DB-API drivers carry
the same hazard.

So every connection is opened on its own thread and everything done to it runs
there, in order. A call that is cancelled (timeout, caller gone) cannot stop
the thread, so the connection is retired at once: it takes no further calls,
and its close is queued behind the call still running. The driver's own
timeout is what ends that call.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from sandbox.core.exceptions import ConnectionError

# Calls on a connection that was not opened through here.
_fallback = ThreadPoolExecutor(max_workers=4, thread_name_prefix="db-shared")
# id(conn) -> its thread; None once retired (until the id is reused).
_threads: dict[int, ThreadPoolExecutor | None] = {}
_lock = threading.Lock()


def _close_quietly(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001 - already gone
        pass


async def open_connection(open_fn: Callable[[], Any], name: str) -> Any:
    """Open a connection on the thread that will own it for its whole life."""
    thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{name}-conn")
    opening = thread.submit(open_fn)
    try:
        conn = await asyncio.wrap_future(opening)
    except BaseException:
        # Nobody will receive this connection: close it on its own thread
        # once it is there.
        def _discard() -> None:
            if not opening.cancelled() and opening.exception() is None:
                _close_quietly(opening.result())

        thread.submit(_discard)
        thread.shutdown(wait=False)
        raise
    with _lock:
        stale = _threads.get(id(conn))
        _threads[id(conn)] = thread
    if stale is not None:
        stale.shutdown(wait=False)
    return conn


async def run_on(conn: Any, fn: Callable[..., Any], *args: Any) -> Any:
    """``fn(*args)`` on the thread that owns ``conn``."""
    with _lock:
        thread = _threads.get(id(conn), _fallback)
    if thread is None:
        raise ConnectionError("The database connection was closed")
    try:
        return await asyncio.get_running_loop().run_in_executor(thread, fn, *args)
    except asyncio.CancelledError:
        retire(conn)
        raise


def retire(conn: Any) -> None:
    """Take ``conn`` out of use and close it on its own thread.

    Never waits: it must stay safe to call from a coroutine that is already
    being cancelled, where any ``await`` would re-raise before the close was
    queued.
    """
    with _lock:
        if id(conn) in _threads and _threads[id(conn)] is None:
            return
        thread = _threads.get(id(conn))
        if thread is None:
            _fallback.submit(_close_quietly, conn)
            return
        _threads[id(conn)] = None
    thread.submit(_close_quietly, conn)
    thread.shutdown(wait=False)
