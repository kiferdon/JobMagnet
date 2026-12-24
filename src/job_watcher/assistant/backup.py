"""Private owning-service exports and isolated restoration verification."""

import argparse
from hashlib import sha256
import json
from pathlib import Path

from psycopg import sql
from psycopg.types.json import Jsonb
from job_watcher.application_writer.artifacts import private_directory, private_write
from .proposals import safe_path

SERVICES = {"telegram_bot", "matcher", "application_writer", "telegram_reader", "web_reader"}


def _tables(conn, service):
    if service not in SERVICES:
        raise ValueError("Unsupported backup service")
    return [
        r[0]
        for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname=%s AND tablename<>'schema_migrations' ORDER BY tablename",
            (service,),
        ).fetchall()
    ]


def _signature(conn, service):
    return conn.execute(
        "SELECT table_name,column_name,data_type,is_nullable,column_default FROM information_schema.columns WHERE table_schema=%s AND table_name<>'schema_migrations' ORDER BY table_name,ordinal_position",
        (service,),
    ).fetchall()


def export_owned_state(conn, service):
    tables = _tables(conn, service)
    result = {"format": 1, "service": service, "signature": _signature(conn, service), "tables": {}}
    for table in tables:
        result["tables"][table] = [
            row[0]
            for row in conn.execute(
                sql.SQL("SELECT to_jsonb(t) FROM {}.{} t").format(
                    sql.Identifier(service), sql.Identifier(table)
                )
            ).fetchall()
        ]
    return result


def restore_owned_state(conn, service, snapshot):
    if not conn.info.dbname.startswith("jwtest_") or conn.info.user != service + "_migrator":
        raise ValueError(
            "Restoration checks require an isolated jwtest_ database and owning migration role"
        )
    tables = _tables(conn, service)
    if (
        snapshot.get("format") != 1
        or snapshot.get("service") != service
        or set(snapshot["tables"]) != set(tables)
        or snapshot["signature"] != json.loads(json.dumps(_signature(conn, service)))
    ):
        raise ValueError("Restoration schema differs from snapshot")
    # Only a fresh migrated target is accepted; seeded singleton rows are allowed.
    for table in tables:
        rows = conn.execute(
            sql.SQL("SELECT to_jsonb(t) FROM {}.{} t").format(
                sql.Identifier(service), sql.Identifier(table)
            )
        ).fetchall()
        if rows and not (len(rows) == 1 and "singleton" in rows[0][0]):
            raise ValueError("Restoration target is not fresh")
    conn.execute(
        sql.SQL("TRUNCATE {}").format(
            sql.SQL(",").join(
                sql.SQL("{}.{}").format(sql.Identifier(service), sql.Identifier(t)) for t in tables
            )
        )
    )
    pending = [(table, row) for table in tables for row in snapshot["tables"][table]]
    from psycopg.errors import ForeignKeyViolation

    while pending:
        next_pending = []
        for table, row in pending:
            try:
                with conn.transaction():
                    conn.execute(
                        sql.SQL(
                            "INSERT INTO {}.{} SELECT * FROM jsonb_populate_record(NULL::{}.{},%s)"
                        ).format(
                            sql.Identifier(service),
                            sql.Identifier(table),
                            sql.Identifier(service),
                            sql.Identifier(table),
                        ),
                        (Jsonb(row),),
                    )
            except ForeignKeyViolation:
                next_pending.append((table, row))
        if len(next_pending) == len(pending):
            raise ValueError("Snapshot has unresolved references")
        pending = next_pending
    # Restore sequence heads for subsequent writes.
    for table, column, sequence in conn.execute(
        "SELECT c.table_name,c.column_name,pg_get_serial_sequence(quote_ident(c.table_schema)||'.'||quote_ident(c.table_name),c.column_name) FROM information_schema.columns c WHERE c.table_schema=%s AND c.column_default LIKE 'nextval%%'",
        (service,),
    ).fetchall():
        maximum = conn.execute(
            sql.SQL("SELECT max({}) FROM {}.{}").format(
                sql.Identifier(column), sql.Identifier(service), sql.Identifier(table)
            )
        ).fetchone()[0]
        if maximum is not None:
            conn.execute("SELECT setval(%s,%s,true)", (sequence, maximum))
    return {"restored": True, "tables": len(tables)}


def backup_host_files(root, destination):
    root = Path(root).resolve()
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False, mode=0o700)
    inputs = set()
    for name in [
        "private/project-changes",
        "private/project-operations",
        "private/live",
        "private/writer/templates",
        "my",
    ]:
        directory = safe_path(root, name)
        if directory.exists():
            for path in directory.rglob("*"):
                if path.is_symlink():
                    raise ValueError("Unsafe backup source")
                if path.is_file():
                    inputs.add(path.relative_to(root).as_posix())
    master = safe_path(root, "config/live.local.json")
    if master.exists():
        from .proposals import _inputs

        inputs.update(_inputs(root, master, json.loads(master.read_text())))
    hashes = {}
    for name in sorted(inputs):
        source = safe_path(root, name)
        if source.stat().st_mode & 0o077:
            raise ValueError("Backup sources must be private")
        content = source.read_bytes()
        target = destination / "files" / name
        private_directory(target.parent)
        private_write(target, content)
        hashes[name] = sha256(content).hexdigest()
    private_write(
        destination / "manifest.json", json.dumps({"format": 1, "hashes": hashes}).encode()
    )
    return {"files": len(hashes)}


def restore_host_files(backup, destination):
    backup = Path(backup).resolve()
    destination = Path(destination).resolve()
    if backup.stat().st_mode & 0o077 or destination.exists():
        raise ValueError("Restore requires a private backup and new destination")
    manifest = json.loads((backup / "manifest.json").read_bytes())
    contents = {}
    if manifest.get("format") != 1:
        raise ValueError("Unsupported host backup")
    for name, checksum in manifest["hashes"].items():
        if not name.startswith(
            (
                "private/project-changes/",
                "private/project-operations/",
                "private/live/",
                "private/resumes/",
                "private/writer/templates/",
                "my/",
                "config/",
            )
        ):
            raise ValueError("Unsupported host backup path")
        source = safe_path(backup / "files", name)
        content = source.read_bytes()
        if source.stat().st_mode & 0o077 or sha256(content).hexdigest() != checksum:
            raise ValueError("Backup integrity failed")
        safe_path(destination, name)
        contents[name] = content
    destination.mkdir(mode=0o700, parents=True)
    for name, content in contents.items():
        target = safe_path(destination, name)
        private_directory(target.parent)
        private_write(target, content)
    return {"restored": True, "files": len(contents)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    from .context import ProjectBridge

    # Database rows are captured through each owning service, never foreign-schema SQL.
    bridge = ProjectBridge(args.root)
    backup_host_files(args.root, args.destination)
    for service in sorted(SERVICES):
        state = bridge.invoke(service, "backup_state")
        private_write(args.destination / (service + ".json"), json.dumps(state).encode())
    print(json.dumps({"backed_up": True, "services": len(SERVICES)}))


if __name__ == "__main__":
    main()
