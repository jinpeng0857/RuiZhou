"""Central PostgreSQL connection settings for the project."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parents[3]
PROJECT_ENV_PATH = PROJECT_ROOT / ".env"
BUSINESS_DATABASE = "qy_rag"
TEST_DATABASE = "qy_rag_test"
DatabaseName = Literal["qy_rag", "qy_rag_test"]
_database_disabled = False


@dataclass(frozen=True)
class PostgreSQLSettings:
    """One set of PostgreSQL host credentials shared by business and tests."""

    host: str
    port: int
    database: str
    user: str
    password: str


def load_postgres_settings() -> PostgreSQLSettings:
    """Read the repository .env first, then process variables and safe defaults."""
    file_values = dotenv_values(PROJECT_ENV_PATH)

    def value(name: str, default: str | None = None) -> str | None:
        configured = file_values.get(f"QY_RAG_PG_{name}")
        if configured is not None:
            return configured
        return os.environ.get(f"QY_RAG_PG_{name}", default)

    host = (value("HOST", "127.0.0.1") or "").strip()
    raw_port = (value("PORT", "5432") or "").strip()
    database = (value("DB", BUSINESS_DATABASE) or "").strip()
    user = (value("USER", "qy_rag") or "").strip()
    password = value("PASSWORD", "") or ""
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError("QY_RAG_PG_PORT must be an integer") from exc
    if not host or not 1 <= port <= 65535 or not database or not user or not password:
        raise ValueError(
            "PostgreSQL settings are incomplete. Configure QY_RAG_PG_HOST, "
            "QY_RAG_PG_PORT, QY_RAG_PG_DB, QY_RAG_PG_USER, and QY_RAG_PG_PASSWORD "
            f"in {PROJECT_ENV_PATH} or the process environment."
        )
    if database != BUSINESS_DATABASE:
        raise ValueError(f"QY_RAG_PG_DB must be {BUSINESS_DATABASE!r}")
    return PostgreSQLSettings(host, port, database, user, password)


def get_database_url(
    database: DatabaseName | None = None,
    *,
    allow_disabled: bool = True,
) -> str | None:
    """Build a safe libpq connection string, targeting business or test DB only."""
    if allow_disabled and _database_disabled:
        return None
    settings = load_postgres_settings()
    target_database = settings.database if database is None else database
    if target_database not in {BUSINESS_DATABASE, TEST_DATABASE}:
        raise ValueError("Database target must be qy_rag or qy_rag_test")
    try:
        from psycopg.conninfo import make_conninfo
    except ImportError as exc:
        raise RuntimeError("PostgreSQL support requires psycopg") from exc
    return make_conninfo(
        host=settings.host,
        port=settings.port,
        dbname=target_database,
        user=settings.user,
        password=settings.password,
    )


def database_target(database_url: str) -> str:
    """Return a credential-free connection target for diagnostics."""
    from psycopg.conninfo import conninfo_to_dict

    options = conninfo_to_dict(database_url)
    host = options.get("host", "localhost")
    port = options.get("port", "5432")
    database = options.get("dbname", "")
    user = options.get("user", "")
    return f"host={host} port={port} database={database} user={user}"
