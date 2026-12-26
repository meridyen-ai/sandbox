"""
Database handler catalogue: what GET /api/v1/handlers lists.

Each class describes one database type: its title, its connection form and whether its driver is installed.
Testing, reading and querying a connection happens in its connector (sandbox/connectors), not here.

Supported data sources:
- Cloud Data Platforms: Snowflake, Databricks, Amazon Redshift, Google BigQuery, Azure Synapse
- Query Engines: Amazon Athena, Dremio, Presto, Starburst, Trino
- Databases: PostgreSQL, MySQL, SQL Server, Oracle, SAP HANA, SingleStore, Teradata,
             MariaDB, CockroachDB, ClickHouse
- File Sources: CSV File, Google Sheets
- Other Sources: Looker, Denodo
"""

from typing import Dict, Any, List, Optional
from dataclasses import dataclass
from abc import ABC, abstractmethod


@dataclass
class ConnectionArg:
    """Definition of a connection argument."""
    name: str
    type: str  # 'string', 'integer', 'boolean', 'password', 'text', 'select'
    label: str
    description: str
    required: bool = True
    secret: bool = False
    default: Any = None
    options: List[Dict[str, str]] = None  # For 'select' type: [{"value": "x", "label": "X"}]
    depends_on: Dict[str, Any] = None  # Conditional visibility: {"field": "auth_type", "values": ["password"]}

    def to_dict(self) -> Dict[str, Any]:
        result = {
            "name": self.name,
            "type": self.type,
            "label": self.label,
            "description": self.description,
            "required": self.required,
            "secret": self.secret,
            "default": self.default,
        }
        if self.options:
            result["options"] = self.options
        if self.depends_on:
            result["depends_on"] = self.depends_on
        return result


@dataclass
class HandlerInfo:
    """Information about a database handler."""
    name: str
    type: str  # 'database', 'datawarehouse'
    title: str
    description: str
    icon: Optional[str] = None
    connection_args: List[ConnectionArg] = None
    available: bool = True
    # False for a type this sandbox has no connector code for: it can never
    # connect, whatever is installed. (available=False with supported=True is a
    # known type whose driver is missing.)
    supported: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "supported": self.supported,
            "name": self.name,
            "type": self.type,
            "title": self.title,
            "description": self.description,
            "icon": self.icon,
            "available": self.available,
            "connection_args": [arg.to_dict() for arg in (self.connection_args or [])],
        }


class BaseDBHandler(ABC):
    """What the catalogue says about one database type."""

    name: str = ""
    type: str = "database"
    title: str = ""
    description: str = ""
    icon: str = ""
    connection_args: List[ConnectionArg] = []

    @classmethod
    def get_info(cls) -> HandlerInfo:
        """Get handler information."""
        # File sources are loaded by the upload routes, so the handler's own
        # driver check decides. Every other type is tested, stored and queried
        # through its connector: it is offered when the sandbox has one and
        # its driver is installed, and listed as unsupported when it has none.
        available = cls.is_available()
        supported = True
        if cls.type != "file":
            from sandbox.connectors.factory import has_connector, is_supported

            available = has_connector(cls.name)
            supported = is_supported(cls.name)
        return HandlerInfo(
            name=cls.name,
            type=cls.type,
            title=cls.title,
            description=cls.description,
            icon=cls.icon,
            connection_args=cls.connection_args,
            available=available,
            supported=supported,
        )

    @classmethod
    @abstractmethod
    def is_available(cls) -> bool:
        """Check if the required driver is installed."""
        pass


def _ssl_args(modes: tuple, default: str) -> List[ConnectionArg]:
    """The SSL Mode choice and the CA certificate box that goes with it.

    Only modes the engine's connector really applies are offered; the CA box
    shows for the modes that verify the server certificate.
    """
    return [
        ConnectionArg(
            "ssl_mode", "select", "SSL Mode", "SSL connection mode", required=False,
            default=default, options=[{"value": m, "label": m} for m in modes],
        ),
        ConnectionArg(
            "ssl_ca_cert", "text", "CA Certificate",
            "Paste the CA certificate (PEM). Leave empty to trust the public certificate authorities.",
            required=False, depends_on={"field": "ssl_mode", "values": ["verify-ca", "verify-full"]},
        ),
    ]


# sslmode values as PostgreSQL defines them.
_LIBPQ_SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
# MySQL has no "allow"; the rest map to DISABLED, PREFERRED, REQUIRED, VERIFY_CA, VERIFY_IDENTITY.
_MYSQL_SSL_MODES = ("disable", "prefer", "require", "verify-ca", "verify-full")


class PostgresHandler(BaseDBHandler):
    """PostgreSQL database handler."""

    name = "postgres"
    type = "database"
    title = "PostgreSQL"
    description = "Open-source relational database"
    icon = "postgres"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Database server hostname", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 5432)", required=False, default=5432),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        ConnectionArg("username", "string", "Username", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=True, secret=True),
        *_ssl_args(_LIBPQ_SSL_MODES, "prefer"),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import psycopg2
            return True
        except ImportError:
            return False


class MySQLHandler(BaseDBHandler):
    """MySQL database handler."""

    name = "mysql"
    type = "database"
    title = "MySQL"
    description = "Popular open-source relational database"
    icon = "mysql"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Database server hostname", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 3306)", required=False, default=3306),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        ConnectionArg("username", "string", "Username", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=True, secret=True),
        *_ssl_args(_MYSQL_SSL_MODES, "prefer"),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import mysql.connector
            return True
        except ImportError:
            return False


class SQLServerHandler(BaseDBHandler):
    """Microsoft SQL Server handler."""

    name = "sqlserver"
    type = "database"
    title = "SQL Server"
    description = "Microsoft SQL Server database"
    icon = "sqlserver"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Database server hostname", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 1433)", required=False, default=1433),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        ConnectionArg("username", "string", "Username", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=True, secret=True),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import pymssql
            return True
        except ImportError:
            try:
                import pyodbc
                return True
            except ImportError:
                return False


class SnowflakeHandler(BaseDBHandler):
    """Snowflake data warehouse handler."""

    name = "snowflake"
    type = "datawarehouse"
    title = "Snowflake"
    description = "Cloud data warehouse"
    icon = "snowflake"
    connection_args = [
        ConnectionArg("account", "string", "Account name or your Snowflake URL", "Snowflake account identifier (e.g., xy12345.us-east-1 or https://xy12345.snowflakecomputing.com)", required=True),
        ConnectionArg("auth_type", "select", "Authentication type", "Select authentication method", required=True, default="password", options=[
            {"value": "password", "label": "Personal Access Token"},
            {"value": "key_pair", "label": "Key Pair"},
            {"value": "service_account", "label": "Service Account"},
            {"value": "external_oauth", "label": "External OAuth"},
            {"value": "external_oauth_pkce", "label": "External OAuth with PKCE"},
            {"value": "oauth_client_credentials", "label": "OAuth Client Credentials"},
        ]),
        # Personal Access Token / Password auth fields
        ConnectionArg("user", "string", "User", "Snowflake username", required=True, depends_on={"field": "auth_type", "values": ["password", "key_pair"]}),
        ConnectionArg("password", "password", "Password", "Snowflake password or personal access token", required=True, secret=True, depends_on={"field": "auth_type", "values": ["password"]}),
        # Key Pair auth fields
        ConnectionArg("private_key", "text", "Private Key", "RSA private key (PEM format)", required=True, secret=True, depends_on={"field": "auth_type", "values": ["key_pair"]}),
        ConnectionArg("private_key_passphrase", "password", "Private Key Passphrase", "Passphrase for encrypted private key (optional)", required=False, secret=True, depends_on={"field": "auth_type", "values": ["key_pair"]}),
        # OAuth fields
        ConnectionArg("oauth_token", "password", "OAuth Token", "OAuth access token", required=True, secret=True, depends_on={"field": "auth_type", "values": ["external_oauth", "external_oauth_pkce", "oauth_client_credentials"]}),
        # Common fields
        ConnectionArg("role", "string", "Role", "User role (optional)", required=False),
        ConnectionArg("warehouse", "string", "Warehouse", "Compute warehouse name", required=True),
        ConnectionArg("database", "string", "Database", "Database name (optional)", required=False),
        ConnectionArg("schema", "string", "Schema", "Schema name (default: PUBLIC)", required=False, default="PUBLIC"),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import snowflake.connector
            return True
        except ImportError:
            return False


class BigQueryHandler(BaseDBHandler):
    """Google BigQuery handler."""

    name = "bigquery"
    type = "datawarehouse"
    title = "Google BigQuery"
    description = "Google Cloud data warehouse"
    icon = "bigquery"
    connection_args = [
        ConnectionArg("project_id", "string", "Billing Project Id", "Google Cloud billing project ID", required=True),
        ConnectionArg("additional_projects", "string", "Additional Projects (Optional)", "Comma-separated list of additional project IDs", required=False),
        ConnectionArg("credentials_json", "text", "Service account", "Service account credentials JSON", required=True, secret=True),
        ConnectionArg("dataset", "string", "Default Dataset", "Default dataset name (optional)", required=False),
        ConnectionArg("location", "string", "Location", "BigQuery location (e.g., US, EU)", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            from google.cloud import bigquery
            return True
        except ImportError:
            return False


class RedshiftHandler(BaseDBHandler):
    """Amazon Redshift handler."""

    name = "redshift"
    type = "datawarehouse"
    title = "Amazon Redshift"
    description = "AWS data warehouse"
    icon = "redshift"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Redshift cluster endpoint (e.g., my-cluster.xxxxx.region.redshift.amazonaws.com)", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 5439)", required=False, default=5439),
        ConnectionArg("user", "string", "User", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=True, secret=True),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        *_ssl_args(_LIBPQ_SSL_MODES, "require"),
    ]

    @classmethod
    def is_available(cls) -> bool:
        # Redshift uses psycopg2 or redshift_connector
        try:
            import psycopg2
            return True
        except ImportError:
            try:
                import redshift_connector
                return True
            except ImportError:
                return False


class DatabricksHandler(BaseDBHandler):
    """Databricks handler using databricks-sql-connector."""

    name = "databricks"
    type = "datawarehouse"
    title = "Databricks"
    description = "Unified analytics platform"
    icon = "databricks"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The server hostname for the cluster or SQL warehouse (e.g., adb-xxx.azuredatabricks.net)", required=True),
        ConnectionArg("auth_type", "select", "Authentication type", "Select authentication method", required=True, default="personal_access_token", options=[
            {"value": "personal_access_token", "label": "Personal Access Token"},
            {"value": "service_account", "label": "Service Account"},
        ]),
        ConnectionArg("http_path", "string", "HTTP Path", "The HTTP path of the cluster or SQL warehouse (e.g., /sql/1.0/warehouses/xxx)", required=True),
        # Personal Access Token auth
        ConnectionArg("access_token", "password", "Personal Access Token", "Databricks personal access token", required=True, secret=True, depends_on={"field": "auth_type", "values": ["personal_access_token"]}),
        # Service Account auth
        ConnectionArg("client_id", "string", "Client ID", "Service principal client ID", required=True, depends_on={"field": "auth_type", "values": ["service_account"]}),
        ConnectionArg("client_secret", "password", "Client Secret", "Service principal client secret", required=True, secret=True, depends_on={"field": "auth_type", "values": ["service_account"]}),
        # Common optional fields
        ConnectionArg("catalog", "string", "Catalog", "Catalog to use for the connection (optional)", required=False),
        ConnectionArg("schema", "string", "Schema", "Schema (database) to use for the connection (optional)", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            from databricks import sql
            return True
        except ImportError:
            return False


class OracleHandler(BaseDBHandler):
    """Oracle database handler using oracledb."""

    name = "oracle"
    type = "database"
    title = "Oracle"
    description = "Oracle Database"
    icon = "oracle"
    connection_args = [
        # The fields every connection is created with (connectors/oracle.py):
        # the service name goes in "database".
        ConnectionArg("host", "string", "Host", "The hostname or IP address of the Oracle server", required=True),
        ConnectionArg("port", "integer", "Port", "The listener port (default: 1521)", required=False, default=1521),
        ConnectionArg("database", "string", "Service name", "The service name of the database (e.g. ORCLPDB1)", required=True),
        ConnectionArg("username", "string", "Username", "The username for the Oracle database", required=True),
        ConnectionArg("password", "password", "Password", "The password for the Oracle database", required=True, secret=True),
        ConnectionArg("schema_name", "string", "Schema", "The schema to read (default: the user's own)", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import oracledb
            return True
        except ImportError:
            return False


class SAPHANAHandler(BaseDBHandler):
    """SAP HANA database handler using hdbcli."""

    name = "saphana"
    type = "database"
    title = "SAP HANA"
    description = "SAP HANA in-memory database"
    icon = "saphana"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The hostname, IP address, or URL of the SAP HANA database", required=True),
        ConnectionArg("port", "integer", "Port", "The port number for connecting to SAP HANA", required=True),
        ConnectionArg("user", "string", "Username", "The username for the SAP HANA database", required=True),
        ConnectionArg("password", "password", "Password", "The password for the SAP HANA database", required=True, secret=True),
        ConnectionArg("database", "string", "Database", "The name of the database to connect to", required=False),
        ConnectionArg("schema", "string", "Schema", "The database schema to use", required=False),
        ConnectionArg("encrypt", "boolean", "Encrypt", "Encrypt the link to the database. The server certificate is not verified.", required=False, default=True),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            from hdbcli import dbapi
            return True
        except ImportError:
            return False


class AthenaHandler(BaseDBHandler):
    """Amazon Athena handler using boto3."""

    name = "athena"
    type = "queryengine"
    title = "Amazon Athena"
    description = "AWS serverless query service"
    icon = "athena"
    connection_args = [
        ConnectionArg("region_name", "string", "Region", "The AWS region where the Athena tables are created", required=True),
        ConnectionArg("aws_access_key_id", "string", "Access key", "The access key for the AWS account", required=True),
        ConnectionArg("aws_secret_access_key", "password", "Secret key", "The secret key for the AWS account", required=True, secret=True),
        ConnectionArg("results_output_location", "string", "S3 output location", "S3 location for query results (s3://bucket-path/)", required=True),
        ConnectionArg("database", "string", "Datasource (Optional)", "The name of the Athena database/datasource", required=False),
        ConnectionArg("endpoint_vpc", "string", "Endpoint VPC (Optional)", "VPC endpoint for Athena", required=False),
        ConnectionArg("workgroup", "string", "Workgroup", "The Athena Workgroup (optional)", required=False),
        ConnectionArg("catalog", "string", "Catalog", "The AWS Data Catalog (default: AwsDataCatalog)", required=False, default="AwsDataCatalog"),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import boto3
            return True
        except ImportError:
            return False


class TrinoHandler(BaseDBHandler):
    """Trino (formerly Presto SQL) handler."""

    name = "trino"
    type = "queryengine"
    title = "Trino"
    description = "Distributed SQL query engine"
    icon = "trino"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The hostname or IP address of the Trino server", required=True),
        ConnectionArg("port", "integer", "Port", "The port number for Trino (default: 8080)", required=False, default=8080),
        ConnectionArg("user", "string", "Username", "The username for authentication", required=True),
        ConnectionArg("password", "password", "Password", "The password for authentication", required=False, secret=True),
        ConnectionArg("catalog", "string", "Catalog", "The Trino catalog to use", required=True),
        ConnectionArg("schema", "string", "Schema", "The Trino schema to use", required=False),
        ConnectionArg("http_scheme", "string", "HTTP Scheme", "HTTP scheme (http or https)", required=False, default="http"),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            from trino.dbapi import connect
            return True
        except ImportError:
            return False


class PrestoHandler(BaseDBHandler):
    """Presto handler (uses same driver as Trino)."""

    name = "presto"
    type = "queryengine"
    title = "Presto"
    description = "Distributed SQL query engine"
    icon = "presto"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The hostname or IP address of the Presto server", required=True),
        ConnectionArg("port", "integer", "Port", "The port number for Presto (default: 8080)", required=False, default=8080),
        ConnectionArg("user", "string", "Username", "The username for authentication", required=True),
        ConnectionArg("password", "password", "Password", "The password for authentication", required=False, secret=True),
        ConnectionArg("catalog", "string", "Catalog", "The Presto catalog to use", required=True),
        ConnectionArg("schema", "string", "Schema", "The Presto schema to use", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            from pyhive import presto
            return True
        except ImportError:
            try:
                from trino.dbapi import connect
                return True
            except ImportError:
                return False


class DremioHandler(BaseDBHandler):
    """Dremio handler using Arrow Flight or REST API."""

    name = "dremio"
    type = "queryengine"
    title = "Dremio"
    description = "Data lake engine"
    icon = "dremio"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The hostname or IP address of the Dremio server", required=True),
        ConnectionArg("port", "integer", "Port", "The port that Dremio is running on (default: 9047)", required=False, default=9047),
        ConnectionArg("username", "string", "Username", "The username for Dremio", required=True),
        ConnectionArg("password", "password", "Password", "The password for Dremio", required=True, secret=True),
        ConnectionArg("schema", "string", "Schema", "The space, source or folder whose tables to use (e.g., Sales or lake.sales)", required=True),
        ConnectionArg("ssl", "boolean", "Use SSL", "Use HTTPS for connection", required=False, default=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import requests
            return True
        except ImportError:
            return False


class TeradataHandler(BaseDBHandler):
    """Teradata database handler using teradatasql."""

    name = "teradata"
    type = "database"
    title = "Teradata"
    description = "Teradata database"
    icon = "teradata"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The hostname or IP address of the Teradata server", required=True),
        ConnectionArg("user", "string", "Username", "The username for Teradata", required=True),
        ConnectionArg("password", "password", "Password", "The password for Teradata", required=True, secret=True),
        ConnectionArg("database", "string", "Database", "The name of the database to connect to", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import teradatasql
            return True
        except ImportError:
            return False


class SingleStoreHandler(BaseDBHandler):
    """SingleStore (formerly MemSQL) handler - uses MySQL protocol."""

    name = "singlestore"
    type = "database"
    title = "SingleStore"
    description = "SingleStore distributed database"
    icon = "singlestore"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Database server hostname", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 3306)", required=False, default=3306),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        ConnectionArg("user", "string", "Username", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=True, secret=True),
        ConnectionArg("ssl", "boolean", "Use SSL", "Enable SSL connection", required=False, default=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import mysql.connector
            return True
        except ImportError:
            return False


class AzureSynapseHandler(BaseDBHandler):
    """Azure Synapse Analytics handler - uses SQL Server protocol."""

    name = "azuresynapse"
    type = "datawarehouse"
    title = "Azure Synapse"
    description = "Azure Synapse Analytics"
    icon = "azuresynapse"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Azure Synapse server name (e.g., yourserver.sql.azuresynapse.net)", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 1433)", required=False, default=1433),
        ConnectionArg("user", "string", "User", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=True, secret=True),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        ConnectionArg("encrypt", "boolean", "Encrypt", "Enable encryption (default: True)", required=False, default=True),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import pyodbc
            return True
        except ImportError:
            try:
                import pymssql
                return True
            except ImportError:
                return False


class StarburstHandler(BaseDBHandler):
    """Starburst handler - Trino-compatible."""

    name = "starburst"
    type = "queryengine"
    title = "Starburst"
    description = "Starburst Enterprise/Galaxy"
    icon = "starburst"
    connection_args = [
        ConnectionArg("host", "string", "Host", "The hostname of the Starburst cluster", required=True),
        ConnectionArg("port", "integer", "Port", "The port number (default: 443)", required=False, default=443),
        ConnectionArg("user", "string", "Username", "The username for authentication", required=True),
        ConnectionArg("password", "password", "Password", "The password for authentication", required=True, secret=True),
        ConnectionArg("catalog", "string", "Catalog", "The catalog to use", required=True),
        ConnectionArg("schema", "string", "Schema", "The schema to use", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        return TrinoHandler.is_available()


class MariaDBHandler(BaseDBHandler):
    """MariaDB handler - MySQL compatible."""

    name = "mariadb"
    type = "database"
    title = "MariaDB"
    description = "MariaDB database"
    icon = "mariadb"
    connection_args = MySQLHandler.connection_args

    @classmethod
    def is_available(cls) -> bool:
        return MySQLHandler.is_available()


class CockroachDBHandler(BaseDBHandler):
    """CockroachDB handler - PostgreSQL compatible."""

    name = "cockroachdb"
    type = "database"
    title = "CockroachDB"
    description = "CockroachDB distributed database"
    icon = "cockroachdb"
    connection_args = PostgresHandler.connection_args

    @classmethod
    def is_available(cls) -> bool:
        return PostgresHandler.is_available()


class ClickHouseHandler(BaseDBHandler):
    """ClickHouse handler."""

    name = "clickhouse"
    type = "database"
    title = "ClickHouse"
    description = "ClickHouse analytics database"
    icon = "clickhouse"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Database server hostname", required=True),
        ConnectionArg("port", "integer", "Port", "Database port (default: 9000)", required=False, default=9000),
        ConnectionArg("database", "string", "Database", "Database name", required=True),
        ConnectionArg("user", "string", "Username", "Database username", required=True),
        ConnectionArg("password", "password", "Password", "Database password", required=False, secret=True),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import clickhouse_driver
            return True
        except ImportError:
            return False


# ============================================================
# FILE-BASED DATA SOURCES
# ============================================================


class CSVFileHandler(BaseDBHandler):
    """CSV File handler using pandas."""

    name = "csv"
    type = "file"
    title = "CSV File"
    description = "Connect to CSV files via URL or file upload"
    icon = "csv"
    connection_args = [
        ConnectionArg("file_url", "string", "File URL", "URL to the CSV file (S3, HTTP, or local path)", required=True),
        ConnectionArg("delimiter", "string", "Delimiter", "Column delimiter (default: comma)", required=False, default=","),
        ConnectionArg("encoding", "string", "Encoding", "File encoding (default: utf-8)", required=False, default="utf-8"),
        ConnectionArg("header_row", "integer", "Header Row", "Row number containing headers (0-indexed, default: 0)", required=False, default=0),
        ConnectionArg("aws_access_key_id", "string", "AWS Access Key ID", "AWS access key for S3 files (optional)", required=False),
        ConnectionArg("aws_secret_access_key", "password", "AWS Secret Access Key", "AWS secret key for S3 files (optional)", required=False, secret=True),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import pandas
            return True
        except ImportError:
            return False


class ExcelFileHandler(BaseDBHandler):
    """Excel file handler (XLSX/XLS) using pandas + openpyxl/xlrd."""

    name = "excel"
    type = "file"
    title = "Excel File"
    description = "Connect to Excel files (.xlsx, .xls) with multi-sheet support"
    icon = "csv"
    connection_args = [
        ConnectionArg("file_url", "string", "File URL", "Path to the Excel file", required=True),
        ConnectionArg("file_type", "string", "File Type", "xlsx or xls", required=False, default="xlsx"),
        ConnectionArg("sheet_name", "string", "Sheet Name", "Name of the sheet to read (default: first sheet)", required=False),
        ConnectionArg("encoding", "string", "Encoding", "File encoding (default: utf-8)", required=False, default="utf-8"),
        ConnectionArg("header_row", "integer", "Header Row", "Row number containing headers (0-indexed, default: 0)", required=False, default=0),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import openpyxl
            return True
        except ImportError:
            return False


class GoogleSheetsHandler(BaseDBHandler):
    """Google Sheets handler using gspread."""

    name = "google_sheets"
    type = "file"
    title = "Google Sheets"
    description = "Connect to Google Sheets spreadsheets"
    icon = "googlesheets"
    connection_args = [
        ConnectionArg("spreadsheet_id", "string", "Spreadsheet ID", "The ID of the Google Sheet (from URL)", required=True),
        ConnectionArg("credentials_json", "text", "Service Account JSON", "Google Cloud service account credentials JSON", required=True, secret=True),
        ConnectionArg("worksheet_name", "string", "Worksheet Name", "Name of the specific worksheet (default: first sheet)", required=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import gspread
            from google.oauth2.service_account import Credentials
            return True
        except ImportError:
            return False


# ============================================================
# OTHER DATA SOURCES
# ============================================================


class LookerHandler(BaseDBHandler):
    """Looker handler using Looker SDK."""

    name = "looker"
    type = "other"
    title = "Looker"
    description = "Connect to Looker for analytics and BI data"
    icon = "looker"
    connection_args = [
        ConnectionArg("base_url", "string", "Looker URL", "Base URL of your Looker instance (e.g., https://company.looker.com)", required=True),
        ConnectionArg("client_id", "string", "Client ID", "API3 Client ID from Looker", required=True),
        ConnectionArg("client_secret", "password", "Client Secret", "API3 Client Secret from Looker", required=True, secret=True),
        ConnectionArg("verify_ssl", "boolean", "Verify SSL", "Verify SSL certificates (default: True)", required=False, default=True),
    ]

    @classmethod
    def is_available(cls) -> bool:
        try:
            import looker_sdk
            return True
        except ImportError:
            # Fallback to requests
            try:
                import requests
                return True
            except ImportError:
                return False


class DenodoHandler(BaseDBHandler):
    """Denodo handler using JDBC/ODBC via pyodbc or jaydebeapi."""

    name = "denodo"
    type = "other"
    title = "Denodo"
    description = "Connect to Denodo data virtualization platform"
    icon = "denodo"
    connection_args = [
        ConnectionArg("host", "string", "Host", "Denodo server hostname", required=True),
        ConnectionArg("port", "integer", "Port", "Denodo ODBC port (default: 9996)", required=False, default=9996),
        ConnectionArg("database", "string", "Database", "Virtual database name", required=True),
        ConnectionArg("username", "string", "Username", "Denodo username", required=True),
        ConnectionArg("password", "password", "Password", "Denodo password", required=True, secret=True),
        ConnectionArg("ssl", "boolean", "Use SSL", "Use SSL connection", required=False, default=False),
    ]

    @classmethod
    def is_available(cls) -> bool:
        # Denodo can work via ODBC or JDBC
        try:
            import pyodbc
            return True
        except ImportError:
            try:
                import jaydebeapi
                return True
            except ImportError:
                return False


# Registry of all available handlers
HANDLERS: Dict[str, type[BaseDBHandler]] = {
    # Databases
    "postgres": PostgresHandler,
    "mysql": MySQLHandler,
    "sqlserver": SQLServerHandler,
    "oracle": OracleHandler,
    "saphana": SAPHANAHandler,
    "teradata": TeradataHandler,
    "singlestore": SingleStoreHandler,
    "mariadb": MariaDBHandler,
    "cockroachdb": CockroachDBHandler,
    "clickhouse": ClickHouseHandler,
    # Cloud Data Platforms / Data Warehouses
    "snowflake": SnowflakeHandler,
    "bigquery": BigQueryHandler,
    "redshift": RedshiftHandler,
    "databricks": DatabricksHandler,
    "azuresynapse": AzureSynapseHandler,
    # Query Engines
    "athena": AthenaHandler,
    "trino": TrinoHandler,
    "presto": PrestoHandler,
    "dremio": DremioHandler,
    "starburst": StarburstHandler,
    # File-based Data Sources
    "csv": CSVFileHandler,
    "excel": ExcelFileHandler,
    "google_sheets": GoogleSheetsHandler,
    # Other Data Sources
    "looker": LookerHandler,
    "denodo": DenodoHandler,
}


class DBHandlerService:
    """The catalogue of database types."""

    @staticmethod
    def get_available_handlers() -> List[HandlerInfo]:
        """Get list of all available database handlers with their metadata."""
        handlers = []
        for handler_class in HANDLERS.values():
            handlers.append(handler_class.get_info())
        return handlers
