"""Over real HTTP: a busy sandbox says 503 with Retry-After, and a query whose
caller hung up is cancelled."""
from __future__ import annotations

import asyncio
import socket

import httpx
import uvicorn

from sandbox.core.exceptions import BusyError
from sandbox.execution.base import ExecutionContext
from sandbox.services import rest_api


class Executor:
    def __init__(self):
        self.cancelled = asyncio.Event()

    async def validate(self, context: ExecutionContext, **kwargs):
        return []

    async def execute(self, context, *, query, parameters=None):
        if query == "busy":
            raise BusyError("full", retry_after=7)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


async def test_busy_and_hung_up_callers():
    app = rest_api.create_rest_app()
    app.dependency_overrides[rest_api.verify_sandbox_token] = lambda: {"sub": "t"}
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="error")
    )
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.05)
        app.state.sql_executor = executor = Executor()
        url = f"http://127.0.0.1:{port}/api/v1/execute/sql"
        async with httpx.AsyncClient() as client:
            busy = await client.post(url, json={"query": "busy"})
            assert (busy.status_code, busy.headers["Retry-After"]) == (503, "7")
            try:
                await client.post(url, json={"query": "slow"}, timeout=1)
            except httpx.ReadTimeout:
                pass
        await asyncio.wait_for(executor.cancelled.wait(), 5)
    finally:
        server.should_exit = True
        await serving
