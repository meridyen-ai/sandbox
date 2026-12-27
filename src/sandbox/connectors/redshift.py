"""
Amazon Redshift Connector

Redshift speaks the PostgreSQL wire protocol but not the parts of it asyncpg
relies on (server-side type introspection), so it is reached with psycopg2.
"""

from __future__ import annotations

from typing import Any

from sandbox.connectors.dbapi import DBAPIConnector, InformationSchemaMixin
from sandbox.connectors.tls import VERIFYING_SSL_MODES


class LibpqConnector(DBAPIConnector):
    """A server reached through libpq (psycopg2) with PostgreSQL's SSL modes."""

    driver_modules = ("psycopg2",)
    placeholder = "%s"
    default_port = 5432
    # The mode of a connection that states none: libpq's own default.
    default_ssl_mode = "prefer"

    def _open(self) -> Any:
        import psycopg2

        cfg = self.config
        mode = self._ssl_mode() if (cfg.ssl_mode or cfg.ssl_enabled) else self.default_ssl_mode
        params: dict[str, Any] = {
            "host": cfg.host,
            "port": cfg.port or self.default_port,
            "dbname": cfg.database,
            "user": cfg.username,
            "password": cfg.password.get_secret_value(),
            "connect_timeout": cfg.connection_timeout,
            "sslmode": mode,
        }
        if mode in VERIFYING_SSL_MODES:
            params["sslrootcert"] = self._trust_store(mode)
        conn = psycopg2.connect(**params)
        # Each statement stands alone; nothing is left open in a transaction.
        conn.autocommit = True
        return conn

    def _run_query(
        self, conn: Any, query: str, parameters: dict[str, Any] | None
    ) -> Any:
        """The caller's query through a server-side cursor: a client cursor
        receives the whole result inside execute(). A server that cannot
        declare a cursor gets the client one."""
        import psycopg2

        conn.autocommit = False  # a cursor lives inside a transaction
        cursor = conn.cursor(name="sandbox_result")
        try:
            if parameters:
                cursor.execute(*self._convert_parameters(query, parameters))
            else:
                cursor.execute(query)
        except (psycopg2.NotSupportedError, psycopg2.errors.SyntaxError):
            conn.rollback()
            conn.autocommit = True
            return super()._run_query(conn, query, parameters)
        except Exception:
            conn.rollback()
            conn.autocommit = True
            raise
        return cursor

    def _has_result(self, cursor: Any) -> bool:
        # A server-side cursor has no description before its first fetch.
        return bool(cursor.name) or bool(cursor.description)

    def _finish_query(self, conn: Any, cursor: Any, truncated: bool) -> None:
        super()._finish_query(conn, cursor, truncated)
        if not conn.autocommit and not truncated:
            conn.commit()
            conn.autocommit = True


class RedshiftConnector(InformationSchemaMixin, LibpqConnector):
    """Amazon Redshift (provisioned clusters and Serverless workgroups)."""

    label = "Amazon Redshift"
    default_port = 5439

    def _default_schema(self) -> str | None:
        return "public"
