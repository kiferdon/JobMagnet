"""Protected writer snapshot and non-destructive restoration into an empty isolated schema."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path

from psycopg import sql
from psycopg.types.json import Jsonb
from job_watcher.application_writer.artifacts import private_directory, private_write
from job_watcher.config import DatabaseSettings
from job_watcher.config_writer import WriterSettings
from job_watcher.infrastructure.database import connect_database

TABLES = (
    "source_contents",
    "source_content_provenance",
    "vacancy_processing_fences",
    "application_contexts",
    "draft_jobs",
    "inference_attempts",
    "jobs",
    "outbox",
    "quarantine",
)


def _signature(conn):
    return conn.execute(
        """SELECT table_name,column_name,data_type,is_nullable,column_default FROM information_schema.columns
    WHERE table_schema='application_writer' AND table_name=ANY(%s) ORDER BY table_name,ordinal_position""",
        (list(TABLES),),
    ).fetchall()


def _files(options):
    yield "experience.md", options.experience_file
    for label, root in [
        ("templates", options.template_directory),
        ("artifacts", options.artifact_directory),
    ]:
        if root.is_symlink():
            raise ValueError("unsafe private input")
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                raise ValueError("unsafe private input")
            if path.is_file() and not any(
                part.startswith(".") for part in path.relative_to(root).parts
            ):
                yield label + "/" + path.relative_to(root).as_posix(), path


def backup_writer(database, options, destination):
    destination = Path(destination)
    destination.mkdir(parents=True, mode=0o700, exist_ok=False)
    hashes = {}
    with connect_database(database) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
        snapshot = {"format": 1, "signature": _signature(conn), "tables": {}}
        for table in TABLES:
            snapshot["tables"][table] = [
                row[0]
                for row in conn.execute(
                    sql.SQL("SELECT to_jsonb(t) FROM application_writer.{} t").format(
                        sql.Identifier(table)
                    )
                ).fetchall()
            ]
        for name, path in _files(options):
            if path.is_symlink():
                raise ValueError("unsafe private input")
            content = path.read_bytes()
            target = destination / "files" / name
            private_directory(target.parent)
            private_write(target, content)
            hashes["files/" + name] = sha256(content).hexdigest()
        data = json.dumps(snapshot, ensure_ascii=False).encode()
        private_write(destination / "database.json", data)
        hashes["database.json"] = sha256(data).hexdigest()
        private_write(
            destination / "manifest.json", json.dumps({"format": 1, "hashes": hashes}).encode()
        )
    return {"files": len(hashes), "rows": sum(len(rows) for rows in snapshot["tables"].values())}


def restore_writer(database, backup, destination):
    backup = Path(backup)
    destination = Path(destination)
    if backup.is_symlink() or backup.stat().st_mode & 0o077:
        raise ValueError("backup must be private")
    manifest = json.loads((backup / "manifest.json").read_bytes())
    if manifest.get("format") != 1 or not isinstance(manifest.get("hashes"), dict):
        raise ValueError("unsupported backup")
    contents = {}
    for name, digest in manifest["hashes"].items():
        relative = Path(name)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or "\\" in name
            or name not in {"database.json", "files/experience.md"}
            and not name.startswith(("files/templates/", "files/artifacts/"))
        ):
            raise ValueError("invalid backup path")
        path = backup / relative
        if any(parent.is_symlink() for parent in [path, *path.parents]):
            raise ValueError("unsafe backup path")
        if path.stat().st_size > 536870912:
            raise ValueError("backup file exceeds limit")
        content = path.read_bytes()
        if sha256(content).hexdigest() != digest:
            raise ValueError("backup checksum mismatch")
        contents[name] = content
    snapshot = json.loads(contents["database.json"])
    if snapshot.get("format") != 1 or set(snapshot["tables"]) != set(TABLES):
        raise ValueError("unsupported database backup")
    with connect_database(database) as conn:
        if not conn.info.dbname.startswith("jwtest_"):
            raise ValueError("restore requires an isolated jwtest_ validation database")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
        if json.loads(json.dumps(_signature(conn))) != snapshot["signature"]:
            raise ValueError("restore schema does not match backup")
        for table in TABLES:
            if conn.execute(
                sql.SQL("SELECT 1 FROM application_writer.{} LIMIT 1").format(sql.Identifier(table))
            ).fetchone():
                raise ValueError("restore target must be empty")
        destination.mkdir(parents=True, mode=0o700, exist_ok=False)
        for name, content in contents.items():
            if name.startswith("files/"):
                target = destination / name[6:]
                private_directory(target.parent)
                private_write(target, content)
        for table in TABLES:
            for row in snapshot["tables"][table]:
                conn.execute(
                    sql.SQL(
                        "INSERT INTO application_writer.{} SELECT * FROM jsonb_populate_record(NULL::application_writer.{},%s)"
                    ).format(sql.Identifier(table), sql.Identifier(table)),
                    (Jsonb(row),),
                )
    return {"restored": True, "files": len(contents) - 1}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["backup", "restore-check"])
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--restored-files", type=Path)
    parser.add_argument("--experience", type=Path, default=Path("my/experience.md"))
    parser.add_argument("--templates", type=Path, default=Path("private/writer/templates"))
    parser.add_argument("--artifacts", type=Path, default=Path("private/writer/artifacts"))
    args = parser.parse_args(argv)
    try:
        database = DatabaseSettings(
            dsn=os.environ["JOB_WATCHER_DATABASE_DSN"], schema_name="application_writer"
        )
        if args.command == "backup":
            result = backup_writer(
                database,
                WriterSettings(
                    experience_file=args.experience,
                    template_directory=args.templates,
                    artifact_directory=args.artifacts,
                ),
                args.directory,
            )
        else:
            if args.restored_files is None:
                raise ValueError("restored-files required")
            result = restore_writer(database, args.directory, args.restored_files)
        print(json.dumps(result))
        return 0
    except Exception:
        print(json.dumps({"error_code": "writer_backup_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
