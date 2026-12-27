"""A table sample and a virtual-object preview say when their rows were cut."""
from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest
from pydantic import SecretStr

from sandbox.connectors import factory
from sandbox.connectors.base import QueryResult
from sandbox.core.config import DatabaseConnectionConfig, DatabaseType, get_config
from sandbox.services import rest_api, virtual_objects_api


class Connector:
    @asynccontextmanager
    async def get_connection(self):
        yield object()


@pytest.fixture(params=[True, False], ids=["cut", "whole"])
def cut(request, monkeypatch):
    config = DatabaseConnectionConfig(id="c1", name="c", db_type=DatabaseType.POSTGRESQL, host="db.example.com",
                                      port=1, database="d", username="u", password=SecretStr("p"))
    monkeypatch.setattr(get_config(), "database_connections", [config])

    async def read(*args, **kwargs):
        return QueryResult(columns=["v"], column_types=["int"], rows=[(1,)], row_count=1,
                           truncated=request.param)

    async def described(*args, **kwargs):
        class Objects:
            def with_object(self, obj):
                return self

        return [], Objects()

    monkeypatch.setattr(factory, "get_connector", lambda *args: Connector())
    monkeypatch.setattr(rest_api, "vo_run", read)
    monkeypatch.setattr(virtual_objects_api, "_validate_and_describe", described)
    monkeypatch.setattr(virtual_objects_api, "expand", lambda *args, **kwargs: None)
    monkeypatch.setattr(virtual_objects_api, "execute_plan", read)
    return request.param


def client():
    app = rest_api.create_rest_app()
    for verify in (rest_api.verify_sandbox_token,):
        app.dependency_overrides[verify] = lambda: {"sub": "t"}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_table_sample(cut):
    async with client() as c:
        answer = await c.get("/api/v1/schema/table/t/samples", params={"connection_id": "c1"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["truncated"] is cut


async def test_virtual_object_preview(cut):
    body = {"kind": "QUERY", "name": "v", "sql_text": "SELECT 1"}
    async with client() as c:
        answer = await c.post("/api/v1/connections/c1/virtual-objects/preview", json=body)
    assert answer.status_code == 200, answer.text
    assert answer.json()["truncated"] is cut
