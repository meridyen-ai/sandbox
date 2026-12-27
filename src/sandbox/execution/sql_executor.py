"""
SQL Execution Engine

Secure SQL execution with:
- Query validation and sanitization
- Timeout enforcement
- Resource limiting
- Result processing and masking
"""

from __future__ import annotations

import asyncio
import re
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import sqlglot
from sqlglot.tokens import TokenType

from sandbox.connectors.base import BaseConnector, ConnectionPool
from sandbox.connectors.limits import ResultLimit, in_flight
from sandbox.core.config import get_config, SecurityConfig, ResourceLimitsConfig
from sandbox.core.env import env_int
from sandbox.core.exceptions import (
    BusyError,
    SQLExecutionError,
    SecurityError,
    TimeoutError,
    RowLimitError,
    ValidationError,
)
from sandbox.core.logging import get_logger, log_security_event
from sandbox.execution.base import (
    BaseExecutor,
    ExecutionContext,
    ExecutionMetrics,
    ExecutionResult,
    ExecutionStatus,
)
from sandbox.execution.virtual_objects.errors import sanitize
from sandbox.execution.virtual_objects.expander import DIALECTS
from sandbox.execution.virtual_objects.models import ExpansionPlan
from sandbox.execution.virtual_objects.runner import execute_plan, plan_query

logger = get_logger(__name__)


@dataclass
class ColumnInfo:
    """Information about a result column."""
    name: str
    data_type: str
    is_masked: bool = False


@dataclass
class SQLExecutionResult(ExecutionResult):
    """Result of SQL execution."""
    columns: list[ColumnInfo] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    total_rows_available: int | None = None  # Total before limit applied
    query_hash: str | None = None  # For caching/deduplication
    # Gives the rows' bytes back to the process-wide budget; call once sent.
    release: Callable[[], None] = field(default=lambda: None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        result = super().to_dict()
        result.update({
            "columns": [
                {"name": c.name, "type": c.data_type, "masked": c.is_masked}
                for c in self.columns
            ],
            "rows": self.rows,
            "row_count": self.row_count,
        })
        if self.total_rows_available is not None:
            result["total_rows_available"] = self.total_rows_available
        return result


class SQLValidator:
    """
    SQL query validator.

    Checks queries for:
    - Allowed statement types (SELECT only by default)
    - Banned patterns (DROP, DELETE, etc.)
    - SQL injection patterns
    """

    # Common SQL injection patterns
    INJECTION_PATTERNS = [
        r";\s*--",  # Statement termination with comment
        r"'\s*OR\s+'?1'?\s*=\s*'?1",  # OR 1=1 injection
        r"'\s*OR\s+''='",  # OR ''='' injection
        r"INTO\s+OUTFILE",  # File write
        r"INTO\s+DUMPFILE",  # File write
        r"LOAD_FILE",  # File read
        r"@@version",  # Version enumeration
        r"information_schema",  # Schema enumeration
        r"BENCHMARK\s*\(",  # Timing attack
        r"SLEEP\s*\(",  # Timing attack
        r"WAITFOR\s+DELAY",  # Timing attack (MSSQL)
    ]

    # Functions a query that starts with SELECT can call to do something other
    # than read the connection's tables: read, list or write files on the
    # database server, reach another server, run SQL handed over as text, or
    # change the session and other sessions. A read-only transaction stops none
    # of these, so they are refused by name, in every dialect.
    REFUSED_FUNCTIONS = frozenset({
        # PostgreSQL
        "pg_read_file", "pg_read_binary_file", "pg_stat_file",
        "lo_import", "lo_export",
        "set_config", "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf",
        # MySQL
        "load_file",
        # SQL Server
        "openrowset", "openquery", "opendatasource",
    })
    REFUSED_FUNCTION_PREFIXES = (
        # PostgreSQL
        "pg_ls_", "pg_file_", "dblink",
        "query_to_xml", "cursor_to_xml", "table_to_xml", "schema_to_xml", "database_to_xml",
        # SQL Server
        "xp_",
    )
    def __init__(self, security_config: SecurityConfig | None = None) -> None:
        config = get_config()
        self.security = security_config or config.security
        self._injection_re = re.compile(
            "|".join(self.INJECTION_PATTERNS),
            re.IGNORECASE,
        )
        refused_names = "|".join(
            [re.escape(name) for name in sorted(self.REFUSED_FUNCTIONS)]
            + [re.escape(prefix) + r"\w*" for prefix in self.REFUSED_FUNCTION_PREFIXES]
        )
        # Only for a query the tokenizer cannot read (see _refused_forms): any
        # refused call, INTO, a second statement, or a U&"..." identifier.
        self._refused_text_re = re.compile(
            rf"\b(?:{refused_names})\s*\(|\bINTO\b|;\s*\S|\bU&\"",
            re.IGNORECASE,
        )

    @classmethod
    def _is_refused_function(cls, name: str) -> bool:
        name = name.lower()
        return name in cls.REFUSED_FUNCTIONS or name.startswith(cls.REFUSED_FUNCTION_PREFIXES)

    def _refused_forms(self, query: str, db_type: str | None) -> list[str]:
        """Forms that pass the keyword checks but do more than read tables.

        Read from the query's tokens, in the connection's dialect, so a name
        inside a string literal or as part of a longer identifier is not
        mistaken for a call. A query the tokenizer cannot read (an unterminated
        string, usually) is checked as plain text instead, which only refuses
        more.
        """
        try:
            tokens = sqlglot.tokenize(query, read=DIALECTS.get(db_type or ""))
        except Exception:
            if self._refused_text_re.search(query):
                return ["Query contains a form that is not allowed in a read-only query"]
            return []

        allowed = {statement.upper() for statement in self.security.allowed_sql_statements}
        errors: list[str] = []
        for i, token in enumerate(tokens):
            following = tokens[i + 1] if i + 1 < len(tokens) else None
            if following is not None and following.token_type == TokenType.L_PAREN:
                if self._is_refused_function(token.text):
                    errors.append(f"Query calls a function that is not allowed: {token.text}")
            if token.token_type == TokenType.INTO:
                errors.append("SELECT ... INTO is not allowed")
            if (
                token.token_type == TokenType.SEMICOLON
                and following is not None
                and following.token_type != TokenType.SEMICOLON
                and following.text.upper() not in allowed
            ):
                errors.append(
                    f"Only {', '.join(self.security.allowed_sql_statements)} statements are allowed"
                )
            if (
                token.token_type == TokenType.IDENTIFIER
                and i >= 2
                and tokens[i - 1].token_type == TokenType.AMP
                and tokens[i - 2].text.upper() == "U"
            ):
                # U&"..." spells an identifier in escapes, hiding its name.
                errors.append("Unicode-escaped identifiers are not allowed")
        return list(dict.fromkeys(errors))

    def validate(self, query: str, db_type: str | None = None) -> list[str]:
        """
        Validate a SQL query.

        ``db_type`` is the connection's database type; it selects the dialect
        the query is tokenized in (generic SQL when not given).

        Returns list of validation errors (empty if valid).
        """
        errors: list[str] = []
        query_upper = query.upper().strip()

        # Check statement type
        allowed = self.security.allowed_sql_statements
        if not any(query_upper.startswith(stmt) for stmt in allowed):
            errors.append(
                f"Only {', '.join(allowed)} statements are allowed"
            )
            log_security_event(
                "blocked_sql_statement",
                statement_type=query_upper.split()[0] if query_upper else "EMPTY",
            )

        # Check banned patterns.
        # DML/DDL keywords (DELETE, DROP, UPDATE, CREATE, ...) are matched on WORD
        # BOUNDARIES so the ban still catches the real statement/keyword but not the
        # same letters appearing inside a legitimate identifier — e.g. the audit
        # columns deleted_at / created_at / updated_at that every soft-delete table
        # carries. A plain substring test flagged "deleted_at" as "DELETE" and blocked
        # every WHERE deleted_at IS NULL filter. Symbol patterns ("--", "/*", "xp_",
        # "sp_", ...) keep substring matching, since \b is meaningless around them.
        for pattern in self.security.banned_sql_patterns:
            pu = pattern.upper()
            if pu and pu[0].isalpha() and pu[-1].isalnum():
                hit = re.search(rf"\b{re.escape(pu)}\b", query_upper) is not None
            else:
                hit = pu in query_upper
            if hit:
                errors.append(f"Query contains banned pattern: {pattern}")
                log_security_event(
                    "blocked_sql_pattern",
                    pattern=pattern,
                )

        # Check injection patterns
        if self._injection_re.search(query):
            errors.append("Query contains potential SQL injection pattern")
            log_security_event(
                "sql_injection_detected",
            )

        # Check forms that read like a SELECT but do more than read tables
        refused = self._refused_forms(query, db_type)
        if refused:
            errors.extend(refused)
            log_security_event(
                "blocked_sql_form",
                forms=refused,
            )

        return errors

    def is_read_only(self, query: str) -> bool:
        """Check if query is read-only (SELECT/WITH only)."""
        query_upper = query.upper().strip()
        return query_upper.startswith("SELECT") or query_upper.startswith("WITH")


class DataMasker:
    """
    Data masking for sensitive columns.

    Masks values in columns that match sensitive patterns.
    """

    def __init__(self, security_config: SecurityConfig | None = None) -> None:
        config = get_config()
        self.security = security_config or config.security
        self._patterns = [
            self._pattern_to_regex(p)
            for p in self.security.sensitive_column_patterns
        ]

    @staticmethod
    def _pattern_to_regex(pattern: str) -> re.Pattern[str]:
        """Convert a glob-like pattern to a SEGMENT-AWARE regex.

        `*` matches whole name segments, never part of a word. Column names are
        segmented on `_`, `-`, `.`, digits and camelCase before matching, so
        "*key*" matches `api_key` / `secretKey` / `key` but NOT `key1`,
        `monkey_id` or `turkey`. Bare substring matching made "*key*" mask every
        column with those three letters anywhere — analytical queries aliasing
        label columns as key1/key2 came back as "R*****e" instead of "Revenue",
        which reads as a broken query rather than a security control.
        """
        core = pattern.strip("*")
        escaped = re.escape(core)
        # (?:^|_) … (?:s?)(?:_|$) on the SEGMENTED name: the term must be one or
        # more whole segments, so it can sit anywhere in the name but not inside
        # a word. A trailing plural `s` still counts (`db_credentials`,
        # `api_tokens`) — never weaken a security match for readability.
        return re.compile(rf"(?:^|_){escaped}s?(?:_|$)", re.IGNORECASE)

    @staticmethod
    def _segment(column_name: str) -> str:
        """Normalize a column name to underscore-separated lowercase segments.

        `secretKey` → `secret_key`, `Key1` → `key_1`, `credit-card` → `credit_card`
        — so one boundary rule covers snake_case, camelCase, kebab-case and
        trailing-digit names alike.
        """
        s = re.sub(r"[\-.\s]+", "_", column_name)
        s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", s)   # camelCase → camel_Case
        # NOTE: a trailing digit is deliberately NOT a segment break. `key1` /
        # `key2` are generic positional aliases an analytical query hands to its
        # output columns, not secrets — splitting them to `key_1` would make
        # `key` a whole segment and mask the labels the report needs to read.
        # A real secret is named for what it is (`api_key`, `secret_key`).
        return s.lower()

    def is_sensitive_column(self, column_name: str) -> bool:
        """Check if column name matches sensitive patterns."""
        segmented = self._segment(column_name)
        return any(p.search(segmented) for p in self._patterns)

    def mask_value(self, value: Any, column_name: str) -> Any:
        """Mask a single value if column is sensitive."""
        if not self.security.mask_sensitive_data:
            return value
        if not self.is_sensitive_column(column_name):
            return value
        return self._apply_mask(value)

    def _apply_mask(self, value: Any) -> str:
        """Apply masking to a value."""
        if value is None:
            return None
        if isinstance(value, str):
            if len(value) <= 4:
                return "****"
            # Show first and last char with middle masked
            return f"{value[0]}{'*' * (len(value) - 2)}{value[-1]}"
        # For non-strings, just return masked placeholder
        return "***MASKED***"

    def mask_rows(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """
        Mask sensitive values in rows.

        Returns (masked_rows, set of masked column names).
        """
        if not self.security.mask_sensitive_data:
            return rows, set()

        sensitive_cols = {c for c in columns if self.is_sensitive_column(c)}
        if not sensitive_cols:
            return rows, set()

        masked_rows = []
        for row in rows:
            masked_row = {}
            for key, value in row.items():
                if key in sensitive_cols:
                    masked_row[key] = self._apply_mask(value)
                else:
                    masked_row[key] = value
            masked_rows.append(masked_row)

        return masked_rows, sensitive_cols


class SQLExecutor(BaseExecutor[SQLExecutionResult]):
    """
    SQL Execution Engine.

    Executes SQL queries against configured database connections
    with security validation, timeout enforcement, and result processing.
    """

    def __init__(
        self,
        config: ResourceLimitsConfig | None = None,
        security_config: SecurityConfig | None = None,
    ) -> None:
        super().__init__(config)
        self.validator = SQLValidator(security_config)
        self.masker = DataMasker(security_config)
        # One connector and its connection pool per source
        self._sources: dict[str, BaseConnector] = {}
        self._sources_lock = asyncio.Lock()
        self._retiring: set[asyncio.Task] = set()

    async def validate(self, context: ExecutionContext, **kwargs: Any) -> list[str]:
        """Validate SQL execution request."""
        errors: list[str] = []

        query = kwargs.get("query")
        if not query:
            errors.append("Query is required")
            return errors

        if not isinstance(query, str):
            errors.append("Query must be a string")
            return errors

        # Validate query content, read in the connection's dialect
        connection_id = context.connection_id
        conn_cfg = get_config().get_connection(connection_id or "")
        errors.extend(
            self.validator.validate(
                query, db_type=conn_cfg.db_type.value if conn_cfg is not None else None
            )
        )

        # Validate connection
        if not connection_id:
            errors.append("Connection ID is required")

        return errors

    async def execute(
        self,
        context: ExecutionContext,
        *,
        query: str,
        parameters: dict[str, Any] | None = None,
    ) -> SQLExecutionResult:
        """
        Execute a SQL query.

        Args:
            context: Execution context
            query: SQL query to execute
            parameters: Query parameters (for parameterized queries)

        Returns:
            SQLExecutionResult with query results
        """
        metrics = ExecutionMetrics()
        self._log_start(context, "sql", query_preview=query[:100])
        plan: ExpansionPlan | None = None
        limit: ResultLimit | None = None

        try:
            # Resolve virtual objects (custom queries, stored procedures) the
            # query references. The caller's SQL was validated as-is; what the
            # expansion adds is generated here and never re-validated.
            conn_cfg = get_config().get_connection(context.connection_id or "")
            if conn_cfg is not None:
                plan = await plan_query(conn_cfg, query)
                if not plan.noop:
                    logger.info(
                        "virtual_objects_expanded",
                        request_id=context.request_id,
                        objects=[o.name for o in plan.used],
                        materialized=[s.obj.name for s in plan.steps],
                    )

            # One deadline for everything that follows: the wait for a free
            # connection, connecting, and the query.
            timeout = context.get_timeout(self.config)
            max_rows = context.get_max_rows(self.config)
            limit = ResultLimit(max_rows, shared=in_flight, timeout_seconds=timeout)
            try:
                rows, columns, truncated = await asyncio.wait_for(
                    self._run(context.connection_id, query, parameters, limit, plan),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                limit.release()
                raise TimeoutError(
                    f"Query execution timed out after {timeout} seconds",
                    timeout_seconds=timeout,
                    execution_type="sql",
                )
            except BaseException:
                limit.release()
                raise

            # Process results
            masked_rows, masked_cols = self.masker.mask_rows(
                rows, [c.name for c in columns]
            )

            # Update column info with masking status
            for col in columns:
                col.is_masked = col.name in masked_cols

            # Reading stops at one row past the limit, or at the byte budget.
            # total_rows_available is not a count: it says there was more.
            if truncated or len(masked_rows) > max_rows:
                masked_rows = masked_rows[:max_rows]
                total_available = len(masked_rows) + 1
                logger.warning(
                    "row_limit_applied",
                    request_id=context.request_id,
                    returned_rows=len(masked_rows),
                    bytes_read=limit.bytes,
                )
            else:
                total_available = None

            metrics.complete()
            metrics.rows_returned = len(masked_rows)
            metrics.rows_processed = len(rows)

            result = SQLExecutionResult(
                request_id=context.request_id,
                status=ExecutionStatus.SUCCESS,
                metrics=metrics,
                columns=columns,
                rows=masked_rows,
                row_count=len(masked_rows),
                total_rows_available=total_available,
                release=limit.release,
            )
            # Backstop: a result nobody released still gives its bytes back.
            weakref.finalize(result, limit.release)

            self._log_complete(context, result, "sql", rows_returned=len(masked_rows))
            return result

        except (TimeoutError, BusyError):
            raise
        except SecurityError:
            raise
        except Exception as e:
            if limit is not None:
                limit.release()
            metrics.complete()
            self._log_error(context, e, "sql")
            # Scrubbed and without `cause`: a database error raised while running
            # the expanded batch may name the procedure or its temp table, and
            # the caller (often an LLM) must only ever see the object's name.
            raise SQLExecutionError(
                f"SQL execution failed: {sanitize(str(e), plan)}",
                query=query,
                cause=e if plan is None or plan.noop else None,
            )

    async def _source(self, connection_id: str | None) -> BaseConnector:
        """The connector of a source, with its connection pool.

        The pool holds 3 connections by default (``SANDBOX_SQL_POOL_SIZE``),
        fewer or more for one source with ``extra_params["pool_size"]``, and
        never more than its ``max_pool_size``.
        """
        if not connection_id:
            raise ValidationError("Connection ID is required")

        async with self._sources_lock:
            # Pools of connections that were deleted since.
            for known in list(self._sources):
                if get_config().get_connection(known) is None:
                    self._retire(self._sources.pop(known))

            conn_config = get_config().get_connection(connection_id)
            if not conn_config:
                raise ValidationError(f"Connection not found: {connection_id}")

            connector = self._sources.get(connection_id)
            if connector is not None:
                if connector.config == conn_config:
                    return connector
                self._retire(connector)  # the connection was edited

            from sandbox.connectors import get_connector

            connector = get_connector(conn_config.db_type, config=conn_config)
            try:
                size = int(conn_config.extra_params.get("pool_size") or 0)
            except (TypeError, ValueError):
                size = 0
            size = size or env_int("SANDBOX_SQL_POOL_SIZE", 3)
            connector._pool = ConnectionPool(
                connector=connector,
                min_size=0,
                max_size=max(1, min(size, conn_config.max_pool_size)),
                acquire_timeout=env_int("SANDBOX_SQL_QUEUE_TIMEOUT", 30),
                connection_timeout=float(conn_config.connection_timeout),
                max_waiting=env_int("SANDBOX_SQL_QUEUE_LIMIT", 20, minimum=0),
            )
            self._sources[connection_id] = connector
            return connector

    def _retire(self, connector: BaseConnector) -> None:
        """Close a source's pool without making anyone wait for it: closing a
        connection to a dead host takes a while, and every source needs the lock."""
        task = asyncio.create_task(connector._pool.retire())
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def _run(
        self,
        connection_id: str | None,
        query: str,
        parameters: dict[str, Any] | None,
        limit: ResultLimit,
        plan: ExpansionPlan | None,
    ) -> tuple[list[dict[str, Any]], list[ColumnInfo], bool]:
        connector = await self._source(connection_id)
        pool = connector._pool
        async with pool.acquire() as connection:
            rows, columns, truncated = await self._execute_query(
                connector, connection, query, parameters, limit, plan
            )
            if truncated:
                pool.discard(connection)  # it may still hold unread rows
        return rows, columns, truncated

    async def _execute_query(
        self,
        connector: Any,
        connection: Any,
        query: str,
        parameters: dict[str, Any] | None,
        limit: ResultLimit,
        plan: ExpansionPlan | None = None,
    ) -> tuple[list[dict[str, Any]], list[ColumnInfo], bool]:
        """Execute query via the connector's database-agnostic interface.

        Uses connector.execute() which returns a unified QueryResult
        regardless of database type (PostgreSQL, MySQL, MSSQL, etc.).
        """
        if plan is None or plan.noop:
            # The caller's own SQL, unchanged: held read-only by the database
            # where the connector can (PostgreSQL, MySQL). A query that uses a
            # virtual object runs as before - a stored procedure or function
            # behind one may legitimately write (temp tables, its own logs).
            result = await connector.execute_read_only(
                connection, query, parameters, limit=limit
            )
        else:
            result = await execute_plan(
                connector, connection, plan,
                original_sql=query, parameters=parameters, limit=limit,
            )

        columns = [
            ColumnInfo(name=name, data_type=dtype)
            for name, dtype in zip(result.columns, result.column_types)
        ]

        # Convert tuples to dicts, in place so both are never held at once
        rows = result.rows
        for i, row in enumerate(rows):
            rows[i] = dict(zip(result.columns, row))

        return rows, columns, result.truncated

    async def close(self) -> None:
        """Close all connections."""
        sources, self._sources = list(self._sources.values()), {}
        await asyncio.gather(*self._retiring, return_exceptions=True)
        for connector in sources:
            try:
                await connector.close_pool()
            except Exception as e:
                logger.warning("connection_close_error", error=str(e))
