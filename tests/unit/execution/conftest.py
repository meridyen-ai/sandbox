"""Shared fakes: a source registered in the config, and DB-API drivers that
count what was actually read from them."""
from __future__ import annotations

import sys
import threading
import time
import types

from importlib.machinery import ModuleSpec

import pytest
from pydantic import SecretStr

from sandbox.connectors import mssql as mssql_module
from sandbox.connectors import oracle as oracle_module
from sandbox.connectors import saphana as saphana_module
from sandbox.connectors.host_policy import VettedHost
from sandbox.core.config import DatabaseConnectionConfig, DatabaseType, get_config


@pytest.fixture
def source(monkeypatch):
    """Register a connection for the duration of a test."""
    def add(db_type: DatabaseType, **kw) -> str:
        base = dict(id=f"src-{db_type.value}", name="s", db_type=db_type, host="db.example.com",
                    port=1, database="d", username="u", password=SecretStr("p"))
        base.update(kw)
        cfg = DatabaseConnectionConfig(**base)
        monkeypatch.setattr(get_config(), "database_connections", [cfg])
        return cfg.id
    return add


class Server:
    """What a fake driver serves, and what was done to it."""

    def __init__(self) -> None:
        self.rows = 100_000
        self.width = 10
        self.fetched = 0
        self.connections: list["Conn"] = []
        self.block: threading.Event | None = None  # a query hangs on this
        self.violations: list[str] = []


class Cursor:
    def __init__(self, conn: "Conn") -> None:
        self.conn = conn
        self.server = conn.server
        self.description = None
        self.rowcount = -1
        self.arraysize = 100
        self._left = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, *args, **kwargs):
        with self.conn.use("execute"):
            if "slow" in sql and self.server.block is not None:
                self.server.block.wait(10)
            if sql.lstrip().upper().startswith("SELECT"):
                self.description = [("v", 1)]
                self._left = self.server.rows

    def _take(self, n):
        n = min(n, self._left)
        self._left -= n
        self.server.fetched += n
        return [("x" * self.server.width,) for _ in range(n)]

    def fetchmany(self, size=1):
        with self.conn.use("fetch"):
            return self._take(size)

    def fetchall(self):
        with self.conn.use("fetch"):
            return self._take(self._left)

    def fetchone(self):
        return (1,)

    def nextset(self):
        return False

    def close(self):
        pass


class Conn:
    def __init__(self, server: Server) -> None:
        self.server = server
        self.closed = False
        self.call_timeout = 0
        self._busy: int | None = None
        server.connections.append(self)

    def use(self, what):
        conn = self

        class _Use:
            def __enter__(self):
                me = threading.get_ident()
                if conn.closed:
                    conn.server.violations.append(f"{what} after close")
                if conn._busy not in (None, me):
                    conn.server.violations.append(f"{what} while another thread uses the connection")
                self.previous, conn._busy = conn._busy, me

            def __exit__(self, *exc):
                conn._busy = self.previous

        return _Use()

    def cursor(self, *a, **k):
        return Cursor(self)

    def rollback(self):
        pass

    def ping(self):
        with self.use("ping"):
            pass

    def cancel(self):
        pass

    def close(self):
        with self.use("close"):
            self.closed = True


@pytest.fixture
def fake_drivers(monkeypatch):
    """HANA, Oracle and SQL Server drivers over one Server."""
    server = Server()

    async def vet(cfg):
        return VettedHost()

    for module in (mssql_module, oracle_module, saphana_module):
        monkeypatch.setattr(module, "vet_destination", vet)

    hdb = types.ModuleType("hdbcli")
    hdb.dbapi = types.SimpleNamespace(connect=lambda **kw: Conn(server))
    ora = types.ModuleType("oracledb")
    ora.connect = lambda **kw: Conn(server)
    ora.Error = RuntimeError
    ora.__spec__ = ModuleSpec("oracledb", None)
    ms = types.ModuleType("pymssql")
    ms.OperationalError = RuntimeError
    for name, module in (("hdbcli", hdb), ("oracledb", ora), ("pymssql", ms)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(mssql_module, "connect_mssql", lambda **kw: (Conn(server), "7.4"))
    monkeypatch.setattr(mssql_module, "detect_codepage", lambda conn: 1252)
    yield server
    if server.block is not None:
        server.block.set()
    time.sleep(0.05)
