from datetime import timedelta
import asyncio

from job_watcher.telegram_reader.client import TelegramMessage
from job_watcher.telegram_reader.live_repository import initialize_source, ingest_message
from tests.http_bot import HttpBotServer
from tests.integration.test_pipeline import BrokerCase
from tests.live_helpers import make_live_settings
from tests.live_pipeline_support import LivePipelineDriver


class LivePipelineTests(BrokerCase):
    def live_settings(self, service):
        return make_live_settings(
            self,
            service,
            notifications_enabled=True,
            notification_bot_id=987654,
            quiet_hours={"enabled": False},
        )

    def driver(self):
        return LivePipelineDriver(
            {
                service: self.live_settings(service)
                for service in ["telegram_reader", "matcher", "telegram_bot"]
            },
            self.clock,
        )

    def start_owner(self):
        from job_watcher.telegram_bot.api import BotUpdate
        from job_watcher.telegram_bot.control import persist_bot_update

        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=1,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/start",
                ),
                self.live_settings("telegram_bot").config,
                self.clock(),
            )

    def publication(self, ident=101, **changes):
        value = dict(
            id=ident,
            peer_id=-100123,
            text="Role: C++ engineer\nSkills: C++\nWork arrangement: remote",
            published_at=self.clock(),
            links=["https://careers.example.test/jobs/42"],
        )
        value.update(changes)
        return TelegramMessage(**value)

    def test_live_v2_flow_uses_real_broker_and_http_without_ordinary_duplicates(self):
        from job_watcher.telegram_reader.live import scan_source

        self.start_owner()
        settings = self.live_settings("telegram_reader")
        with self.role_connection("telegram_reader") as conn:
            initialize_source(conn, settings.config.sources[0], 100, self.clock())
            ingest_message(conn, "allowed", self.publication(105), self.clock())
        messages = [self.publication(i) for i in range(101, 106)]

        class Source:
            async def latest_message_id(self, peer):
                return 105

            async def iter_history(self, peer, after_id, through_id, page_size):
                yield messages

        asyncio.run(scan_source(settings, Source(), "allowed", self.clock()))
        driver = self.driver()
        driver.drain()
        with HttpBotServer() as server:
            driver.drain(server.client())
            self.assertEqual(len(server.messages), 2)  # start reply + one canonical vacancy
            with self.role_connection("telegram_bot") as conn:
                ids = conn.execute(
                    "SELECT delivery_id FROM deliveries WHERE transport='telegram'"
                ).fetchall()
                self.assertEqual(len(ids), 1)
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM outbound_parts WHERE purpose='alert' AND state='sent'"
                    ).fetchone()[0],
                    1,
                )
            with self.role_connection("telegram_reader") as conn:
                ingest_message(conn, "allowed", messages[-1], self.clock())
            self.driver().drain(server.client())
            self.assertEqual(len(server.messages), 2)
            with self.role_connection("telegram_bot") as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT delivery_id FROM deliveries WHERE transport='telegram'"
                    ).fetchall(),
                    ids,
                )

    def test_poll_update_checkpoint_and_permanent_failures_survive_new_poller(self):
        from job_watcher.telegram_bot.live_runtime import poll_once
        from job_watcher.telegram_bot.api import BotApiError

        settings = self.live_settings("telegram_bot")
        with HttpBotServer() as server:
            server.updates = [
                {
                    "update_id": 1,
                    "message": {
                        "message_id": 1,
                        "from": {"id": 123456, "is_bot": False},
                        "chat": {"id": 123456, "type": "private"},
                        "text": "/start",
                    },
                }
            ]
            self.assertEqual(poll_once(settings, server.client(), self.clock).processed, 1)
            self.assertEqual(poll_once(settings, server.client(), self.clock).processed, 0)

        class Invalid:
            def get_me(self):
                raise BotApiError("unauthorized", "permanent")

        result = poll_once(settings, Invalid(), self.clock)
        self.assertTrue(result.blocked)

        class MustWait:
            def get_me(self):
                raise AssertionError("blocked poller repeated authentication")

        self.assertTrue(poll_once(settings, MustWait(), self.clock).blocked)

    def test_retry_written_under_boot_clock_skew_does_not_silence_poller(self):
        from job_watcher.telegram_bot.live_runtime import poll_once

        settings = self.live_settings("telegram_bot")
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "INSERT INTO bot_poll_state(singleton,next_update_id,next_retry_at) VALUES(true,0,%s)",
                (self.clock() + timedelta(minutes=10),),
            )

        class Polled:
            calls = 0

            def get_me(self):
                Polled.calls += 1
                raise AssertionError("an ordinary cooldown must be honoured")

        self.assertFalse(poll_once(settings, Polled(), self.clock).polled)
        self.assertEqual(Polled.calls, 0)
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "UPDATE bot_poll_state SET next_retry_at=%s",
                (self.clock() + timedelta(hours=5),),
            )
        with HttpBotServer() as server:
            self.assertTrue(poll_once(settings, server.client(), self.clock).polled)

    def test_live_status_exposes_only_counts_and_trace_metadata(self):
        import json
        from job_watcher.infrastructure.diagnostics import read_status

        self.start_owner()
        with self.role_connection("telegram_reader") as conn:
            initialize_source(
                conn, self.live_settings("telegram_reader").config.sources[0], 100, self.clock()
            )
            ingest_message(conn, "allowed", self.publication(), self.clock())
        self.driver().drain()
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "UPDATE outbound_parts SET next_attempt_at=now()-interval '1 second',created_at=now()-interval '1 minute'"
            )
            pending_status = read_status(
                conn, "telegram_bot", self.live_settings("telegram_bot").config
            )
            self.assertGreaterEqual(pending_status["oldest_eligible_age_seconds"], 59)
        with HttpBotServer() as server:
            self.driver().drain(server.client())
        for service in ["telegram_reader", "matcher", "telegram_bot"]:
            with self.role_connection(service) as conn:
                status = read_status(conn, service, self.live_settings(service).config)
            encoded = json.dumps(status)
            self.assertNotIn("C++ engineer", encoded)
            self.assertNotIn("Synthetic systems", encoded)
            self.assertEqual(status["mode"], "live")
            if service == "telegram_bot":
                self.assertEqual(len(status["confirmed_alerts"]), 1)

    def test_invalid_bot_identity_blocks_polling_until_explicit_recovery(self):
        from job_watcher.telegram_bot.live_runtime import poll_once
        from job_watcher.telegram_bot.api import BotApiError

        class Invalid:
            calls = 0

            def get_me(self):
                self.calls += 1
                raise BotApiError("invalid_identity", "permanent")

        client = Invalid()
        settings = self.live_settings("telegram_bot")
        self.assertTrue(poll_once(settings, client, self.clock).blocked)
        self.assertTrue(poll_once(settings, client, self.clock).blocked)
        self.assertEqual(client.calls, 1)

    def test_reader_startup_respects_durable_floodwait_before_connecting(self):
        from job_watcher.telegram_reader.live import persist_source_failure
        from job_watcher.telegram_reader.client import SourceError
        from job_watcher.infrastructure.runtime import reader_startup_delay

        settings = self.live_settings("telegram_reader")
        now = self.clock()
        persist_source_failure(
            settings, settings.config.sources[0], SourceError("flood_wait", retry_after=121), now
        )
        self.assertEqual(reader_startup_delay(settings, now), (30, "flood_wait"))
        self.assertEqual(reader_startup_delay(settings, now + timedelta(seconds=122)), (0, None))
