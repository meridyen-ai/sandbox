"""The service starts before its postgres does, as after a server restart.

No network and no postgres: the connection store is a stand-in that refuses the
first calls. Pins: the start does not fail, the saved connections arrive once
postgres answers, and nothing already in the configuration is lost or doubled.
"""
from __future__ import annotations

import asyncio

import pytest

from sandbox.core import config as config_module
from sandbox.core import connection_store


def _row(conn_id: str) -> dict:
    return {
        "id": conn_id, "name": conn_id, "db_type": "postgresql", "host": "db",
        "port": 5432, "database": "d", "username": "u", "password": "p",
    }


@pytest.fixture
def store(monkeypatch, tmp_path):
    state = {"refusals": 0, "calls": 0, "rows": [_row("a"), _row("b")]}

    def init() -> None:
        state["calls"] += 1
        if state["calls"] <= state["refusals"]:
            raise ConnectionError("the database system is starting up")

    monkeypatch.setattr(connection_store, "init_connection_store", init)
    monkeypatch.setattr(connection_store, "list_connections", lambda: list(state["rows"]))
    monkeypatch.setattr(config_module, "CONNECTIONS_FILE_PATH", tmp_path / "none.json")
    config_module.reset_config()
    yield state
    config_module.reset_config()


def _ids() -> list[str]:
    return [c.id for c in config_module.get_config().database_connections]


def test_postgres_ready_at_start(store):
    assert _ids() == ["a", "b"]
    assert config_module.stored_connections_loaded()


def test_connections_arrive_when_postgres_answers_later(store):
    store["refusals"] = 3
    assert _ids() == []
    assert not config_module.stored_connections_loaded()

    asyncio.run(config_module.load_stored_connections_when_ready(first_wait=0.01, longest_wait=0.02))

    assert store["calls"] == 4
    assert _ids() == ["a", "b"]
    assert config_module.stored_connections_loaded()


def test_a_connection_made_meanwhile_is_not_doubled(store):
    store["refusals"] = 1
    config = config_module.get_config()
    config.database_connections.append(config_module.DatabaseConnectionConfig(**_row("b")))

    asyncio.run(config_module.load_stored_connections_when_ready(first_wait=0.01))

    assert sorted(_ids()) == ["a", "b"]


def test_one_unreadable_row_does_not_cost_the_others(store):
    store["rows"].insert(0, {**_row("odd"), "db_type": "no-such-database"})
    assert _ids() == ["a", "b"]


def test_the_real_service_starts_and_gets_its_connections_later(store):
    """The whole application, through its own start and stop."""
    from sandbox.services import rest_api

    store["refusals"] = 1
    app = rest_api.create_rest_app()
    assert _ids() == []

    async def run() -> list[str]:
        async with app.router.lifespan_context(app):
            for _ in range(100):
                if config_module.stored_connections_loaded():
                    break
                await asyncio.sleep(0.05)
            return _ids()

    assert asyncio.run(run()) == ["a", "b"]
