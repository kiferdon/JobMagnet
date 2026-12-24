"""Create roles/schemas in the dedicated local database, then migrate as each owner."""

import os
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from job_watcher.config import SERVICES, DatabaseSettings
from job_watcher.infrastructure.database import connect_database
from job_watcher.infrastructure.migrations import apply_migrations


def bootstrap_database(admin_dsn: str, passwords: dict[tuple[str, str], str]) -> None:
    selected = tuple(
        service
        for service in SERVICES
        if service != "application_writer"
        or any((service, kind) in passwords for kind in ("runtime", "migrator"))
    )
    for service in selected:
        for kind in ("runtime", "migrator"):
            if not passwords.get((service, kind)):
                raise ValueError("all service role passwords are required")
    with psycopg.connect(admin_dsn) as conn:
        database = conn.info.dbname
        if database != "job_watcher" and not database.startswith("jwtest_"):
            raise ValueError("bootstrap requires a dedicated job_watcher or jwtest_ database")
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute(
            sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database))
        )
        for service in selected:
            for kind in ("runtime", "migrator"):
                role = f"{service}_{kind}"
                exists = conn.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
                ).fetchone()
                if not exists:
                    conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
                conn.execute(
                    sql.SQL(
                        "ALTER ROLE {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {}"
                    ).format(sql.Identifier(role), sql.Literal(passwords[service, kind]))
                )
                conn.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(database), sql.Identifier(role)
                    )
                )
            schema, migrator, runtime = map(
                sql.Identifier, (service, f"{service}_migrator", f"{service}_runtime")
            )
            conn.execute(
                sql.SQL("CREATE SCHEMA IF NOT EXISTS {} AUTHORIZATION {}").format(schema, migrator)
            )
            conn.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(schema))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, runtime))
            conn.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
                ).format(migrator, schema, runtime)
            )
            conn.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} GRANT USAGE, SELECT ON SEQUENCES TO {}"
                ).format(migrator, schema, runtime)
            )
            if passwords.get((service, "assistant")) and service in ASSISTANT_SERVICES:
                _assistant_role(conn, database, service, passwords[service, "assistant"])


ASSISTANT_SERVICES = ("matcher", "telegram_bot", "application_writer")


def _assistant_role(conn, database, service, password):
    """A login role for owner `/do` reads: it may select only granted views."""
    role = sql.Identifier(f"{service}_assistant")
    if not conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname=%s", (f"{service}_assistant",)
    ).fetchone():
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT").format(role))
    conn.execute(
        sql.SQL(
            "ALTER ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            "NOBYPASSRLS CONNECTION LIMIT 4 PASSWORD {}"
        ).format(role, sql.Literal(password))
    )
    # Membership would let `set_config('role', ...)` reach another role's privileges.
    for (granted,) in conn.execute(
        """SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid
        JOIN pg_roles u ON u.oid=m.member WHERE u.rolname=%s""",
        (f"{service}_assistant",),
    ).fetchall():
        conn.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(granted), role))
    conn.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(role))
    conn.execute(sql.SQL("ALTER ROLE {} SET statement_timeout = '5s'").format(role))
    conn.execute(
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), role)
    )
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(service), role))


def grant_assistant_views(admin_dsn: str, services) -> None:
    """After migrations: the assistant role may select exactly the assistant_* views."""
    with psycopg.connect(admin_dsn) as conn:
        for service in services:
            name = f"{service}_assistant"
            if (
                service not in ASSISTANT_SERVICES
                or not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,)).fetchone()
            ):
                continue
            role, schema = sql.Identifier(name), sql.Identifier(service)
            conn.execute(
                sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM {}").format(schema, role)
            )
            conn.execute(
                sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM {}").format(schema, role)
            )
            for (view,) in conn.execute(
                """SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=%s AND c.relkind='v' AND c.relname LIKE 'assistant\\_%%'""",
                (service,),
            ).fetchall():
                conn.execute(
                    sql.SQL("GRANT SELECT ON {}.{} TO {}").format(
                        schema, sql.Identifier(view), role
                    )
                )


def main() -> int:
    try:
        admin_dsn = os.environ["JOB_WATCHER_ADMIN_DSN"]
        passwords = {
            (service, kind): os.environ[f"{service.upper()}_{kind.upper()}_PASSWORD"]
            for service in SERVICES
            if service != "application_writer"
            or os.environ.get("APPLICATION_WRITER_RUNTIME_PASSWORD")
            or os.environ.get("APPLICATION_WRITER_MIGRATOR_PASSWORD")
            for kind in ("runtime", "migrator")
        }
        for service in ASSISTANT_SERVICES:
            if (
                os.environ.get(f"{service.upper()}_ASSISTANT_PASSWORD")
                and (
                    service,
                    "migrator",
                )
                in passwords
            ):
                passwords[service, "assistant"] = os.environ[
                    f"{service.upper()}_ASSISTANT_PASSWORD"
                ]
        bootstrap_database(admin_dsn, passwords)
        for service in SERVICES:
            if (service, "migrator") not in passwords:
                continue
            params = conninfo_to_dict(admin_dsn)
            params.update(user=f"{service}_migrator", password=passwords[service, "migrator"])
            with connect_database(
                DatabaseSettings(dsn=make_conninfo(**params), schema_name=service)
            ) as conn:
                apply_migrations(conn, service)
        grant_assistant_views(
            admin_dsn, [s for s in ASSISTANT_SERVICES if (s, "migrator") in passwords]
        )
        print("Service schemas and migrations are ready.")
        return 0
    except (KeyError, ValueError, RuntimeError, psycopg.Error) as error:
        print(f"Database bootstrap failed: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
