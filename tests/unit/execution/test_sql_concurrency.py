"""Queries on one source run side by side up to the pool size, each under one
deadline; a full queue answers "busy" at once."""
from __future__ import annotations

import asyncio
import time

import pytest

from sandbox import connectors
from sandbox.connectors.base import BaseConnector, QueryResult
from sandbox.core.config import DatabaseType, get_config
from sandbox.core.exceptions import ConnectionError, SandboxError
from sandbox.execution.base import ExecutionContext
from sandbox.execution.sql_executor import SQLExecutor


class Database:
    def __init__(self):
        self.allowed = 100
        self.open: list[object] = []
        self.running = 0
        self.peak = 0
        self.closed = 0


class Connector(BaseConnector):
    database: Database

    async def connect(self):
        if len(self.database.open) >= self.database.allowed:
            raise ConnectionError("too many connections")
        conn = object()
        self.database.open.append(conn)
        return conn

    async def close_connection(self, conn):
        self.database.open.remove(conn)
        self.database.closed += 1

    async def execute(self, conn, query, parameters=None, limit=None):
        db = self.database
        db.running += 1
        db.peak = max(db.peak, db.running)
        try:
            await asyncio.sleep(float(query.split()[-1]))
        finally:
            db.running -= 1
        return QueryResult(columns=["v"], column_types=["int"], rows=[(1,)], row_count=1)

    async def execute_streaming(self, *a, **k):
        yield []

    async def get_tables(self, conn, schema=None):
        return []

    async def get_columns(self, conn, table, schema=None):
        return []

    async def test_connection(self, conn):
        return conn in self.database.open


@pytest.fixture
def database(monkeypatch, source):
    db = Database()
    Connector.database = db
    monkeypatch.setattr(connectors, "get_connector", lambda db_type, config: Connector(config))
    db.id = source(DatabaseType.POSTGRESQL)
    return db


def query(executor, database, seconds, timeout=30):
    context = ExecutionContext(connection_id=database.id, timeout_seconds=timeout)
    return executor.execute(context, query=f"SELECT {seconds}")


async def test_queries_on_one_source_run_side_by_side_up_to_three(database):
    executor = SQLExecutor()
    await asyncio.gather(*(query(executor, database, 0.2) for _ in range(7)))
    assert database.peak == 3
    assert len(database.open) <= 3
    await executor.close()
    assert database.open == []


async def test_the_pool_size_is_configurable(database, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_POOL_SIZE", "1")
    executor = SQLExecutor()
    await asyncio.gather(*(query(executor, database, 0.05) for _ in range(3)))
    assert database.peak == 1


async def test_a_database_with_few_connections_makes_queries_wait(database):
    database.allowed = 1
    executor = SQLExecutor()
    results = await asyncio.gather(*(query(executor, database, 0.1) for _ in range(4)))
    assert [r.row_count for r in results] == [1, 1, 1, 1]


async def test_one_deadline_covers_the_wait_in_the_queue(database, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_POOL_SIZE", "1")
    executor = SQLExecutor()
    first = asyncio.create_task(query(executor, database, 3))
    await asyncio.sleep(0.1)
    started = time.monotonic()
    with pytest.raises(SandboxError):
        await query(executor, database, 0.1, timeout=1)
    assert time.monotonic() - started < 2
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


async def test_a_full_queue_answers_busy_at_once(database, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_POOL_SIZE", "1")
    monkeypatch.setenv("SANDBOX_SQL_QUEUE_LIMIT", "1")
    executor = SQLExecutor()
    running = [asyncio.create_task(query(executor, database, 1)) for _ in range(2)]
    await asyncio.sleep(0.1)
    started = time.monotonic()
    with pytest.raises(SandboxError) as refused:
        await query(executor, database, 0.1)
    assert time.monotonic() - started < 0.5
    assert refused.value.error_code == "SandboxBusy"
    await asyncio.gather(*running)


async def test_an_abandoned_query_stops_and_its_connection_is_dropped(database, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_POOL_SIZE", "1")
    executor = SQLExecutor()
    abandoned = asyncio.create_task(query(executor, database, 30))
    await asyncio.sleep(0.1)
    abandoned.cancel()
    await asyncio.gather(abandoned, return_exceptions=True)
    assert database.running == 0
    assert database.closed == 1
    assert (await asyncio.wait_for(query(executor, database, 0.01), 2)).row_count == 1


async def test_a_disconnected_caller_cancels_its_query():
    from sandbox.services.disconnect import while_connected

    class Request:
        async def is_disconnected(self):
            return True

    ran_to_the_end = []

    async def work():
        await asyncio.sleep(30)
        ran_to_the_end.append(True)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(while_connected(Request(), work()), 3)
    assert ran_to_the_end == []


async def test_an_edited_connection_is_used_from_the_next_query(database, monkeypatch):
    executor = SQLExecutor()
    await query(executor, database, 0.01)
    config = get_config()
    edited = config.database_connections[0].model_copy(update={"host": "other.example.com"})
    monkeypatch.setattr(config, "database_connections", [edited])
    await query(executor, database, 0.01)
    assert (database.closed, len(database.open)) == (1, 1)


async def test_waiters_are_served_when_a_new_connection_fails(database, monkeypatch):
    database.allowed = 1
    executor = SQLExecutor()
    results = await asyncio.wait_for(
        asyncio.gather(*(query(executor, database, 0.05) for _ in range(6))), 5
    )
    assert len(results) == 6
