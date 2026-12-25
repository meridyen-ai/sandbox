"""
Base Database Connector

Abstract base class for all database connectors with connection pooling.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncGenerator, AsyncIterator, Generic, TypeVar

from sandbox.connectors.limits import ResultLimit
from sandbox.core.config import DatabaseConnectionConfig
from sandbox.core.exceptions import BusyError, ConnectionError, SQLExecutionError
from sandbox.core.line import Line, LineFull
from sandbox.core.logging import get_logger

if TYPE_CHECKING:
    from sandbox.execution.virtual_objects.models import ExpansionPlan

logger = get_logger(__name__)

T = TypeVar("T")  # Connection type

# How many idle timeouts pass before a source's last connection is closed too.
_LONG_IDLE = 6


@dataclass
class QueryResult:
    """Result of a database query."""
    columns: list[str]
    column_types: list[str]
    rows: list[tuple[Any, ...]]
    row_count: int
    affected_rows: int = 0
    # Stored procedures only: how many result sets the call produced in total.
    result_set_count: int = 1
    # Reading stopped at a row or byte bound; there was more.
    truncated: bool = False


class BaseConnector(ABC, Generic[T]):
    """
    Abstract base class for database connectors.

    Provides a unified interface for:
    - Connection management
    - Query execution
    - Schema introspection
    """

    def __init__(self, config: DatabaseConnectionConfig) -> None:
        self.config = config
        self._pool: ConnectionPool[T] | None = None
        self._logger = get_logger(f"connector.{config.db_type.value}")

    @property
    def connection_id(self) -> str:
        return self.config.id

    @property
    def db_type(self) -> str:
        return self.config.db_type.value

    @abstractmethod
    async def connect(self) -> T:
        """Create a new connection."""
        pass

    @abstractmethod
    async def close_connection(self, conn: T) -> None:
        """Close a connection."""
        pass

    @abstractmethod
    async def execute(
        self,
        conn: T,
        query: str,
        parameters: dict[str, Any] | None = None,
        limit: ResultLimit | None = None,
    ) -> QueryResult:
        """Execute a query and return results, read no further than ``limit``
        (the configured row limit and byte budget when none is given)."""
        pass

    async def execute_read_only(
        self,
        conn: T,
        query: str,
        parameters: dict[str, Any] | None = None,
        limit: ResultLimit | None = None,
    ) -> QueryResult:
        """Execute a caller's query that must not change anything.

        Connectors whose database can enforce that for one statement (a READ
        ONLY transaction) override this. Everywhere else the query runs as
        ``execute`` runs it, and the SQL validator is the only guard.
        """
        return await self.execute(conn, query, parameters, limit=limit)

    @abstractmethod
    async def execute_streaming(
        self,
        conn: T,
        query: str,
        parameters: dict[str, Any] | None = None,
        batch_size: int = 1000,
    ) -> AsyncGenerator[list[tuple[Any, ...]], None]:
        """Execute a query and stream results in batches."""
        pass

    @abstractmethod
    async def get_tables(self, conn: T, schema: str | None = None) -> list[str]:
        """Get list of tables in the database."""
        pass

    @abstractmethod
    async def get_columns(
        self, conn: T, table: str, schema: str | None = None
    ) -> list[dict[str, Any]]:
        """Get column information for a table."""
        pass

    @abstractmethod
    async def test_connection(self, conn: T) -> bool:
        """Test if connection is valid."""
        pass

    async def get_table_entries(
        self, conn: T, schema: str | None = None
    ) -> list[dict[str, Any]]:
        """Tables as ``[{"name", "type"}]``.

        The catalog endpoint needs a table's kind (TABLE / VIEW) so the caller
        can cache it without a second round trip, but ``get_tables`` predates
        that and returns bare names. Connectors that can report the kind for
        free override this; everyone else gets the same set ``get_tables``
        returns, labelled TABLE. Deliberately the *same set* — the catalog and
        the column sync must agree on which tables exist, or the cache ends up
        holding tables whose columns never arrive.
        """
        return [
            {"name": name, "type": "TABLE"}
            for name in await self.get_tables(conn, schema=schema)
        ]

    # ------------------------------------------------------------------
    # Virtual objects (custom queries / stored procedures as tables)
    # ------------------------------------------------------------------

    async def execute_plan(
        self,
        conn: T,
        plan: "ExpansionPlan",
        parameters: dict[str, Any] | None = None,
        limit: ResultLimit | None = None,
    ) -> QueryResult:
        """Run an expanded query.

        Custom queries and Postgres functions expand to plain SQL, so the
        default just executes it. Procedure materialization (temp tables) is
        connector-specific and only offered where it is overridden.
        """
        if plan.steps:
            raise SQLExecutionError(
                f"{self.db_type} cannot materialize stored procedures",
                query=plan.sql,
            )
        return await self.execute(conn, plan.sql, parameters, limit=limit)

    async def describe_sql(self, conn: T, sql: str) -> list[dict[str, Any]] | None:
        """Exact result columns of ``sql`` without running it.

        ``[{"name", "sql_type", "nullable"}]``, or None when the database
        offers no way to describe a statement; callers then run it with a
        zero-row filter and read the cursor description instead.
        """
        return None

    async def list_routines(
        self, conn: T, schema: str | None = None, search: str | None = None
    ) -> list[dict[str, Any]]:
        """Routines usable as a table source, with their parameters."""
        raise NotImplementedError(f"{self.db_type} does not support stored procedures as tables")

    async def initialize_pool(self, min_size: int = 1, max_size: int = 10) -> None:
        """Initialize connection pool."""
        self._pool = ConnectionPool(
            connector=self,
            min_size=min_size,
            max_size=max_size,
        )
        await self._pool.initialize()
        self._logger.info(
            "connection_pool_initialized",
            connection_id=self.connection_id,
            min_size=min_size,
            max_size=max_size,
        )

    async def close_pool(self) -> None:
        """Close connection pool."""
        if self._pool:
            await self._pool.close()
            self._pool = None
            self._logger.info(
                "connection_pool_closed",
                connection_id=self.connection_id,
            )

    @asynccontextmanager
    async def get_connection(self) -> AsyncIterator[T]:
        """Get a connection from the pool."""
        if self._pool is None:
            # No pool, create single connection
            conn = await self.connect()
            try:
                yield conn
            finally:
                await self.close_connection(conn)
        else:
            async with self._pool.acquire() as conn:
                yield conn

    def _build_connection_string(self) -> str:
        """Build connection string (override in subclasses if needed)."""
        cfg = self.config
        password = cfg.password.get_secret_value() if cfg.password else ""
        return f"{cfg.db_type.value}://{cfg.username}:{password}@{cfg.host}:{cfg.port}/{cfg.database}"

    def _mask_connection_string(self, conn_str: str) -> str:
        """Mask password in connection string for logging."""
        import re
        return re.sub(r"://([^:]+):([^@]+)@", r"://\1:***@", conn_str)


@dataclass
class ConnectionPool(Generic[T]):
    """
    Connections to one source, at most ``max_size`` at once.

    A connection serves one caller at a time. It is made when first needed,
    checked before it is used again, and dropped when the work on it was
    cancelled, timed out or asked for it (``discard``). A source that refuses
    another connection is made to share the ones already open. A caller that
    would have to wait behind ``max_waiting`` others is told "busy" at once.
    """

    connector: BaseConnector[T]
    min_size: int = 1
    max_size: int = 10
    acquire_timeout: float = 30.0
    connection_timeout: float = 10.0
    idle_timeout: float = 300.0  # 5 minutes
    max_waiting: int = 100

    # (connection, when it became idle), most recently used last
    _idle: list[tuple[T, float]] = field(default_factory=list, init=False)
    _in_use: list[T] = field(default_factory=list, init=False)
    _discarded: list[T] = field(default_factory=list, init=False)
    _connecting: int = field(default=0, init=False)
    # The source's own ceiling, found by being refused; forgotten after a while.
    _ceiling: int = field(default=0, init=False)
    _ceiling_until: float = field(default=0.0, init=False)
    _line: Line = field(default_factory=Line, init=False)
    _closed: bool = field(default=False, init=False)
    _retired: bool = field(default=False, init=False)

    async def initialize(self) -> None:
        """Initialize the pool with minimum connections."""
        for _ in range(self.min_size):
            self._idle.append((await self._connect(), time.monotonic()))

    async def _connect(self) -> T:
        try:
            return await asyncio.wait_for(
                self.connector.connect(),
                timeout=self.connection_timeout,
            )
        except asyncio.TimeoutError:
            raise ConnectionError(
                f"Connection timeout after {self.connection_timeout}s",
                connection_id=self.connector.connection_id,
            )

    def _limit(self) -> int:
        if self._ceiling and time.monotonic() < self._ceiling_until:
            return min(self._ceiling, self.max_size)
        return self.max_size

    def _can_serve(self) -> bool:
        return (
            self._closed
            or bool(self._idle)
            or len(self._in_use) + self._connecting < self._limit()
        )

    def _claim(self) -> T | None:
        """An idle connection, or None for the right to open one."""
        if self._idle and not self._closed:
            conn = self._idle.pop()[0]
            self._in_use.append(conn)
            return conn
        self._connecting += 1
        return None

    def _unclaim(self, conn: T | None) -> None:
        if conn is None:
            self._connecting -= 1
        else:
            self._in_use.remove(conn)
            self._idle.append((conn, time.monotonic()))

    async def _checkout(self) -> T:
        deadline = time.monotonic() + self.acquire_timeout
        first = False
        while True:
            try:
                conn = await self._line.enter(
                    self._can_serve, self._claim, self._unclaim,
                    timeout=max(0.0, deadline - time.monotonic()),
                    max_waiting=self.max_waiting,
                    first=first,
                )
            except LineFull:
                raise BusyError("Too many queries are already waiting for this data source")
            except asyncio.TimeoutError:
                raise BusyError(
                    f"No connection to this data source came free in {self.acquire_timeout:g}s"
                )
            first = True  # whoever has had a turn keeps its place
            if self._closed:
                self._unclaim(conn)
                raise ConnectionError(
                    "Connection pool is closed",
                    connection_id=self.connector.connection_id,
                )
            if conn is not None:
                if await self._validate_connection(conn):
                    return conn
                await self._give_up(conn)
                continue
            try:
                conn = await self._connect()
            except ConnectionError:
                if not self._in_use:
                    raise
                self._ceiling = len(self._in_use)
                self._ceiling_until = time.monotonic() + self.idle_timeout
                continue
            else:
                self._in_use.append(conn)
                return conn
            finally:
                self._connecting -= 1
                self._line.serve()  # its place may be free again

    async def _give_up(self, conn: T) -> None:
        """Drop a connection that is checked out."""
        self._in_use.remove(conn)
        try:
            await self.connector.close_connection(conn)
        except Exception:
            pass
        finally:
            self._line.serve()

    def discard(self, conn: T) -> None:
        """Do not reuse ``conn``: it is closed when it is returned."""
        self._discarded.append(conn)

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[T]:
        """Acquire a connection from the pool."""
        conn = await self._checkout()
        broken = False
        try:
            yield conn
        except (asyncio.CancelledError, asyncio.TimeoutError):
            broken = True
            raise
        finally:
            if conn in self._discarded:
                self._discarded.remove(conn)
                broken = True
            if broken or self._closed or self._retired:
                await self._give_up(conn)
            else:
                self._in_use.remove(conn)
                self._idle.append((conn, time.monotonic()))
                self._line.serve()
                loop = asyncio.get_running_loop()
                loop.call_later(self.idle_timeout, self._trim)
                loop.call_later(self.idle_timeout * _LONG_IDLE, self._trim)

    def _trim(self) -> None:
        """Close connections left idle: all but one after ``idle_timeout``, that
        one too when the source has gone unused for much longer."""
        now = time.monotonic()
        while self._idle:
            age = now - self._idle[0][1]
            patience = self.idle_timeout * (1 if len(self._idle) > 1 else _LONG_IDLE)
            if age < patience * 0.99:  # timers may fire a shade early
                return
            conn = self._idle.pop(0)[0]
            asyncio.ensure_future(self.connector.close_connection(conn))

    async def _validate_connection(self, conn: T) -> bool:
        """Validate a connection is still usable."""
        try:
            return await asyncio.wait_for(
                self.connector.test_connection(conn),
                timeout=5.0,
            )
        except asyncio.CancelledError:
            await self._give_up(conn)
            raise
        except Exception:
            return False

    async def retire(self) -> None:
        """Stop keeping connections: the idle ones close now, the others when
        their query is done."""
        self._retired = True
        while self._idle:
            try:
                await self.connector.close_connection(self._idle.pop()[0])
            except Exception:
                pass

    async def close(self) -> None:
        """Close all connections in the pool."""
        self._closed = True
        connections = [c for c, _ in self._idle] + list(self._in_use)
        self._idle.clear()
        for conn in connections:
            try:
                await self.connector.close_connection(conn)
            except Exception:
                pass
        self._line.serve()

    @property
    def size(self) -> int:
        """Current pool size."""
        return len(self._idle) + len(self._in_use)

    @property
    def available_count(self) -> int:
        """Number of available connections."""
        return len(self._idle)

    @property
    def in_use_count(self) -> int:
        """Number of connections in use."""
        return len(self._in_use)
