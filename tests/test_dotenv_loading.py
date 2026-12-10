"""PostgreSQL URLs use the project settings and differ only by database name."""
from psycopg.conninfo import conninfo_to_dict

from qy_rag.storage import database_config


def test_database_urls_use_project_settings_and_ignore_stale_variables(monkeypatch, tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "QY_RAG_PG_HOST=127.0.0.9\n"
        "QY_RAG_PG_PORT=5544\n"
        "QY_RAG_PG_DB=qy_rag\n"
        "QY_RAG_PG_USER=configured_user\n"
        "QY_RAG_PG_PASSWORD=configured_password\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(database_config, "PROJECT_ENV_PATH", env_path)
    monkeypatch.setattr(database_config, "_database_disabled", False)
    monkeypatch.setenv("QY_RAG_DATABASE_URL", "postgresql://stale/old")
    monkeypatch.setenv("QY_RAG_PG_HOST", "192.0.2.20")
    monkeypatch.setenv("QY_RAG_PG_PORT", "6000")

    business = conninfo_to_dict(database_config.get_database_url())
    test = conninfo_to_dict(database_config.get_database_url(database_config.TEST_DATABASE))

    assert business["host"] == test["host"] == "127.0.0.9"
    assert business["port"] == test["port"] == "5544"
    assert business["user"] == test["user"] == "configured_user"
    password_matches = bool(business.get("password")) and (
        business.get("password") == test.get("password")
    )
    assert password_matches
    assert business["dbname"] == "qy_rag"
    assert test["dbname"] == "qy_rag_test"


def test_database_disabled_switch_does_not_disable_explicit_test_target(monkeypatch):
    monkeypatch.setattr(database_config, "_database_disabled", True)

    assert database_config.get_database_url() is None
    assert database_config.get_database_url(
        database_config.TEST_DATABASE, allow_disabled=False) is not None
