"""A query result is bounded while it is read, not after: rows past the limit,
or past the byte budget, never leave the driver."""
from __future__ import annotations

import asyncio
import os
import tracemalloc

import aiomysql
import pytest

from sandbox.connectors.denodo import DenodoConnector
from sandbox.connectors.limits import ResultLimit
from sandbox.connectors.mysql import MySQLConnector
from sandbox.core.config import DatabaseType, get_config
from sandbox.core.exceptions import SandboxError
from sandbox.execution.base import ExecutionContext
from sandbox.execution.sql_executor import SQLExecutor

SYNC = [DatabaseType.SAPHANA, DatabaseType.ORACLE, DatabaseType.MSSQL]


async def run(connection_id, query="SELECT v FROM t", **context):
    executor = SQLExecutor()
    try:
        return await executor.execute(
            ExecutionContext(connection_id=connection_id, **context), query=query
        )
    finally:
        await executor.close()


@pytest.mark.parametrize("db_type", SYNC)
async def test_reading_stops_at_the_row_limit(source, fake_drivers, db_type):
    result = await run(source(db_type), max_rows=10)
    assert fake_drivers.fetched < 2000
    assert (result.row_count, result.total_rows_available) == (10, 11)


@pytest.mark.parametrize("db_type", SYNC)
async def test_reading_stops_at_the_byte_budget(source, fake_drivers, db_type, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_MAX_RESULT_MB", "1")
    fake_drivers.width = 10_000
    result = await run(source(db_type), max_rows=50_000)
    assert 0 < result.row_count < 200
    assert result.total_rows_available == result.row_count + 1
    assert fake_drivers.fetched < 2000


async def test_a_result_within_the_limits_is_whole(source, fake_drivers):
    fake_drivers.rows = 1234
    result = await run(source(DatabaseType.ORACLE), max_rows=5000)
    assert (result.row_count, result.total_rows_available) == (1234, None)


async def test_results_being_built_share_one_budget(source, fake_drivers, monkeypatch):
    monkeypatch.setenv("SANDBOX_SQL_MAX_INFLIGHT_MB", "1")
    fake_drivers.width = 10_000
    with pytest.raises(SandboxError) as refused:
        await run(source(DatabaseType.ORACLE), max_rows=50_000)
    assert refused.value.error_code == "SandboxBusy"
    # What the refused query held is given back.
    fake_drivers.width = 10
    fake_drivers.rows = 10
    assert (await run(source(DatabaseType.ORACLE))).row_count == 10


# ------------------------------------------------------------- real Postgres

pg = pytest.mark.skipif(not os.environ.get("SBX_TEST_PG"), reason="needs a throwaway Postgres")


def pg_source(source, monkeypatch):
    # The throwaway Postgres is on a private address.
    monkeypatch.setattr(get_config().security, "allow_local_destinations", True)
    return source(DatabaseType.POSTGRESQL, host=os.environ["SBX_TEST_PG"], port=5432,
                  database="postgres", username="postgres", password="pw")


@pg
async def test_postgres_does_not_load_the_whole_table(source, monkeypatch):
    connection_id = pg_source(source, monkeypatch)
    executor = SQLExecutor()
    context = ExecutionContext(connection_id=connection_id, max_rows=10)
    query = "SELECT g, repeat('x', 1000) AS pad FROM generate_series(1, 200000) AS g"
    tracemalloc.start()
    try:
        result = await executor.execute(context, query=query)
        peak = tracemalloc.get_traced_memory()[1]
        assert (result.row_count, result.total_rows_available) == (10, 11)
        assert peak < 20 * 1024 * 1024
        # The connection is left usable.
        again = await executor.execute(context, query="SELECT 1 AS one")
        assert again.rows == [{"one": 1}]
    finally:
        tracemalloc.stop()
        await executor.close()


@pg
async def test_postgres_still_runs_the_callers_query_read_only(source, monkeypatch):
    executor = SQLExecutor()
    context = ExecutionContext(connection_id=pg_source(source, monkeypatch))
    try:
        with pytest.raises(SandboxError, match="read-only"):
            await executor.execute(context, query="SELECT lo_create(0)")
        rows = await executor.execute(context, query="SELECT :n + 1 AS n", parameters={"n": 1})
        assert rows.rows == [{"n": 2}]
    finally:
        await executor.close()


@pg
async def test_a_query_past_its_deadline_is_stopped_in_postgres(source, monkeypatch):
    executor = SQLExecutor()
    connection_id = pg_source(source, monkeypatch)
    try:
        with pytest.raises(SandboxError, match="timed out"):
            await executor.execute(
                ExecutionContext(connection_id=connection_id, timeout_seconds=1),
                query="SELECT pg_sleep(30) AS zz_marker",
            )
        await asyncio.sleep(1)
        running = await executor.execute(
            ExecutionContext(connection_id=connection_id),
            query="SELECT count(*) AS n FROM pg_stat_activity WHERE state = 'active' "
                  "AND query LIKE '%zz_marker%' AND pid <> pg_backend_pid()",
        )
        assert running.rows == [{"n": 0}]
    finally:
        await executor.close()


# Redshift and Denodo speak the PostgreSQL protocol through psycopg2.
@pg
async def test_the_libpq_connectors_read_through_a_server_side_cursor(source, monkeypatch):
    connector = DenodoConnector(get_config().get_connection(pg_source(source, monkeypatch)))
    connection = await connector.connect()
    try:
        limit = ResultLimit(max_rows=10)
        # A client cursor would hold all of this in the driver.
        result = await connector.execute(
            connection, "SELECT g FROM generate_series(1, 100000000) AS g", limit=limit
        )
        assert (len(result.rows), result.truncated) == (11, True)
    finally:
        await connector.close_connection(connection)
    connection = await connector.connect()
    try:
        whole = await connector.execute(connection, "SELECT g FROM generate_series(1, 3) AS g")
        again = await connector.execute(connection, "SELECT 1 AS one")
        assert (whole.rows, whole.columns, again.rows) == ([(1,), (2,), (3,)], ["g"], [(1,)])
    finally:
        await connector.close_connection(connection)


# ------------------------------------------- MySQL (no server image: a fake)


class MySQLCursor:
    def __init__(self, conn, kind):
        self.conn, self.kind = conn, kind
        self.description = None
        self.rowcount = -1
        self.left = 0

    async def execute(self, sql, args=None):
        if sql.startswith("SELECT"):
            self.description = [("v", 253)]
            self.left = 100_000

    async def fetchmany(self, size):
        assert self.kind is aiomysql.SSCursor, "a buffered cursor receives every row"
        size = min(size, self.left)
        self.left -= size
        self.conn.fetched += size
        return [("x",)] * size

    async def close(self):
        assert not self.left, "closing an unbuffered cursor would receive what is left"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()


class MySQLConn:
    closed = False
    fetched = 0

    def cursor(self, kind=None):
        cursor = MySQLCursor(self, kind)

        class Both:
            def __await__(self):
                yield from asyncio.sleep(0).__await__()
                return cursor

            async def __aenter__(self):
                return cursor

            async def __aexit__(self, *exc):
                await cursor.close()

        return Both()

    def close(self):
        self.closed = True


async def test_mysql_stops_reading_and_drops_the_connection(source):
    connector = MySQLConnector(get_config().get_connection(source(DatabaseType.MYSQL)))
    conn = MySQLConn()
    result = await connector.execute_read_only(conn, "SELECT v FROM t", limit=ResultLimit(max_rows=10))
    assert (len(result.rows), result.truncated, conn.closed) == (11, True, True)
    assert conn.fetched == 11
