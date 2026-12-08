"""Create the isolated PostgreSQL integration-test database when absent."""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from psycopg import connect, sql
from psycopg.errors import DuplicateDatabase, InsufficientPrivilege

from qy_rag.storage.database_config import (
    BUSINESS_DATABASE,
    TEST_DATABASE,
    database_target,
    get_database_url,
    load_postgres_settings,
)


def main() -> int:
    """Create qy_rag_test without changing the business database."""
    try:
        database_url = get_database_url(BUSINESS_DATABASE, allow_disabled=False)
        settings = load_postgres_settings()
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: PostgreSQL configuration is invalid ({type(exc).__name__}).")
        return 1
    assert database_url is not None
    try:
        with connect(database_url, autocommit=True, connect_timeout=5) as connection:
            exists = connection.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DATABASE,)
            ).fetchone()
            if exists:
                print(f"PostgreSQL test database {TEST_DATABASE} already exists.")
                return 0
            try:
                connection.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(
                        sql.Identifier(TEST_DATABASE), sql.Identifier(settings.user)
                    )
                )
            except DuplicateDatabase:
                pass
    except InsufficientPrivilege:
        print(
            f"ERROR: the configured PostgreSQL role cannot create {TEST_DATABASE}. "
            "Run `docker compose exec postgres createdb -U qy_rag qy_rag_test` "
            "with an authorized container role."
        )
        return 1
    except Exception as exc:
        print(
            f"ERROR: PostgreSQL connection failed ({type(exc).__name__}) at "
            f"{database_target(database_url)}."
        )
        return 1
    print(f"Created isolated PostgreSQL test database {TEST_DATABASE}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
