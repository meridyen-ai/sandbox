"""A result is complete, or it says it was cut: at every read boundary, on both
ways of reading PostgreSQL, inside a transaction and outside one."""
from __future__ import annotations

import os

import pytest

from sandbox.connectors.limits import ResultLimit
from sandbox.connectors.postgresql import PostgreSQLConnector
from sandbox.core.config import DatabaseType, get_config


def read_all(limit, rows):
    source = iter(rows)
    limit.read(lambda size: [row for _, row in zip(range(size), source)])


# 50 is the first batch of a fetchmany, 1000 the largest one.
@pytest.mark.parametrize("edge", [1, 50, 1050])
@pytest.mark.parametrize("off", [-1, 0, 1])
@pytest.mark.parametrize("bound", [-1, 0, 1])
def test_batched_reading_at_the_row_limit(edge, off, bound):
    count, max_rows = edge + off, edge + bound
    limit = ResultLimit(max_rows=max_rows, max_bytes=1 << 30)
    read_all(limit, [(i,) for i in range(count)])
    assert [r[0] for r in limit.rows] == list(range(min(count, max_rows + 1)))
    assert limit.truncated == (count > max_rows)


pg = pytest.mark.skipif(not os.environ.get("SBX_TEST_PG"), reason="needs a throwaway Postgres")


@pytest.fixture
async def connector(source, monkeypatch):
    monkeypatch.setattr(get_config().security, "allow_local_destinations", True)
    source(DatabaseType.POSTGRESQL, host=os.environ["SBX_TEST_PG"], port=5432,
           database="postgres", username="postgres", password="pw")
    return PostgreSQLConnector(get_config().get_connection("src-postgresql"))


# execute_read_only runs inside a transaction, execute opens its own.
HOWS = ["execute", "execute_read_only"]


async def read(connector, conn, how, query, max_rows=100_000, max_bytes=1 << 30):
    limit = ResultLimit(max_rows=max_rows, max_bytes=max_bytes)
    result = await getattr(connector, how)(conn, query, limit=limit)
    assert result.truncated == limit.truncated
    return result, limit


@pg
@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("way", ["whole", "portal"])
@pytest.mark.parametrize("order", ["", " ORDER BY g"])
async def test_postgres_at_the_row_limit(connector, monkeypatch, how, way, order):
    if way == "portal":
        async def refuse(*args):
            return False

        monkeypatch.setattr(PostgreSQLConnector, "_read_whole", refuse)
    conn = await connector.connect()
    try:
        for edge in (1, 50, 1050):
            for count in (edge - 1, edge, edge + 1):
                query = f"SELECT g FROM generate_series(1, {count}) g{order}"
                for max_rows in (edge - 1, edge, edge + 1):
                    result, _ = await read(connector, conn, how, query, max_rows=max_rows)
                    got = [r[0] for r in result.rows]
                    assert got == list(range(1, min(count, max_rows + 1) + 1)), (count, max_rows)
                    assert result.truncated == (count > max_rows), (count, max_rows)
    finally:
        await connector.close_connection(conn)


@pg
@pytest.mark.parametrize("how", HOWS)
async def test_postgres_at_the_byte_budget_and_the_first_read(connector, monkeypatch, how):
    query = "SELECT g, repeat('x', 1000) AS pad FROM generate_series(1, 300) g ORDER BY g"
    conn = await connector.connect()
    try:
        _, unbounded = await read(connector, conn, how, query)
        size = unbounded.bytes
        counted = await conn.fetchval(f"SELECT sum(pg_column_size(t.*)) FROM ({query}) t")
        # Where one uninterrupted read stops and reading in pieces takes over.
        for one_go in (1, counted - 1001, counted - 1, counted, counted + 1):
            monkeypatch.setattr(PostgreSQLConnector, "_ONE_GO_BYTES", one_go)
            for max_bytes, rows in ((size - 1, 299), (size, 300), (size + 1, 300)):
                result, _ = await read(connector, conn, how, query, max_bytes=max_bytes)
                assert [r[0] for r in result.rows] == list(range(1, rows + 1)), (one_go, max_bytes)
                assert result.truncated == (rows < 300), (one_go, max_bytes)
    finally:
        await connector.close_connection(conn)


@pg
@pytest.mark.parametrize("how", HOWS)
async def test_one_row_larger_than_the_budget_is_complete(connector, how):
    conn = await connector.connect()
    try:
        result, _ = await read(connector, conn, how, "SELECT repeat('x', 100000) AS pad", max_bytes=1000)
        assert len(result.rows) == 1 and not result.truncated
    finally:
        await connector.close_connection(conn)


@pg
@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("query", [
    "SELECT NULL::int AS a FROM generate_series(1, 3)",
    "SELECT NULL::int AS a, NULL::text AS b FROM generate_series(1, 3)",
    "SELECT b.x FROM generate_series(1, 3) a LEFT JOIN (SELECT 1 AS x) b ON false",
    "SELECT t FROM (VALUES (NULL::int)) t(v), generate_series(1, 3)",
])
async def test_rows_of_nulls_are_not_lost(connector, how, query):
    conn = await connector.connect()
    try:
        result, _ = await read(connector, conn, how, query)
        assert len(result.rows) == 3 and not result.truncated
    finally:
        await connector.close_connection(conn)
