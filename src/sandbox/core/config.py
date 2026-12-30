"""
Sandbox Configuration Management

Centralized configuration using Pydantic Settings with support for:
- Environment variables
- YAML configuration files
- Default values
- Validation
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# Default path for persisted connections file
CONNECTIONS_FILE_PATH = Path("/app/data/connections.json")


class ExecutionMode(str, Enum):
    """Sandbox execution mode."""
    CLOUD = "cloud"
    HYBRID = "hybrid"
    AIRGAPPED = "airgapped"


class DatabaseType(str, Enum):
    """Supported database types."""
    POSTGRESQL = "postgresql"
    MYSQL = "mysql"
    SNOWFLAKE = "snowflake"
    BIGQUERY = "bigquery"
    DATABRICKS = "databricks"
    MSSQL = "mssql"
    ORACLE = "oracle"
    REDSHIFT = "redshift"
    CLICKHOUSE = "clickhouse"
    SAPHANA = "saphana"
    MARIADB = "mariadb"
    SINGLESTORE = "singlestore"
    COCKROACHDB = "cockroachdb"
    AZURESYNAPSE = "azuresynapse"
    TERADATA = "teradata"
    ATHENA = "athena"
    TRINO = "trino"
    PRESTO = "presto"
    STARBURST = "starburst"
    DREMIO = "dremio"
    DENODO = "denodo"


# Aliases for db_type strings that arrive from other services / older persisted rows.
# File and sheet uploads (csv/excel/google sheets) are materialized into the sandbox
# Postgres, so they connect as plain postgresql.
_DB_TYPE_ALIASES = {
    "postgres": "postgresql", "pg": "postgresql",
    "mssql_server": "mssql", "sqlserver": "mssql",
    "sap_hana": "saphana", "hana": "saphana",
    "azure_synapse": "azuresynapse", "synapse": "azuresynapse",
    "cockroach": "cockroachdb", "memsql": "singlestore",
    "csv": "postgresql", "excel": "postgresql", "xlsx": "postgresql", "xls": "postgresql",
    "sheet": "postgresql", "google_sheet": "postgresql", "gsheet": "postgresql",
}


def normalize_db_type(db_type: str) -> str:
    """Normalize a raw db_type string to a canonical DatabaseType value."""
    key = (db_type or "").lower()
    return _DB_TYPE_ALIASES.get(key, key)


class LogLevel(str, Enum):
    """Log levels."""
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class DatabaseConnectionConfig(BaseModel):
    """Configuration for a single database connection."""

    id: str = Field(..., description="Unique connection identifier")
    name: str = Field(..., description="Human-readable connection name")
    db_type: DatabaseType = Field(..., description="Database type")
    host: str = Field(..., description="Database host")
    port: int = Field(0, description="Database port (0 for file-based sources)")
    database: str = Field(..., description="Database name")
    username: str = Field(..., description="Database username")
    password: SecretStr = Field(..., description="Database password")
    schema_name: str | None = Field(None, description="Default schema")
    ssl_enabled: bool = Field(False, description="Enable SSL/TLS (opt-in; internal Docker Postgres runs ssl=off and rejects upgrades)")
    ssl_mode: str | None = Field(None, description="SSL mode (disable, allow, prefer, require, verify-ca, verify-full); unset = decided by ssl_enabled")
    ssl_ca_cert: str | None = Field(None, description="CA certificate for the verifying SSL modes: PEM text, or a path to a PEM file")
    connection_timeout: int = Field(30, description="Connection timeout in seconds")
    query_timeout: int = Field(300, description="Query timeout in seconds")
    max_pool_size: int = Field(10, description="Maximum connection pool size")
    extra_params: dict[str, Any] = Field(default_factory=dict, description="Extra connection parameters")
    created_at: str | None = Field(None, description="ISO timestamp when created")
    updated_at: str | None = Field(None, description="ISO timestamp when last updated")
    selected_tables: dict[str, Any] | None = Field(None, description="Selected tables/columns for sync: {full_name: {selected: bool, columns: [str]}}")

    @field_validator("port")
    @classmethod
    def validate_port(cls, v: int) -> int:
        if v == 0:
            return v  # Allow 0 for file-based data sources
        if not 1 <= v <= 65535:
            raise ValueError("Port must be between 1 and 65535")
        return v


class ResourceLimitsConfig(BaseModel):
    """Resource limits for execution."""

    max_memory_mb: int = Field(512, description="Maximum memory in MB", ge=64, le=8192)
    max_cpu_seconds: int = Field(60, description="Maximum CPU time in seconds", ge=1, le=3600)
    max_output_size_kb: int = Field(1024, description="Maximum output size in KB", ge=1, le=102400)
    max_rows: int = Field(100000, description="Maximum rows to return", ge=1, le=10000000)
    max_concurrent_queries: int = Field(10, description="Maximum concurrent queries", ge=1, le=100)
    query_timeout_seconds: int = Field(300, description="Query timeout in seconds", ge=1, le=3600)
    python_timeout_seconds: int = Field(60, description="Python execution timeout", ge=1, le=600)


class SecurityConfig(BaseModel):
    """Security configuration."""

    # Python sandbox settings
    allowed_python_imports: list[str] = Field(
        default_factory=lambda: [
            "json", "math", "datetime", "re", "collections", "itertools", "functools",
            "statistics", "decimal", "fractions", "random", "string", "textwrap",
            "warnings",
            "pandas", "numpy", "scipy", "sklearn", "statsmodels", "plotly",
        ],
        description="Allowed Python imports"
    )
    banned_python_patterns: list[str] = Field(
        default_factory=lambda: [
            "exec(", "eval(", "compile(", "__import__", "importlib",
            "open(", "file(", "os.", "sys.", "subprocess", "socket",
            "requests", "urllib", "httpx", "aiohttp",
            "pickle", "marshal", "shelve",
            "ctypes", "cffi", "multiprocessing", "threading",
            "globals(", "locals(", "vars(",
            "getattr(", "setattr(", "delattr(",
            "__builtins__", "__class__", "__bases__", "__subclasses__",
            "__code__", "__globals__", "__dict__",
        ],
        description="Banned Python patterns"
    )

    # SQL security
    allowed_sql_statements: list[str] = Field(
        default_factory=lambda: ["SELECT", "WITH"],
        description="Allowed SQL statement types"
    )
    banned_sql_patterns: list[str] = Field(
        default_factory=lambda: [
            "DROP", "DELETE", "TRUNCATE", "UPDATE", "INSERT", "ALTER", "CREATE",
            "GRANT", "REVOKE", "EXECUTE", "EXEC", "xp_", "sp_",
            "--", "/*", "*/", ";--",
        ],
        description="Banned SQL patterns"
    )

    # Data masking.
    #
    # Patterns match on WORD BOUNDARIES, not bare substrings — `*` spans whole
    # name segments (split on _ - or case changes), never mid-word. A bare
    # "*key*" matched `key1`, `key2`, `monkey_id` and any other column with the
    # letters "key" in it; "*pin*" matched `spinner` and `pinned`. Analytical
    # queries that alias label columns as key1/key2 came back as "R*****e"
    # instead of "Revenue" — unreadable output that looked like a query bug.
    # Genuine secrets (api_key, secret_key, user_password) still match, because
    # in those the term IS its own segment.
    sensitive_column_patterns: list[str] = Field(
        default_factory=lambda: [
            "*password*", "*secret*", "*token*", "*key*", "*credential*",
            "*ssn*", "*social_security*", "*credit_card*", "*card_number*",
            "*cvv*", "*pin*", "*account_number*",
        ],
        description="Patterns for sensitive columns to mask (segment-aware)"
    )
    # Off unless an install turns it on (security.mask_sensitive_data in its
    # YAML, or SANDBOX_SECURITY__MASK_SENSITIVE_DATA). The masking decides by
    # the NAME of each result column, and a query names its own result
    # columns: `SELECT password AS p` comes back in clear, `SELECT label AS
    # key` comes back masked. Until it follows the source column a value is
    # read from, it protects nothing and garbles ordinary results, so it is
    # not the default. What a person may read is enforced before the query
    # runs (table, column and row permissions in the calling app).
    mask_sensitive_data: bool = Field(
        False,
        description="Mask result values by result-column name (off by default; see the note above)",
    )

    # Network security
    enable_network_isolation: bool = Field(True, description="Isolate sandbox from network")
    allowed_outbound_hosts: list[str] = Field(
        default_factory=list,
        description="Allowed outbound hosts (if network not isolated)"
    )
    allow_local_destinations: bool = Field(
        False,
        description=(
            "Let a connection point at this machine or at a network the sandbox itself is "
            "attached to (see connectors/host_policy.py). Only for a sandbox that runs "
            "next to the one database it serves, e.g. on a developer machine."
        ),
    )


class DataSharingConfig(BaseModel):
    """Configuration for data sharing with Core Platform."""

    max_rows_to_platform: int = Field(
        1000, description="Maximum rows to send to platform", ge=0, le=100000
    )
    force_aggregation_threshold: int = Field(
        100, description="Force aggregation if more than N rows", ge=0
    )
    allow_raw_data: bool = Field(
        False, description="Allow sending raw data (vs only aggregated)"
    )
    visualization_mode: str = Field(
        "spec_only", description="Visualization mode: spec_only or with_data"
    )
    max_visualization_data_points: int = Field(
        10000, description="Maximum data points in visualization", ge=100, le=1000000
    )


class PlatformConnectionConfig(BaseModel):
    """Configuration for connecting to Core Platform."""

    platform_url: str = Field(
        "https://api.meridyen.ai",
        description="Core Platform API URL"
    )
    registration_token: SecretStr | None = Field(
        None, description="Registration token for sandbox"
    )
    space_id: str | None = Field(None, description="Space ID")
    sandbox_id: str | None = Field(None, description="Sandbox ID (auto-generated if not set)")
    heartbeat_interval_seconds: int = Field(30, description="Heartbeat interval", ge=10, le=300)
    reconnect_max_attempts: int = Field(5, description="Max reconnection attempts", ge=1, le=20)
    reconnect_backoff_seconds: int = Field(5, description="Reconnection backoff", ge=1, le=60)

    # mTLS settings
    mtls_enabled: bool = Field(True, description="Enable mTLS")
    client_cert_path: str | None = Field(None, description="Client certificate path")
    client_key_path: str | None = Field(None, description="Client key path")
    ca_cert_path: str | None = Field(None, description="CA certificate path")


class AuthenticationConfig(BaseModel):
    """Configuration for sandbox authentication."""

    # Provider selection
    provider: str = Field(
        "static",
        description="Auth provider: 'static' (local keys), 'remote' (HTTP endpoint), 'noop' (dev only)",
    )
    enable_api_key_auth: bool = Field(True, description="Enable API key authentication")
    allow_jwt_auth: bool = Field(True, description="Allow JWT authentication (platform communication)")

    # Static provider settings
    static_keys: list[dict[str, Any]] = Field(
        default_factory=list,
        description="API keys for the 'static' provider",
    )

    # Remote provider settings
    remote_url: str = Field(
        "http://localhost:8000/api/v1/sandbox/validate-key",
        description="URL of the remote key validation endpoint",
    )
    remote_timeout: float = Field(
        5.0, description="Remote auth request timeout in seconds", ge=1.0, le=30.0
    )
    remote_headers: dict[str, str] = Field(
        default_factory=dict,
        description="Additional headers to send with remote auth requests",
    )


class LocalLLMConfig(BaseModel):
    """Configuration for local LLM (air-gapped mode)."""

    enabled: bool = Field(False, description="Enable local LLM")
    provider: str = Field("ollama", description="LLM provider: ollama, vllm, transformers")
    model_name: str = Field("llama3:8b", description="Model name")
    base_url: str = Field("http://localhost:11434", description="LLM API base URL")
    api_key: SecretStr | None = Field(None, description="API key if required")
    max_tokens: int = Field(4096, description="Maximum tokens", ge=256, le=32768)
    temperature: float = Field(0.1, description="Temperature", ge=0.0, le=2.0)


class ServerConfig(BaseModel):
    """Server configuration."""

    host: str = Field("0.0.0.0", description="Server bind host")
    grpc_port: int = Field(50051, description="gRPC server port")
    rest_port: int = Field(8080, description="REST API port")
    metrics_port: int = Field(9090, description="Prometheus metrics port")
    workers: int = Field(4, description="Number of worker processes", ge=1, le=32)
    max_concurrent_requests: int = Field(100, description="Max concurrent requests", ge=1, le=1000)


class SandboxConfig(BaseSettings):
    """
    Main sandbox configuration.

    Configuration is loaded from:
    1. Environment variables (SANDBOX_ prefix)
    2. .env file
    3. YAML config file (if specified)
    4. Default values
    """

    model_config = SettingsConfigDict(
        env_prefix="SANDBOX_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # Basic settings
    environment: str = Field("development", description="Environment: development, staging, production")
    execution_mode: ExecutionMode = Field(ExecutionMode.HYBRID, description="Execution mode")
    log_level: LogLevel = Field(LogLevel.INFO, description="Log level")
    debug: bool = Field(False, description="Enable debug mode")

    # Sub-configurations
    server: ServerConfig = Field(default_factory=ServerConfig)
    resource_limits: ResourceLimitsConfig = Field(default_factory=ResourceLimitsConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    data_sharing: DataSharingConfig = Field(default_factory=DataSharingConfig)
    authentication: AuthenticationConfig = Field(default_factory=AuthenticationConfig)
    platform: PlatformConnectionConfig = Field(default_factory=PlatformConnectionConfig)
    local_llm: LocalLLMConfig = Field(default_factory=LocalLLMConfig)

    # Database connections (loaded from separate config or env)
    database_connections: list[DatabaseConnectionConfig] = Field(
        default_factory=list,
        description="Database connections"
    )

    handlers_catalog_mark_all_available: bool = Field(
        False,
        description=(
            "When True, GET /api/v1/handlers sets available=true for every handler so the UI can "
            "offer all connection types. Connection tests and queries still enforce installed drivers. "
            "Airgapped execution_mode enables the same behavior automatically (minimal images omit DB extras)."
        ),
    )

    @classmethod
    def from_yaml(cls, config_path: str | Path) -> "SandboxConfig":
        """Load configuration from YAML file."""
        config_path = Path(config_path)
        if not config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(config_path) as f:
            yaml_config = yaml.safe_load(f)

        # Merge with environment variables (env vars take precedence)
        return cls(**yaml_config)

    def get_connection(self, connection_id: str) -> DatabaseConnectionConfig | None:
        """Get database connection by ID."""
        for conn in self.database_connections:
            if conn.id == connection_id:
                return conn
        return None

    def is_production(self) -> bool:
        """Check if running in production."""
        return self.environment == "production"

    def is_airgapped(self) -> bool:
        """Check if running in air-gapped mode."""
        return self.execution_mode == ExecutionMode.AIRGAPPED


@lru_cache
def get_config() -> SandboxConfig:
    """
    Get cached configuration instance.

    Loads configuration from:
    1. SANDBOX_CONFIG_PATH environment variable (YAML file)
    2. Default locations: ./config/sandbox.yaml, /etc/sandbox/config.yaml
    3. Environment variables
    """
    # Check for explicit config path
    config_path = os.environ.get("SANDBOX_CONFIG_PATH")

    config: SandboxConfig
    if config_path and Path(config_path).exists():
        config = SandboxConfig.from_yaml(config_path)
    else:
        # Check default locations
        default_paths = [
            Path("./config/sandbox.yaml"),
            Path("./sandbox.yaml"),
            Path("/etc/sandbox/config.yaml"),
        ]

        config = SandboxConfig()
        for path in default_paths:
            if path.exists():
                config = SandboxConfig.from_yaml(path)
                break

    # Load persisted connections from postgres (with JSON file migration)
    global _stored_connections_loaded
    try:
        add_stored_connections(config, read_stored_connections())
        _stored_connections_loaded = True
    except Exception as e:
        _stored_connections_loaded = False
        logger.error("Failed to load connections from postgres, falling back to JSON: %s", e)
        load_persisted_connections(config)

    return config


# False while the last start could not read the connections out of postgres.
_stored_connections_loaded = False


def stored_connections_loaded() -> bool:
    """Whether the saved connections were read out of postgres."""
    return _stored_connections_loaded


def read_stored_connections() -> list[DatabaseConnectionConfig]:
    """Read every saved connection out of postgres. Raises when postgres does not answer."""
    from sandbox.core.connection_store import init_connection_store, list_connections

    init_connection_store()

    connections: list[DatabaseConnectionConfig] = []
    for row in list_connections():
        # One stored row this build cannot read (a database type it does not
        # know, a missing field) must not cost the sandbox every other connection.
        try:
            conn_data = dict(row)
            conn_data["password"] = SecretStr(conn_data.get("password", ""))
            conn_data["db_type"] = DatabaseType(normalize_db_type(conn_data["db_type"]))
            connections.append(DatabaseConnectionConfig(**conn_data))
        except Exception as row_error:
            logger.error(
                "Skipped stored connection %s (%s): %s",
                row.get("id"), row.get("name"), row_error,
            )
    return connections


def add_stored_connections(config: SandboxConfig, stored: list[DatabaseConnectionConfig]) -> None:
    """Add the saved connections the configuration does not hold yet."""
    known = {c.id for c in config.database_connections}
    config.database_connections.extend(c for c in stored if c.id not in known)
    logger.info("Loaded %d connections from postgres", len(config.database_connections))


async def load_stored_connections_when_ready(first_wait: float = 1.0, longest_wait: float = 10.0) -> None:
    """Keep trying to read the saved connections until postgres answers.

    After a server restart this service can be up before its postgres is. Without
    this it would run with no connections until somebody restarted it.
    """
    global _stored_connections_loaded
    wait = first_wait
    while not _stored_connections_loaded:
        await asyncio.sleep(wait)
        try:
            # Read on a worker thread; add on the event loop, where the routes
            # that create and delete connections change the same list.
            stored = await asyncio.to_thread(read_stored_connections)
        except Exception as e:
            wait = min(wait * 2, longest_wait)
            logger.warning("Saved connections still not readable, next try in %.0f s: %s", wait, e)
            continue
        add_stored_connections(get_config(), stored)
        _stored_connections_loaded = True


def load_persisted_connections(config: SandboxConfig) -> None:
    """Load persisted connections from file into the config."""
    connections_file = CONNECTIONS_FILE_PATH
    if not connections_file.exists():
        return

    try:
        with open(connections_file) as f:
            data = json.load(f)

        for conn_data in data.get("connections", []):
            # Convert password string back to SecretStr
            conn_data["password"] = SecretStr(conn_data.get("password", ""))
            # Convert db_type string to enum
            conn_data["db_type"] = DatabaseType(normalize_db_type(conn_data["db_type"]))
            conn = DatabaseConnectionConfig(**conn_data)
            # Avoid duplicates (by id)
            if not any(c.id == conn.id for c in config.database_connections):
                config.database_connections.append(conn)

        logger.info("Loaded %d persisted connections from %s", len(data.get("connections", [])), connections_file)
    except Exception as e:
        logger.error("Failed to load persisted connections: %s", e)


def save_persisted_connections(config: SandboxConfig) -> None:
    """Save current connections to file for persistence across restarts."""
    connections_file = CONNECTIONS_FILE_PATH

    try:
        connections_file.parent.mkdir(parents=True, exist_ok=True)

        connections = []
        for conn in config.database_connections:
            connections.append({
                "id": conn.id,
                "name": conn.name,
                "db_type": conn.db_type.value,
                "host": conn.host,
                "port": conn.port,
                "database": conn.database,
                "username": conn.username,
                "password": conn.password.get_secret_value(),
                "schema_name": conn.schema_name,
                "ssl_enabled": conn.ssl_enabled,
                "ssl_mode": conn.ssl_mode,
                "ssl_ca_cert": conn.ssl_ca_cert,
                "connection_timeout": conn.connection_timeout,
                "query_timeout": conn.query_timeout,
                "max_pool_size": conn.max_pool_size,
                "extra_params": conn.extra_params,
                "created_at": conn.created_at,
                "updated_at": conn.updated_at,
                "selected_tables": conn.selected_tables,
            })

        data = {"connections": connections}
        with open(connections_file, "w") as f:
            json.dump(data, f, indent=2)

        logger.info("Saved %d connections to %s", len(connections), connections_file)
    except Exception as e:
        logger.error("Failed to save persisted connections: %s", e)


def reset_config() -> None:
    """Reset cached configuration (useful for testing)."""
    get_config.cache_clear()
