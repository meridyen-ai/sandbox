"""
PostgreSQL Database Connector

Provides async PostgreSQL connectivity using asyncpg.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, AsyncGenerator

import asyncpg
from asyncpg import Connection, Pool

from sandbox.connectors.base import BaseConnector, QueryResult
from sandbox.connectors.host_policy import verify_peer, vet_destination
from sandbox.connectors.limits import ResultLimit
from sandbox.connectors.tls import build_ssl_context, resolve_ssl_mode
from sandbox.core.config import DatabaseConnectionConfig
from sandbox.core.exceptions import BusyError, ConnectionError, SQLExecutionError
from sandbox.core.logging import get_logger

logger = get_logger(__name__)

# asyncpg reports internal type names; show the SQL spelling users know.
_PG_TYPE_NAMES = {
    "int2": "smallint",
    "int4": "integer",
    "int8": "bigint",
    "float4": "real",
    "float8": "double precision",
    "bool": "boolean",
    "varchar": "character varying",
    "bpchar": "character",
    "timestamptz": "timestamp with time zone",
    "timestamp": "timestamp without time zone",
    "timetz": "time with time zone",
}

# A schema name that may be written into SET search_path (see _search_path).
_SCHEMA_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")


class PostgreSQLConnector(BaseConnector[Connection]):
    """
    PostgreSQL connector using asyncpg.

    Features:
    - Native async support
    - Prepared statements
    - Connection pooling
    - SSL/TLS support
    """

    def _search_path(self, schema_name: str) -> str:
        """The connection's schema(s) as quoted identifiers for SET search_path.

        The value is whatever was typed into the connection form and SET takes
        no bind parameters, so it is written into the statement. Each
        comma-separated name must therefore be a plain identifier; it is
        lowercased (what Postgres did with it unquoted) and quoted. Anything
        else is refused before a connection is opened.
        """
        names = [name.strip() for name in schema_name.split(",")]
        for name in names:
            if not _SCHEMA_NAME.fullmatch(name):
                raise ConnectionError(
                    f"Schema name {name!r} is not a valid identifier: use letters, "
                    "digits and underscores, starting with a letter or underscore",
                    connection_id=self.connection_id,
                    db_type=self.db_type,
                )
        return ", ".join(f'"{name.lower()}"' for name in names)

    async def connect(self) -> Connection:
        """Create a new PostgreSQL connection."""
        cfg = self.config

        # What asyncpg is told, per mode (see connectors/tls.py):
        #   disable        False - no TLS negotiation at all
        #   allow, prefer  the mode name - asyncpg's own opportunistic handling
        #   require        a context that encrypts and verifies nothing
        #   verify-*       a context that verifies, or this raises
        # Passing a context makes TLS mandatory in asyncpg: a server that
        # refuses the upgrade fails the connection instead of going plaintext.
        ssl_mode = resolve_ssl_mode(cfg)
        ssl_param: Any
        if ssl_mode == "disable":
            ssl_param = False
        elif ssl_mode in ("allow", "prefer"):
            ssl_param = ssl_mode
        else:
            ssl_param = build_ssl_context(
                ssl_mode,
                cfg.ssl_ca_cert,
                connection_id=self.connection_id,
                db_type=self.db_type,
            )

        search_path = self._search_path(cfg.schema_name) if cfg.schema_name else None

        # Where this may point is decided in connectors/host_policy.py. Without
        # TLS nothing needs the host name again, so the checked addresses are
        # dialled (asyncpg tries them in order). With TLS the name is needed
        # for SNI and certificate checks, so the name is dialled and the
        # address that answered is checked below.
        vetted = await vet_destination(cfg)
        dial_host: Any = cfg.host
        if vetted.enforced and ssl_param is False:
            dial_host = list(vetted.addresses)

        try:
            conn = await asyncpg.connect(
                host=dial_host,
                port=cfg.port,
                database=cfg.database,
                user=cfg.username,
                password=cfg.password.get_secret_value(),
                ssl=ssl_param,
                timeout=cfg.connection_timeout,
                command_timeout=cfg.query_timeout,
            )

            try:
                # asyncpg exposes the asyncio transport
                transport = getattr(conn, "_transport", None)
                verify_peer(
                    cfg, vetted, transport.get_extra_info("peername") if transport else None
                )
            except ConnectionError:
                conn.terminate()
                raise

            # Enable TCP keepalives on the underlying socket. asyncpg's
            # command_timeout is enforced by sending a cancel request over the
            # SAME socket, so when a remote peer (e.g. a cross-internet ERP
            # behind NAT/a firewall) silently drops an idle pooled connection,
            # both the query AND its cancel block forever on a dead socket and
            # the connection wedges indefinitely. Keepalives let the kernel
            # detect the dead peer within ~seconds and error the socket, and
            # TCP_USER_TIMEOUT bounds how long an unacked send (the cancel
            # included) waits before the socket fails. Best-effort: skip
            # silently on platforms/sockets that don't support an option.
            self._enable_tcp_keepalive(conn)

            # Set search path if schema specified
            if search_path:
                await conn.execute(f"SET search_path TO {search_path}, public")

            self._logger.debug(
                "connection_created",
                connection_id=self.connection_id,
                host=cfg.host,
                database=cfg.database,
            )

            return conn

        except ConnectionError:
            raise
        except asyncpg.InvalidPasswordError:
            raise ConnectionError(
                "Invalid database credentials",
                connection_id=self.connection_id,
                db_type=self.db_type,
            )
        except asyncpg.InvalidCatalogNameError:
            raise ConnectionError(
                f"Database '{cfg.database}' does not exist",
                connection_id=self.connection_id,
                db_type=self.db_type,
            )
        except Exception as e:
            raise ConnectionError(
                f"Failed to connect to PostgreSQL: {e}",
                connection_id=self.connection_id,
                db_type=self.db_type,
                cause=e,
            )

    # TCP keepalive tuning (seconds). Detect a dead peer in ~15s+3*5s=30s
    # rather than never; TCP_USER_TIMEOUT caps an unacked send at 30s.
    _KEEPALIVE_IDLE_S = 15
    _KEEPALIVE_INTERVAL_S = 5
    _KEEPALIVE_COUNT = 3
    _TCP_USER_TIMEOUT_MS = 30_000

    def _enable_tcp_keepalive(self, conn: Connection) -> None:
        """Turn on TCP keepalives for a connection's socket (best-effort)."""
        import socket

        try:
            transport = conn._transport  # asyncpg exposes the asyncio transport
            sock = transport.get_extra_info("socket") if transport else None
        except Exception:
            sock = None
        if sock is None:
            return

        def _set(level: int, optname: str, value: int) -> None:
            opt = getattr(socket, optname, None)
            if opt is None:  # option not defined on this platform
                return
            try:
                sock.setsockopt(level, opt, value)
            except (OSError, PermissionError):
                pass  # unsupported for this socket family; keep the others

        _set(socket.SOL_SOCKET, "SO_KEEPALIVE", 1)
        _set(socket.IPPROTO_TCP, "TCP_KEEPIDLE", self._KEEPALIVE_IDLE_S)
        _set(socket.IPPROTO_TCP, "TCP_KEEPINTVL", self._KEEPALIVE_INTERVAL_S)
        _set(socket.IPPROTO_TCP, "TCP_KEEPCNT", self._KEEPALIVE_COUNT)
        # Linux-only: bound total time an unacked segment may stay in-flight.
        _set(socket.IPPROTO_TCP, "TCP_USER_TIMEOUT", self._TCP_USER_TIMEOUT_MS)

    async def close_connection(self, conn: Connection) -> None:
        """Close a PostgreSQL connection, waiting only so long for a dead server."""
        try:
            await conn.close(timeout=self._END_TRANSACTION_TIMEOUT_S)
        except Exception as e:
            conn.terminate()
            self._logger.warning(
                "connection_close_error",
                connection_id=self.connection_id,
                error=str(e),
            )

    async def execute(
        self,
        conn: Connection,
        query: str,
        parameters: dict[str, Any] | None = None,
        limit: ResultLimit | None = None,
    ) -> QueryResult:
        """Execute a query and return results."""
        limit = limit or ResultLimit()
        try:
            # Convert named parameters to positional if needed
            if parameters:
                query, args = self._convert_parameters(query, parameters)
            else:
                args = []

            # Execute query
            stmt = await conn.prepare(query)
            if stmt.get_attributes():
                await self._read_rows(conn, stmt, query, args, limit)
            else:
                await stmt.fetch(*args)

            # Extract column info
            columns = [attr.name for attr in stmt.get_attributes()]
            column_types = [
                getattr(attr.type, 'name', str(attr.type))
                for attr in stmt.get_attributes()
            ]

            return QueryResult(
                columns=columns,
                column_types=column_types,
                rows=limit.rows,
                row_count=len(limit.rows),
                truncated=limit.truncated,
            )

        except BusyError:
            raise
        except asyncpg.PostgresSyntaxError as e:
            raise SQLExecutionError(
                f"SQL syntax error: {e}",
                query=query,
            )
        except asyncpg.UndefinedTableError as e:
            raise SQLExecutionError(
                f"Table not found: {e}",
                query=query,
            )
        except asyncpg.UndefinedColumnError as e:
            raise SQLExecutionError(
                f"Column not found: {e}",
                query=query,
            )
        except asyncpg.InsufficientPrivilegeError as e:
            raise SQLExecutionError(
                f"Insufficient privileges: {e}",
                query=query,
            )
        except Exception as e:
            raise SQLExecutionError(
                f"Query execution failed: {e}",
                query=query,
                cause=e,
            )

    async def _drop_cancelled(self, conn: Connection) -> None:
        """Drop a connection whose query was cancelled. Closing sends the
        server its cancel request first; ``terminate`` alone would throw that
        request away and leave the query running."""
        try:
            await conn.close(timeout=self._END_TRANSACTION_TIMEOUT_S)
        except BaseException:
            conn.terminate()
            raise

    async def _read_rows(
        self, conn: Connection, stmt: Any, query: str, args: Any, limit: ResultLimit
    ) -> None:
        """Read no more than the limit keeps.

        PostgreSQL runs a statement read in pieces (a portal with a row count,
        or a cursor) without parallel workers, so the query is first read whole,
        bounded inside the database. Only a result too large for that is read in
        pieces through a portal.
        """
        if not conn.is_in_transaction():
            async with conn.transaction():
                await self._read_rows(conn, stmt, query, args, limit)
            return
        if await self._read_whole(conn, query, args, len(stmt.get_attributes()), limit):
            return
        cursor = await stmt.cursor(*args)
        while True:
            batch = await cursor.fetch(limit.batch_size)
            if not batch or not limit.add(batch):
                return

    @staticmethod
    def _bounded_sql(query: str, max_rows: int, budget: int, columns: int) -> str:
        """``query`` with the database stopping the rows after ``max_rows + 1``,
        or after the row at which their size passes ``budget``. A row's size is
        PostgreSQL's plus what Python adds to each of its values."""
        query = query.rstrip().rstrip(";")
        return (
            "SELECT * FROM ("
            "SELECT _m.*, sum(_m.__sbx_row) OVER (ROWS UNBOUNDED PRECEDING) AS __sbx_total FROM ("
            "SELECT _q.*, coalesce(pg_column_size(_q.*), 0) "
            f"+ {int(columns) * PostgreSQLConnector._VALUE_OVERHEAD_BYTES} AS __sbx_row "
            f"FROM (\n{query}\n) AS _q "
            f"LIMIT {int(max_rows) + 1}"
            ") AS _m) AS _b "
            f"WHERE _b.__sbx_total - _b.__sbx_row <= {int(budget)}"
        )

    async def _read_whole(
        self, conn: Connection, query: str, args: Any, columns: int, limit: ResultLimit
    ) -> bool:
        """Read the result in one go, as a parallel plan needs; False, with
        nothing read, when the database will not take the query inside another
        (SHOW, EXPLAIN, a server without these functions) or the result is
        larger than one go may hold.

        An error from running the query is the query's own and is raised: it
        is not run a second time. Whether a result was cut is decided only by
        ``limit``: one that reached the size bound here is read again in
        pieces, which tells a last row from one that has more behind it.
        """
        budget = min(limit.max_bytes, self._ONE_GO_BYTES)
        attempt = conn.transaction()  # a savepoint, so a refusal costs nothing
        await attempt.start()
        try:
            statement = await conn.prepare(
                self._bounded_sql(query, limit.max_rows, budget, columns)
            )
        except asyncpg.PostgresError:
            await attempt.rollback()
            return False
        try:
            records = await statement.fetch(*args)
        except asyncpg.PostgresError:
            try:
                await attempt.rollback()
            except Exception:
                pass  # the query's error is the one to report
            raise
        if records and records[-1][-1] > budget:
            await attempt.rollback()  # whatever the query did is undone
            return False
        await attempt.commit()
        records.reverse()
        more = True
        while records and more:
            batch = [records.pop() for _ in range(min(len(records), 1000))]
            more = limit.add(batch, lambda record: tuple(record)[:-2])
        return True

    # One uninterrupted read is not counted against the in-flight budget, so it
    # is small at every container size (see connectors/limits.py).
    _ONE_GO_BYTES = 16 * 1024 * 1024
    # What Python holds for a value beyond the bytes PostgreSQL counts.
    _VALUE_OVERHEAD_BYTES = 48

    # Set once a server has answered BEGIN READ ONLY with "no such syntax":
    # a PostgreSQL-compatible engine without read-only transactions.
    _read_only_unsupported: bool = False
    # How long ending the transaction may take before the connection is dropped.
    _END_TRANSACTION_TIMEOUT_S = 5.0

    async def execute_read_only(
        self,
        conn: Connection,
        query: str,
        parameters: dict[str, Any] | None = None,
        limit: ResultLimit | None = None,
    ) -> QueryResult:
        """Execute a caller's query inside a READ ONLY transaction.

        The database then refuses every write the SQL validator did not
        recognise: DML, DDL, sequence changes, and the same inside any
        function the query calls. The connection is reused, so the transaction
        is always ended here; when that cannot be done (the caller's timeout
        cancelled the query, or the server no longer answers) the connection is
        dropped and the next query opens a new one.
        """
        if self._read_only_unsupported:
            return await self.execute(conn, query, parameters, limit=limit)

        transaction = conn.transaction(readonly=True)
        try:
            await transaction.start()
        except (asyncpg.PostgresSyntaxError, asyncpg.FeatureNotSupportedError) as e:
            self._read_only_unsupported = True
            self._logger.warning(
                "read_only_transaction_unsupported",
                connection_id=self.connection_id,
                error=str(e),
            )
            return await self.execute(conn, query, parameters, limit=limit)
        except Exception as e:
            raise SQLExecutionError(
                f"Query execution failed: {e}",
                query=query,
                cause=e,
            )

        try:
            result = await self.execute(conn, query, parameters, limit=limit)
        except Exception:
            try:
                await asyncio.wait_for(
                    transaction.rollback(), timeout=self._END_TRANSACTION_TIMEOUT_S
                )
            except Exception:
                conn.terminate()
            except BaseException:
                conn.terminate()
                raise
            raise
        except BaseException:
            await self._drop_cancelled(conn)
            raise

        try:
            await asyncio.wait_for(
                transaction.commit(), timeout=self._END_TRANSACTION_TIMEOUT_S
            )
        except Exception as e:
            conn.terminate()
            raise SQLExecutionError(
                f"Query execution failed: {e}",
                query=query,
                cause=e,
            )
        except BaseException:
            conn.terminate()
            raise
        return result

    async def execute_streaming(
        self,
        conn: Connection,
        query: str,
        parameters: dict[str, Any] | None = None,
        batch_size: int = 1000,
    ) -> AsyncGenerator[list[tuple[Any, ...]], None]:
        """Execute a query and stream results in batches."""
        try:
            if parameters:
                query, args = self._convert_parameters(query, parameters)
            else:
                args = []

            # Use cursor for streaming
            async with conn.transaction():
                cursor = await conn.cursor(query, *args)

                while True:
                    batch = await cursor.fetch(batch_size)
                    if not batch:
                        break
                    yield [tuple(r) for r in batch]

        except Exception as e:
            raise SQLExecutionError(
                f"Streaming query failed: {e}",
                query=query,
                cause=e,
            )

    # relkind → catalog kind: views and materialized views are VIEWs;
    # plain, partitioned and foreign tables are TABLEs.
    _VIEW_RELKINDS = ("v", "m")

    async def get_tables(self, conn: Connection, schema: str | None = None) -> list[str]:
        """Get list of tables and views in the database."""
        return [e["name"] for e in await self.get_table_entries(conn, schema=schema)]

    async def get_table_entries(
        self, conn: Connection, schema: str | None = None
    ) -> list[dict[str, Any]]:
        """Tables and views as ``[{"name", "type"}]`` (TABLE / VIEW).

        Read from pg_class rather than information_schema.tables because the
        latter never lists materialized views. has_table_privilege keeps the
        set limited to what the login can read, matching information_schema.
        (CockroachDB leaves relispartition NULL, hence IS NOT TRUE.)
        """
        schema = schema or self.config.schema_name or "public"

        query = """
            SELECT c.relname AS name, c.relkind::text AS relkind
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = $1
              AND c.relkind IN ('r', 'p', 'f', 'v', 'm')
              AND c.relispartition IS NOT TRUE
              AND has_table_privilege(c.oid, 'SELECT')
            ORDER BY c.relname
        """

        result = await conn.fetch(query, schema)
        return [
            {
                "name": r["name"],
                "type": "VIEW" if r["relkind"] in self._VIEW_RELKINDS else "TABLE",
            }
            for r in result
        ]

    async def get_columns(
        self, conn: Connection, table: str, schema: str | None = None
    ) -> list[dict[str, Any]]:
        """Get column information for a table."""
        schema = schema or self.config.schema_name or "public"

        query = """
            SELECT
                c.column_name,
                c.data_type,
                c.is_nullable,
                c.column_default,
                c.character_maximum_length,
                c.numeric_precision,
                c.numeric_scale,
                CASE WHEN pk.column_name IS NOT NULL THEN true ELSE false END AS is_primary_key,
                CASE WHEN uq.column_name IS NOT NULL THEN true ELSE false END AS is_unique,
                CASE WHEN fk.column_name IS NOT NULL THEN true ELSE false END AS is_foreign_key,
                fk.foreign_table_schema,
                fk.foreign_table_name,
                fk.foreign_column_name
            FROM information_schema.columns c
            LEFT JOIN (
                SELECT kcu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_name = kcu.constraint_name
                    AND tc.table_schema = kcu.table_schema
                WHERE tc.table_schema = $1
                    AND tc.table_name = $2
                    AND tc.constraint_type = 'PRIMARY KEY'
            ) pk ON pk.column_name = c.column_name
            LEFT JOIN (
                SELECT DISTINCT kcu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_name = kcu.constraint_name
                    AND tc.table_schema = kcu.table_schema
                WHERE tc.table_schema = $1
                    AND tc.table_name = $2
                    AND tc.constraint_type = 'UNIQUE'
            ) uq ON uq.column_name = c.column_name
            LEFT JOIN (
                SELECT
                    kcu.column_name,
                    ccu.table_schema AS foreign_table_schema,
                    ccu.table_name AS foreign_table_name,
                    ccu.column_name AS foreign_column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_name = kcu.constraint_name
                    AND tc.table_schema = kcu.table_schema
                JOIN information_schema.constraint_column_usage ccu
                    ON tc.constraint_name = ccu.constraint_name
                    AND tc.table_schema = ccu.table_schema
                WHERE tc.table_schema = $1
                    AND tc.table_name = $2
                    AND tc.constraint_type = 'FOREIGN KEY'
            ) fk ON fk.column_name = c.column_name
            WHERE c.table_schema = $1
              AND c.table_name = $2
            ORDER BY c.ordinal_position
        """

        result = await conn.fetch(query, schema, table)
        if not result:
            # information_schema.columns never covers materialized views.
            return (await self._matview_columns(conn, schema, table)).get(table, [])
        return [
            {
                "name": r["column_name"],
                "type": r["data_type"],
                "nullable": r["is_nullable"] == "YES",
                "default": r["column_default"],
                "max_length": r["character_maximum_length"],
                "precision": r["numeric_precision"],
                "scale": r["numeric_scale"],
                "is_primary_key": r["is_primary_key"],
                "is_unique": r["is_unique"],
                "is_foreign_key": r["is_foreign_key"],
                "foreign_table": (
                    f"{r['foreign_table_schema']}.{r['foreign_table_name']}.{r['foreign_column_name']}"
                    if r["is_foreign_key"] else None
                ),
            }
            for r in result
        ]

    async def get_all_columns(
        self, conn: Connection, schema: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Batch-fetch columns for ALL tables in one query.
        Returns dict: table_name -> [columns].
        This is ~50-100x faster than calling get_columns() per table.
        """
        schema = schema or self.config.schema_name or "public"

        # Constraint flags come from pg_catalog, NOT the information_schema
        # constraint views: constraint_column_usage / key_column_usage are
        # per-row-privilege-checked UNION views that take 80-90+ seconds on a
        # database with a few hundred constraints (observed on meridyen_os),
        # which is what made schema full-sync time out. The pg_catalog rewrite
        # returns byte-identical rows in ~30ms.
        query = """
            SELECT
                c.table_name,
                c.column_name,
                c.data_type,
                c.is_nullable,
                c.column_default,
                c.character_maximum_length,
                c.numeric_precision,
                c.numeric_scale,
                c.ordinal_position,
                (pk.column_name IS NOT NULL) AS is_primary_key,
                (uq.column_name IS NOT NULL) AS is_unique,
                (fk.column_name IS NOT NULL) AS is_foreign_key,
                fk.foreign_table_schema,
                fk.foreign_table_name,
                fk.foreign_column_name
            FROM information_schema.columns c
            LEFT JOIN (
                SELECT t.relname AS table_name, a.attname AS column_name
                FROM pg_constraint con
                JOIN pg_class t ON t.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                CROSS JOIN LATERAL unnest(con.conkey) AS ck(attnum)
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ck.attnum
                WHERE con.contype = 'p' AND n.nspname = $1
            ) pk ON pk.table_name = c.table_name AND pk.column_name = c.column_name
            LEFT JOIN (
                SELECT DISTINCT t.relname AS table_name, a.attname AS column_name
                FROM pg_constraint con
                JOIN pg_class t ON t.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                CROSS JOIN LATERAL unnest(con.conkey) AS ck(attnum)
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ck.attnum
                WHERE con.contype = 'u' AND n.nspname = $1
            ) uq ON uq.table_name = c.table_name AND uq.column_name = c.column_name
            LEFT JOIN (
                SELECT DISTINCT ON (t.relname, a.attname)
                    t.relname AS table_name,
                    a.attname AS column_name,
                    fn.nspname AS foreign_table_schema,
                    ft.relname AS foreign_table_name,
                    fa.attname AS foreign_column_name
                FROM pg_constraint con
                JOIN pg_class t ON t.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                JOIN pg_class ft ON ft.oid = con.confrelid
                JOIN pg_namespace fn ON fn.oid = ft.relnamespace
                CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS ck(attnum, ord)
                JOIN LATERAL unnest(con.confkey) WITH ORDINALITY AS cfk(attnum, ord)
                    ON cfk.ord = ck.ord
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ck.attnum
                JOIN pg_attribute fa ON fa.attrelid = ft.oid AND fa.attnum = cfk.attnum
                WHERE con.contype = 'f' AND n.nspname = $1
            ) fk ON fk.table_name = c.table_name AND fk.column_name = c.column_name
            WHERE c.table_schema = $1
              AND c.table_name IN (
                  SELECT tc.relname
                  FROM pg_class tc
                  JOIN pg_namespace tn ON tn.oid = tc.relnamespace
                  WHERE tn.nspname = $1 AND tc.relkind IN ('r', 'p', 'f', 'v')
              )
            ORDER BY c.table_name, c.ordinal_position
        """

        result = await conn.fetch(query, schema)

        tables: dict[str, list[dict[str, Any]]] = {}
        for r in result:
            table_name = r["table_name"]
            if table_name not in tables:
                tables[table_name] = []
            tables[table_name].append({
                "name": r["column_name"],
                "type": r["data_type"],
                "nullable": r["is_nullable"] == "YES",
                "default": r["column_default"],
                "max_length": r["character_maximum_length"],
                "precision": r["numeric_precision"],
                "scale": r["numeric_scale"],
                "is_primary_key": r["is_primary_key"],
                "is_unique": r["is_unique"],
                "is_foreign_key": r["is_foreign_key"],
                "foreign_table": (
                    f"{r['foreign_table_schema']}.{r['foreign_table_name']}.{r['foreign_column_name']}"
                    if r["is_foreign_key"] else None
                ),
            })

        # Materialized views are invisible to information_schema.columns.
        for name, cols in (await self._matview_columns(conn, schema)).items():
            tables.setdefault(name, cols)

        return tables

    async def _matview_columns(
        self, conn: Connection, schema: str, table: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Columns of materialized views, read straight from pg_attribute."""
        query = """
            SELECT c.relname AS table_name,
                   a.attname AS column_name,
                   format_type(a.atttypid, a.atttypmod) AS data_type,
                   NOT a.attnotnull AS nullable
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = $1
              AND c.relkind = 'm'
              AND a.attnum > 0 AND NOT a.attisdropped
              AND ($2::text IS NULL OR c.relname = $2)
              AND has_table_privilege(c.oid, 'SELECT')
            ORDER BY c.relname, a.attnum
        """
        tables: dict[str, list[dict[str, Any]]] = {}
        for r in await conn.fetch(query, schema, table):
            tables.setdefault(r["table_name"], []).append({
                "name": r["column_name"],
                "type": r["data_type"],
                "nullable": r["nullable"],
                "default": None,
                "max_length": None,
                "precision": None,
                "scale": None,
                "is_primary_key": False,
                "is_unique": False,
                "is_foreign_key": False,
                "foreign_table": None,
            })
        return tables

    # ------------------------------------------------------------------
    # Virtual objects
    # ------------------------------------------------------------------

    async def describe_sql(self, conn: Connection, sql: str) -> list[dict[str, Any]] | None:
        """Result columns from a prepared statement — nothing is executed."""
        try:
            stmt = await conn.prepare(sql)
        except Exception:
            return None
        return [
            {
                "name": attr.name,
                "sql_type": _PG_TYPE_NAMES.get(attr.type.name, attr.type.name),
                "nullable": True,
            }
            for attr in stmt.get_attributes()
        ]

    async def list_routines(
        self, conn: Connection, schema: str | None = None, search: str | None = None
    ) -> list[dict[str, Any]]:
        """Set-returning functions the login may execute, with input parameters.

        Only set-returning functions qualify: a Postgres PROCEDURE cannot return
        rows, and a scalar function is not a table.
        """
        query = """
            SELECT n.nspname AS schema,
                   p.proname AS name,
                   pg_get_function_identity_arguments(p.oid) AS signature,
                   pg_get_function_result(p.oid) AS returns,
                   p.pronargs AS nargs,
                   p.pronargdefaults AS nargdefaults,
                   (
                       SELECT COALESCE(json_agg(json_build_object(
                                  'name', COALESCE(p.proargnames[a.ord], ''),
                                  'sql_type', format_type(a.typ, NULL)
                              ) ORDER BY a.ord), '[]'::json)
                       FROM unnest(COALESCE(p.proallargtypes, p.proargtypes::oid[]))
                            WITH ORDINALITY AS a(typ, ord)
                       WHERE p.proargmodes IS NULL
                          OR p.proargmodes[a.ord] IN ('i', 'b', 'v')
                   )::text AS params
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE p.prokind = 'f'
              AND p.proretset
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_%'
              AND has_function_privilege(p.oid, 'EXECUTE')
              AND ($1::text IS NULL OR n.nspname = $1)
              AND ($2::text IS NULL OR p.proname ILIKE '%' || $2 || '%')
            ORDER BY n.nspname, p.proname
            LIMIT 1000
        """
        import json

        routines = []
        for r in await conn.fetch(query, schema, search):
            params = json.loads(r["params"] or "[]")
            first_default = r["nargs"] - r["nargdefaults"]
            for i, prm in enumerate(params):
                prm["is_output"] = False
                prm["has_default"] = i >= first_default
            routines.append({
                "schema": r["schema"],
                "name": r["name"],
                "signature": r["signature"],
                "returns": r["returns"],
                "params": params,
            })
        return routines

    async def test_connection(self, conn: Connection) -> bool:
        """Test if connection is valid."""
        try:
            await conn.fetchval("SELECT 1")
            return True
        except Exception:
            return False

    def _convert_parameters(
        self, query: str, parameters: dict[str, Any]
    ) -> tuple[str, list[Any]]:
        """
        Convert named parameters to positional.

        asyncpg uses $1, $2, etc. for parameters.
        """
        import re

        # Find all named parameters
        pattern = r":(\w+)"
        matches = re.findall(pattern, query)

        # Build positional args
        args = []
        param_map: dict[str, int] = {}

        for match in matches:
            if match not in param_map:
                param_map[match] = len(args) + 1
                args.append(parameters.get(match))

        # Replace named params with positional
        def replace_param(m: re.Match) -> str:
            name = m.group(1)
            return f"${param_map[name]}"

        converted_query = re.sub(pattern, replace_param, query)

        return converted_query, args
