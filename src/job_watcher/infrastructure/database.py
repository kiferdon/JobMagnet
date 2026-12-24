"""Service-scoped PostgreSQL connections and transaction ownership."""

from contextlib import contextmanager

import psycopg

from job_watcher.config import DatabaseSettings


class DatabaseUnavailable(RuntimeError):
    code = "database_unavailable"


def connect_database(settings: DatabaseSettings) -> psycopg.Connection:
    try:
        return psycopg.connect(
            settings.dsn.get_secret_value(),
            connect_timeout=settings.connect_timeout_seconds,
            options=f"-c search_path={settings.schema_name},pg_catalog",
        )
    except psycopg.OperationalError:
        raise DatabaseUnavailable("database connection failed") from None


@contextmanager
def transaction(settings: DatabaseSettings):
    with connect_database(settings) as conn:
        with conn.transaction():
            yield conn
