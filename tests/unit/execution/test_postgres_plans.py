"""Bounding a result must not cost a query its parallel plan, or change what it
returns."""
from __future__ import annotations

import asyncio
import gc
import os
import time

import pytest

from sandbox.connectors.limits import ResultLimit
from sandbox.connectors.postgresql import PostgreSQLConnector
from sandbox.core.config import DatabaseType, get_config
from sandbox.core.exceptions import SandboxError

pytestmark = pytest.mark.skipif(not os.environ.get("SBX_TEST_PG"), reason="needs a throwaway Postgres")

# The number of processes that produced rows: a worker answers with its own pid.
PROCESSES = "SELECT sbx_pid() AS pid, count(*) AS n, sum(length(pad)) AS s FROM sbx_big GROUP BY 1"


@pytest.fixture
async def pg(source, monkeypatch):
    monkeypatch.setattr(get_config().security, "allow_local_destinations", True)
    source(DatabaseType.POSTGRESQL, host=os.environ["SBX_TEST_PG"], port=5432,
           database="postgres", username="postgres", password="pw")
    connector = PostgreSQLConnector(get_config().get_connection("src-postgresql"))
    conn = await connector.connect()
    if not await conn.fetchval("SELECT to_regclass('sbx_big')"):
        await conn.execute(
            "CREATE TABLE sbx_big AS SELECT g, repeat('x', 100) AS pad FROM generate_series(1, 2000000) g;"
            "CREATE FUNCTION sbx_pid() RETURNS int LANGUAGE plpgsql PARALLEL SAFE "
            "AS 'begin return pg_backend_pid(); end';"
        )
        await conn.execute("VACUUM ANALYZE sbx_big")
    await conn.execute("SET parallel_setup_cost = 0; SET parallel_tuple_cost = 0;"
                       "SET min_parallel_table_scan_size = 0")
    yield connector, conn
    await connector.close_connection(conn)


async def test_a_large_aggregate_keeps_its_parallel_plan(pg):
    connector, conn = pg
    result = await connector.execute_read_only(conn, PROCESSES)
    assert len(result.rows) > 1, "no parallel worker ran"
    assert sum(row[1] for row in result.rows) == 2_000_000
    assert result.columns == ["pid", "n", "s"] and not result.truncated


async def test_how_each_way_of_reading_runs(pg):
    """A measurement, printed: processes used and time taken."""
    connector, conn = pg
    query = PROCESSES

    async def whole():
        return await (await conn.prepare(query)).fetch()

    async def portal():
        async with conn.transaction():
            cursor = await (await conn.prepare(query)).cursor()
            return await cursor.fetch(1000)

    async def declared():
        async with conn.transaction():
            await conn.execute(f"DECLARE c NO SCROLL CURSOR FOR {query}")
            return await conn.fetch("FETCH FORWARD 1000 FROM c")

    async def connector_execute():
        return (await connector.execute_read_only(conn, query)).rows

    async def timed(read):
        started = time.perf_counter()
        rows = await read()
        return len(rows), round(time.perf_counter() - started, 2)

    for read in (portal, declared):
        print(f"MEASURE {read.__name__}: (processes, seconds) {await timed(read)}")
    # Turn about, so a change in the host's load falls on both.
    for turn in range(5):
        print(f"MEASURE turn {turn}: whole {await timed(whole)} connector {await timed(connector_execute)}")

    # The statement the connector sends, as it builds it.
    bounded = connector._bounded_sql(query, 100_000, 16 * 1024 * 1024, 3)
    for name, sql in (("whole", query), ("connector", bounded)):
        for line in await conn.fetch(f"EXPLAIN (ANALYZE, VERBOSE) {sql}"):
            print(f"MEASURE explain {name}| {line[0]}")


@pytest.mark.parametrize("query,parameters,columns,rows", [
    ("SELECT g FROM generate_series(1, 5) g ORDER BY g DESC", None, ["g"], [(5,), (4,), (3,), (2,), (1,)]),
    ("SELECT 1 AS a, 2 AS a", None, ["a", "a"], [(1, 2)]),
    ("WITH t AS (SELECT 2 AS v) SELECT v FROM t;", None, ["v"], [(2,)]),
    ("SELECT :n + 1 AS n -- the next one", {"n": 1}, ["n"], [(2,)]),
    ("SELECT 1 AS none WHERE false", None, ["none"], []),
    ("SELECT pg_sleep(0) AS nothing, NULL AS n, 'a' AS s", None, ["nothing", "n", "s"], None),
    ("SHOW server_encoding", None, ["server_encoding"], [("UTF8",)]),
])
async def test_a_query_returns_what_it_returned_before(pg, query, parameters, columns, rows):
    connector, conn = pg
    result = await connector.execute_read_only(conn, query, parameters)
    assert result.columns == columns and not result.truncated
    if rows is not None:
        assert result.rows == rows
    assert len(result.column_types) == len(columns)


async def test_a_wrong_query_still_says_what_is_wrong(pg):
    connector, conn = pg
    with pytest.raises(SandboxError, match="Column not found"):
        await connector.execute_read_only(conn, "SELECT nope FROM sbx_big")
    with pytest.raises(SandboxError, match="division by zero"):
        await connector.execute_read_only(conn, "SELECT 1 / (g - g) FROM sbx_big LIMIT 1")
    assert (await connector.execute_read_only(conn, "SELECT 1 AS one")).rows == [(1,)]


async def test_a_result_larger_than_the_first_read_comes_whole(pg):
    connector, conn = pg
    limit = ResultLimit(max_rows=3000, max_bytes=256 * 1024 * 1024)
    result = await connector.execute_read_only(
        conn, "SELECT g, repeat('x', 40000) AS pad FROM generate_series(1, 2500) g ORDER BY g", limit=limit
    )
    assert [row[0] for row in result.rows] == list(range(1, 2501)) and not result.truncated
    assert result.columns == ["g", "pad"] and len(result.rows[0]) == 2


@pytest.mark.parametrize("how", ["execute", "execute_read_only"])
async def test_a_query_that_fails_on_a_row_runs_once(pg, how):
    connector, conn = pg
    await conn.execute(
        "CREATE OR REPLACE FUNCTION sbx_note(i int) RETURNS int LANGUAGE plpgsql "
        "AS $$ begin raise notice 'ran'; return i; end $$"
    )
    notices = []
    conn.add_log_listener(lambda connection, message: notices.append(message.message))
    with pytest.raises(SandboxError, match="Query execution failed: division by zero"):
        await getattr(connector, how)(conn, "SELECT 1 / (sbx_note(g) - 2) FROM generate_series(1, 3) g")
    await asyncio.sleep(0.1)
    assert notices == ["ran", "ran"]  # rows 1 and 2, one time each
    assert (await connector.execute_read_only(conn, "SELECT 1 AS one")).rows == [(1,)]


async def test_one_uninterrupted_read_stays_small_however_large_the_budget(pg, monkeypatch):
    connector, conn = pg
    read_whole, outcomes = PostgreSQLConnector._read_whole, []

    async def spy(self, *args):
        outcomes.append(await read_whole(self, *args))
        return outcomes[-1]

    monkeypatch.setattr(PostgreSQLConnector, "_read_whole", spy)
    limit = ResultLimit(max_rows=10_000, max_bytes=256 * 1024 * 1024)
    result = await connector.execute_read_only(
        conn, "SELECT repeat('x', 10000) AS pad FROM generate_series(1, 3000)", limit=limit
    )  # 30 MB
    assert outcomes == [False] and len(result.rows) == 3000 and not result.truncated


async def test_the_most_one_uninterrupted_read_holds(pg):
    """A measurement, printed: small integers are what PostgreSQL counts as
    least and Python holds as most."""
    connector, conn = pg
    columns = ", ".join(f"g * 1000 + {i} AS c{i}" for i in range(60))
    for rows in (2_000, 4_000, 20_000, 50_000):
        query = f"SELECT {columns} FROM generate_series(1, {rows}) g"
        stmt = await conn.prepare(query)
        limit = ResultLimit(max_rows=100_000, max_bytes=256 * 1024 * 1024)
        gc.collect()
        with open("/proc/self/clear_refs", "w") as peak:
            peak.write("5")
        before = status_kb("VmRSS")
        async with conn.transaction():
            whole = await connector._read_whole(conn, query, [], len(stmt.get_attributes()), limit)
        print(f"MEASURE ints rows={rows} one_go={whole} peak={(status_kb('VmHWM') - before) >> 10}MB "
              f"counted={limit.bytes >> 20}MB")


def status_kb(name):
    with open("/proc/self/status") as status:
        return next(int(line.split()[1]) for line in status if line.startswith(name))
