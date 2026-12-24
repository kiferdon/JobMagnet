"""Real PostgreSQL integration support; never silently falls back to SQLite."""

import os
import unittest
import hashlib
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo


class IntegrationCase(unittest.TestCase):
    def setUp(self):
        admin_dsn = os.environ.get("JOB_WATCHER_TEST_ADMIN_DSN")
        if not admin_dsn:
            self.skipTest("real PostgreSQL integration requires JOB_WATCHER_TEST_ADMIN_DSN")
        self.database_name = "jwtest_" + uuid4().hex
        self.admin_dsn = admin_dsn
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.database_name)))
        self.addCleanup(self.drop_database)
        self.test_dsn = make_conninfo(admin_dsn, dbname=self.database_name)

    def drop_database(self):
        with psycopg.connect(self.admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(self.database_name))
            )

    def role_connection(self, service, kind="runtime"):
        from job_watcher.config import DatabaseSettings
        from job_watcher.infrastructure.database import connect_database

        params = conninfo_to_dict(self.test_dsn)
        params.update(user=f"{service}_{kind}", password=self.role_passwords[service, kind])
        return connect_database(DatabaseSettings(dsn=make_conninfo(**params), schema_name=service))


class ServiceCase(IntegrationCase):
    def setUp(self):
        from job_watcher.config import SERVICES
        from job_watcher.infrastructure.migrations import apply_migrations
        from scripts.bootstrap_database import bootstrap_database

        super().setUp()
        self.role_passwords = {
            (service, kind): os.environ.get(
                f"{service.upper()}_{kind.upper()}_PASSWORD",
                hashlib.sha256(f"{service}/{kind}".encode()).hexdigest(),
            )
            for service in SERVICES
            for kind in ["runtime", "migrator"]
        }
        bootstrap_database(self.test_dsn, self.role_passwords)
        for service in SERVICES:
            with self.role_connection(service, "migrator") as conn:
                apply_migrations(conn, service)

    def settings(self, service, **overrides):
        from job_watcher.config import AppConfig, service_settings
        from tests.helpers import config_data

        params = conninfo_to_dict(self.test_dsn)
        params.update(user=f"{service}_runtime", password=self.role_passwords[service, "runtime"])
        return service_settings(
            AppConfig.model_validate(config_data(**overrides)),
            service,
            {
                "JOB_WATCHER_DATABASE_DSN": make_conninfo(**params),
                "JOB_WATCHER_BROKER_URL": os.environ.get(
                    "JOB_WATCHER_TEST_BROKER_URL", "amqp://unused/"
                ),
            },
        )

    def publication_event(self, publication=None, **overrides):
        from datetime import UTC, datetime
        from job_watcher.contracts.events import EventEnvelope
        from job_watcher.contracts.publications import PublicationPayload, content_hash
        from tests.helpers import make_publication, recent_post_times

        publication = publication or make_publication(**recent_post_times(self, overrides))
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=PublicationPayload(
                **publication.model_dump(exclude={"content_hash"}),
                source_type="telegram",
                content_hash=content_hash(publication),
            ),
        )
