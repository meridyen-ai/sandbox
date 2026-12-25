"""The byte budgets follow the container: an ordinary large result passes, and
SQL and Python work together stay inside the memory limit."""
from __future__ import annotations

import gc
import importlib.util
import os

import pytest
from fastapi.responses import JSONResponse

from sandbox.core.config import DatabaseType, get_config
from sandbox.execution.base import ExecutionContext
from sandbox.execution.sql_executor import SQLExecutor

GB = 1024 ** 3


@pytest.fixture
def container(tmp_path, monkeypatch):
    """An 8 GB container, as production's."""
    limit = tmp_path / "memory.max"
    limit.write_text(str(8 * GB))
    if importlib.util.find_spec("sandbox.core.memory"):
        monkeypatch.setattr("sandbox.core.memory._CGROUP_MEMORY_FILES", (str(limit),))
        monkeypatch.setattr("sandbox.core.memory._physical_bytes", lambda: 64 * GB)


def status_kb(name):
    with open("/proc/self/status") as status:
        return next(int(line.split()[1]) for line in status if line.startswith(name))


@pytest.mark.skipif(not os.environ.get("SBX_TEST_PG"), reason="needs a throwaway Postgres")
async def test_fifty_thousand_rows_of_sixty_columns_pass(source, monkeypatch, container):
    monkeypatch.setattr(get_config().security, "allow_local_destinations", True)
    connection_id = source(DatabaseType.POSTGRESQL, host=os.environ["SBX_TEST_PG"], port=5432,
                           database="postgres", username="postgres", password="pw")
    kinds = ["g + {i}", "'customer name ' || (g + {i})", "(g * 1.25 + {i})::numeric(14,2)",
             "now() - g * interval '1 minute'", "(g % 2 = 0)", "'TR-' || lpad((g + {i})::text, 12, '0')"]
    columns = ", ".join(f"{kinds[i % len(kinds)].format(i=i)} AS c{i}" for i in range(60))
    query = f"SELECT {columns} FROM generate_series(1, 50000) g"
    from sandbox.services.rest_api import _make_json_safe

    executor = SQLExecutor()
    gc.collect()
    with open("/proc/self/clear_refs", "w") as peak:
        peak.write("5")
    before = status_kb("VmRSS")
    try:
        result = await executor.execute(
            ExecutionContext(connection_id=connection_id, max_rows=50_000), query=query
        )
        assert (result.row_count, result.total_rows_available) == (50_000, None)
        response = JSONResponse(content={"rows": [_make_json_safe(row) for row in result.rows]})
        peak_bytes = (status_kb("VmHWM") - before) * 1024

        from sandbox.connectors.limits import in_flight, inflight_capacity
        from sandbox.execution.python_executor import python_slots

        counted = in_flight.used
        factor = peak_bytes / counted
        print(f"MEASURE counted={counted >> 20}MB peak={peak_bytes >> 20}MB factor={factor:.2f} "
              f"json={len(response.body) >> 20}MB")
        result.release()
        from sandbox.connectors.postgresql import PostgreSQLConnector

        # 24 queries (eight sources of three) each holding one uninterrupted read.
        one_go = 24 * PostgreSQLConnector._ONE_GO_BYTES * factor
        total = python_slots(512) * 512 * 1024 ** 2 + inflight_capacity() * factor + one_go + 768 * 1024 ** 2
        print(f"MEASURE worst case {total / GB:.2f}GB")
        assert total <= 8 * GB, f"SQL and Python together may use {total / GB:.1f} GB"
    finally:
        await executor.close()


async def test_a_really_huge_result_is_still_cut(source, fake_drivers, container):
    fake_drivers.width = 100_000  # 100 000 rows of 100 KB: 10 GB
    executor = SQLExecutor()
    try:
        result = await executor.execute(
            ExecutionContext(connection_id=source(DatabaseType.ORACLE), max_rows=100_000),
            query="SELECT v FROM t",
        )
        assert result.total_rows_available == result.row_count + 1
        assert result.row_count * 100_000 <= 512 * 1024 ** 2
        result.release()
    finally:
        await executor.close()
