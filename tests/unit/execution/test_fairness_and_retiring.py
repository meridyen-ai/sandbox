"""First come is first served, and no source can hold up the others: not when
closing its connections hangs, and not after it is gone."""
from __future__ import annotations

import asyncio

import aiomysql

from sandbox import connectors
from sandbox.connectors import mysql as mysql_module
from sandbox.connectors.base import BaseConnector, ConnectionPool, QueryResult
from sandbox.connectors.host_policy import VettedHost
from sandbox.connectors.postgresql import PostgreSQLConnector
from sandbox.core.config import DatabaseConnectionConfig, DatabaseType, get_config
from sandbox.execution.base import ExecutionContext
from sandbox.execution.python_executor import _RunSlots
from sandbox.execution.sql_executor import SQLExecutor
from pydantic import SecretStr


class Fake(BaseConnector):
    hang: set = set()
    closed: list = []

    async def connect(self):
        return object()

    async def close_connection(self, conn):
        if self.config.id in self.hang:
            await asyncio.sleep(3600)
        self.closed.append(self.config.id)

    async def execute(self, conn, query, parameters=None, limit=None):
        return QueryResult(columns=["v"], column_types=["int"], rows=[(1,)], row_count=1)

    async def execute_streaming(self, *a, **k):
        yield []

    async def get_tables(self, conn, schema=None):
        return []

    async def get_columns(self, conn, table, schema=None):
        return []

    async def test_connection(self, conn):
        return True


def config(name, **kw):
    return DatabaseConnectionConfig(id=name, name=name, db_type=DatabaseType.POSTGRESQL,
                                    host="db.example.com", port=1, database="d", username="u",
                                    password=SecretStr("p"), **kw)


def sources(monkeypatch, *names):
    Fake.hang, Fake.closed = set(), []
    monkeypatch.setattr(connectors, "get_connector", lambda db_type, config: Fake(config))
    monkeypatch.setattr(get_config(), "database_connections", [config(n) for n in names])


async def ask(executor, name):
    return await executor.execute(ExecutionContext(connection_id=name), query="SELECT 1")


async def test_a_waiting_query_is_served_before_a_newcomer():
    pool = ConnectionPool(connector=Fake(config("a")), min_size=0, max_size=1)
    order = []

    async def use(name):
        async with pool.acquire():
            order.append(name)

    async with pool.acquire():
        waiter = asyncio.create_task(use("waiter"))
        await asyncio.sleep(0.01)
    await use("newcomer")
    await waiter
    assert order == ["waiter", "newcomer"]


async def test_a_large_python_run_is_not_overtaken_by_small_ones():
    slots = _RunSlots(2, 10, 5)
    order = []

    async def use(name, size):
        async with slots.take(size):
            order.append(name)
            await asyncio.sleep(0.01)

    async with slots.take(1):
        large = asyncio.create_task(use("large", 2))
        await asyncio.sleep(0.01)
        small = asyncio.create_task(use("small", 1))
        await asyncio.sleep(0.05)
    await asyncio.gather(large, small)
    assert order == ["large", "small"]


async def test_a_source_whose_close_hangs_does_not_stop_the_others(monkeypatch):
    sources(monkeypatch, "dead", "live")
    executor = SQLExecutor()
    await ask(executor, "dead")
    Fake.hang = {"dead"}
    get_config().database_connections[0] = config("dead", connection_timeout=5)  # edited
    edited = asyncio.create_task(ask(executor, "dead"))
    await asyncio.sleep(0.05)
    assert (await asyncio.wait_for(ask(executor, "live"), 1)).row_count == 1
    assert (await asyncio.wait_for(edited, 1)).row_count == 1


async def test_a_deleted_connection_gives_up_its_pool(monkeypatch):
    sources(monkeypatch, "gone", "live")
    executor = SQLExecutor()
    await ask(executor, "gone")
    del get_config().database_connections[0]
    await ask(executor, "live")
    await asyncio.sleep(0.05)
    assert list(executor._sources) == ["live"] and Fake.closed == ["gone"]
    await executor.close()


async def test_a_source_left_idle_for_long_keeps_no_connection():
    Fake.hang, Fake.closed = set(), []
    pool = ConnectionPool(connector=Fake(config("a")), min_size=0, max_size=3, idle_timeout=0.05)
    async with pool.acquire():
        pass
    await asyncio.sleep(0.6)
    assert pool.size == 0 and Fake.closed == ["a"]


async def test_closing_a_postgres_connection_to_a_dead_host_is_bounded(monkeypatch):
    monkeypatch.setattr(PostgreSQLConnector, "_END_TRANSACTION_TIMEOUT_S", 0.1)

    class Dead:
        terminated = False

        async def close(self, timeout=None):
            await asyncio.sleep(3600 if timeout is None else timeout)
            raise asyncio.TimeoutError

        def terminate(self):
            self.terminated = True

    conn = Dead()
    await asyncio.wait_for(PostgreSQLConnector(config("a")).close_connection(conn), 1)
    assert conn.terminated


async def test_mysql_allows_a_query_as_long_as_the_request_does(source, monkeypatch):
    said = []

    class Cursor:
        description = None
        rowcount = 0

        async def execute(self, sql, args=None):
            said.append((sql, args))
            self.description = [("v", 253)] if sql.startswith("SELECT") else None
            self.rows = [("x",)] if sql.startswith("SELECT") else []

        async def fetchmany(self, size):
            rows, self.rows = self.rows, []
            return rows

        async def close(self):
            pass

    class Conn:
        closed = False

        def cursor(self, kind=None):
            cursor = Cursor()

            class Both:
                def __await__(self):
                    yield from asyncio.sleep(0).__await__()
                    return cursor

                async def __aenter__(self):
                    return cursor

                async def __aexit__(self, *exc):
                    pass

            return Both()

        async def ping(self, reconnect=False):
            pass

        def close(self):
            pass

    async def connect(**kw):
        return Conn()

    async def vet(cfg):
        return VettedHost()

    monkeypatch.setattr(mysql_module, "vet_destination", vet)
    monkeypatch.setattr(mysql_module, "verify_peer", lambda *a: None)
    monkeypatch.setattr(aiomysql, "connect", connect)
    executor = SQLExecutor()
    context = ExecutionContext(connection_id=source(DatabaseType.MYSQL, ssl_mode="disable"),
                               timeout_seconds=900)
    await executor.execute(context, query="SELECT v FROM t")
    await executor.close()
    allowed = [args[0] for sql, args in said if "max_execution_time" in sql]
    assert allowed and allowed[-1] == 900_000
