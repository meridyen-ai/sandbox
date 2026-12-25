"""A synchronous driver's connection is only ever touched by its own thread:
after a timeout it is dropped, never pinged or closed under the running query."""
from __future__ import annotations

import asyncio
import threading

import pytest

from sandbox.core.config import DatabaseType
from sandbox.core.exceptions import SandboxError
from sandbox.execution.base import ExecutionContext
from sandbox.execution.sql_executor import SQLExecutor


@pytest.mark.parametrize("db_type", [DatabaseType.SAPHANA, DatabaseType.ORACLE, DatabaseType.MSSQL])
async def test_a_timed_out_query_keeps_its_connection_to_itself(source, fake_drivers, db_type, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_POOL_SIZE", "1")
    fake_drivers.rows = 5
    fake_drivers.block = threading.Event()
    connection_id = source(db_type)
    executor = SQLExecutor()

    def context(timeout):
        return ExecutionContext(connection_id=connection_id, timeout_seconds=timeout)

    with pytest.raises(SandboxError):
        await executor.execute(context(1), query="SELECT slow")
    # The thread is still inside the driver; the next query gets another connection.
    result = await executor.execute(context(3), query="SELECT v")
    assert result.row_count == 5
    assert len(fake_drivers.connections) == 2
    assert fake_drivers.connections[0].closed is False

    fake_drivers.block.set()
    for _ in range(100):
        if fake_drivers.connections[0].closed:
            break
        await asyncio.sleep(0.02)
    assert fake_drivers.connections[0].closed is True
    assert fake_drivers.violations == []
    await executor.close()
