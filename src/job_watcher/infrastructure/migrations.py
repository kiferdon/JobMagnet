"""Checksummed migrations applied atomically by each service's migration role."""

from dataclasses import dataclass
import hashlib
from pathlib import Path

import psycopg
from psycopg import sql

from job_watcher.config import SERVICES


@dataclass(frozen=True)
class Migration:
    name: str
    body: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.body.encode("utf-8")).hexdigest()


def validate_history(migrations: list[Migration], applied: dict[str, str]) -> list[Migration]:
    names = [migration.name for migration in migrations]
    if len(set(names)) != len(names):
        raise ValueError("duplicate migration name")
    if set(applied) - set(names):
        raise ValueError("an applied migration is missing from this build")
    for migration in migrations:
        if migration.name in applied and applied[migration.name] != migration.checksum:
            raise ValueError("an applied migration checksum changed")
    return [migration for migration in migrations if migration.name not in applied]


def load_migrations(service: str) -> list[Migration]:
    if service not in SERVICES:
        raise ValueError("unsupported service")
    directories = [
        ("shared", Path(__file__).parent / "sql"),
        (service, Path(__file__).parents[1] / service / "migrations"),
    ]
    migrations = []
    for prefix, directory in directories:
        paths = sorted(directory.glob("[0-9][0-9][0-9]_*.sql"))
        if not paths:
            raise ValueError("service migration files are missing")
        migrations.extend(
            Migration(f"{prefix}/{path.name}", path.read_text(encoding="utf-8")) for path in paths
        )
    return migrations


def apply_migrations(conn: psycopg.Connection, service: str) -> None:
    migrations = load_migrations(service)
    if conn.info.user != f"{service}_migrator":
        raise ValueError("migrations require the owning migration role")
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"job_watcher/{service}",))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name text PRIMARY KEY, checksum text NOT NULL, "
            "applied_at timestamptz NOT NULL DEFAULT clock_timestamp())"
        )
        conn.execute(
            sql.SQL("REVOKE ALL ON schema_migrations FROM {}").format(
                sql.Identifier(f"{service}_runtime")
            )
        )
        applied = dict(conn.execute("SELECT name, checksum FROM schema_migrations").fetchall())
        for migration in validate_history(migrations, applied):
            conn.execute(migration.body)
            conn.execute(
                "INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)",
                (migration.name, migration.checksum),
            )
