"""Owned synthetic live-state probe spanning real PostgreSQL/RabbitMQ restarts."""

from datetime import UTC, datetime, timedelta
import json
import os
import re

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from job_watcher.config import DatabaseSettings, SERVICES, service_settings
from job_watcher.config_live import LiveConfig
from job_watcher.infrastructure.amqp import open_broker, declare_topology
from job_watcher.infrastructure.database import transaction, connect_database
from job_watcher.infrastructure.migrations import apply_migrations
from job_watcher.telegram_reader.client import TelegramMessage
from job_watcher.telegram_reader.live_repository import (
    initialize_source,
    persist_history_page,
    ingest_message,
)
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from scripts.bootstrap_database import bootstrap_database
from tests.http_bot import HttpBotServer
from tests.live_helpers import live_config_data
from tests.live_pipeline_support import LivePipelineDriver


def validate_database_name(name):
    if not re.fullmatch(r"jwtest_live_[0-9a-f]{12}", name):
        raise ValueError("refusing an unrelated database")
    return name


class RecoveryScenario:
    def __init__(self, run_id):
        if os.environ.get("JOB_WATCHER_TEST_ISOLATED") != "1":
            raise ValueError("recovery requires an explicitly isolated test environment")
        self.database = validate_database_name("jwtest_live_" + run_id)
        self.admin = os.environ["JOB_WATCHER_TEST_ADMIN_DSN"]
        self.services = tuple(
            service
            for service in SERVICES
            if service != "application_writer"
            or os.environ.get("APPLICATION_WRITER_RUNTIME_PASSWORD")
            or os.environ.get("APPLICATION_WRITER_MIGRATOR_PASSWORD")
        )
        self.passwords = {
            (service, kind): os.environ[f"{service.upper()}_{kind.upper()}_PASSWORD"]
            for service in self.services
            for kind in ["runtime", "migrator"]
        }
        self.target_admin = make_conninfo(self.admin, dbname=self.database)
        self.config = LiveConfig.model_validate_json(
            json.dumps(
                live_config_data(
                    notifications_enabled=True,
                    notification_bot_id=987654,
                    quiet_hours={"enabled": False},
                    bot_credentials_file="/synthetic/not-mounted.json",
                )
            )
        )
        self.actors = {
            service: service_settings(
                self.config,
                service,
                {
                    "JOB_WATCHER_DATABASE_DSN": self.role_dsn(service, "runtime"),
                    "JOB_WATCHER_BROKER_URL": os.environ["JOB_WATCHER_TEST_BROKER_URL"],
                },
            )
            for service in ["telegram_reader", "matcher", "telegram_bot"]
        }
        self.tick = 0
        self.base = datetime.now(UTC) + timedelta(seconds=120)
        self.driver = LivePipelineDriver(self.actors, self.clock)

    def role_dsn(self, service, kind):
        value = conninfo_to_dict(self.target_admin)
        value.update(user=service + "_" + kind, password=self.passwords[service, kind])
        return make_conninfo(**value)

    def clock(self):
        self.tick += 1
        return self.base + timedelta(seconds=2 * self.tick)

    def message(self, ident):
        return TelegramMessage(
            id=ident,
            peer_id=-100123,
            text="Role: C++ engineer\nSkills: C++\nWork arrangement: remote",
            published_at=datetime.now(UTC),
            links=[f"https://careers.example.test/jobs/{ident - 59}"],
        )

    def setup(self):
        with psycopg.connect(self.admin, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.database)))
        bootstrap_database(self.target_admin, self.passwords)
        for service in self.services:
            with connect_database(
                DatabaseSettings(dsn=self.role_dsn(service, "migrator"), schema_name=service)
            ) as conn:
                apply_migrations(conn, service)
        with open_broker(self.actors["matcher"].broker) as broker:
            channel = broker.channel()
            declare_topology(channel)
            for queue in ["matcher.publications", "telegram_bot.evaluations", "job_watcher.errors"]:
                channel.queue_purge(queue)
        now = datetime.now(UTC)
        with transaction(self.actors["telegram_bot"].database) as conn:
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=1,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/start",
                ),
                self.config,
                now,
            )
            control = claim_part(conn, now, self.config)
            complete_part(conn, control, 1, now)
        with transaction(self.actors["telegram_reader"].database) as conn:
            initialize_source(conn, self.config.sources[0], 100, now)
            persist_history_page(conn, "allowed", [self.message(101)], 101, now)
        self.driver.drain()
        with transaction(self.actors["telegram_bot"].database) as conn:
            claim = claim_part(conn, self.clock(), self.config)
            if claim is None:
                raise RuntimeError("live restart precondition has no sending claim")
            # Model a crash after a durable request-start record, with no confirmation.
            delivery_id = claim.delivery_id
            snapshot = conn.execute(
                "SELECT payload FROM live_delivery_snapshots WHERE selected"
            ).fetchone()[0]
        with transaction(self.actors["telegram_reader"].database) as conn:
            ingest_message(conn, "allowed", self.message(102), datetime.now(UTC))
            pending = conn.execute(
                "SELECT count(*) FROM outbox WHERE published_at IS NULL"
            ).fetchone()[0]
        return {
            "database": self.database,
            "delivery_id": str(delivery_id),
            "pending_source_events": pending,
            "snapshot_version": snapshot["vacancy_version"],
        }

    def finish(self):
        # The setup clock was advanced to represent a claimed request; advance beyond its lease.
        with transaction(self.actors["telegram_bot"].database) as conn:
            before = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE transport='telegram'"
            ).fetchall()
            expiry = conn.execute(
                "SELECT max(lease_expires_at) FROM outbound_parts WHERE state='sending'"
            ).fetchone()[0]
            self.base = (
                max(datetime.now(UTC), expiry + timedelta(seconds=1))
                if expiry
                else datetime.now(UTC)
            )
            if len(before) != 1:
                raise RuntimeError("live restart lost its existing delivery")
        with transaction(self.actors["telegram_reader"].database) as conn:
            persist_history_page(
                conn, "allowed", [self.message(102)], 102, self.clock(), authoritative=True
            )
        with HttpBotServer() as server:
            self.driver.drain(server.client())
            with transaction(self.actors["telegram_reader"].database) as conn:
                ingest_message(conn, "allowed", self.message(101), self.clock())
                ingest_message(conn, "allowed", self.message(102), self.clock())
            self.driver.drain(server.client())
            if len(server.messages) != 2:
                raise RuntimeError("restart/replay duplicated or lost live deliveries")
        with transaction(self.actors["telegram_bot"].database) as conn:
            after = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE transport='telegram'"
            ).fetchall()
            if len(after) != 2 or before[0] not in after:
                raise RuntimeError("delivery identities did not survive")
            if (
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE purpose='alert' AND state='sent'"
                ).fetchone()[0]
                != 2
            ):
                raise RuntimeError("not all recovered live parts were confirmed")
            uncertain = conn.execute(
                "SELECT count(*) FROM outbound_attempts WHERE outcome='uncertain'"
            ).fetchone()[0]
            if uncertain != 1:
                raise RuntimeError("request-start ambiguity was not retained")
        with psycopg.connect(self.admin, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(self.database))
            )
        return {
            "database": self.database,
            "preserved_delivery_id": str(before[0][0]),
            "confirmed_alerts": 2,
            "replay_duplicates": 0,
            "recorded_uncertain_attempts": uncertain,
        }
