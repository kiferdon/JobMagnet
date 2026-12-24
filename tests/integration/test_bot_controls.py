"""Owner command discovery, status and lifecycle with real service-owned state."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from tests.http_bot import HttpBotServer
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = datetime(2026, 11, 17, 6, tzinfo=UTC)


class BotControlsTests(ServiceCase):
    def setup_owner(self, **changes):
        settings = make_live_settings(self, "telegram_bot", **changes)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, self.update(1, "/start"), settings.config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=1,sent_at=%s", (NOW,)
            )
        return settings

    def update(self, ident, text):
        return BotUpdate(
            update_id=ident, sender_id=123456, chat_id=123456, chat_type="private", text=text
        )

    def test_menu_lists_commands_and_replay_does_not_duplicate_reply(self):
        settings = self.setup_owner(assistant={"enabled": True})
        with self.role_connection("telegram_bot") as conn:
            for ident, text in [(2, "/menu"), (3, "/help"), (4, "/menu@ExampleBot")]:
                self.assertTrue(
                    persist_bot_update(conn, self.update(ident, text), settings.config, NOW)
                )
                self.assertFalse(
                    persist_bot_update(conn, self.update(ident, text), settings.config, NOW)
                )
                body = conn.execute(
                    "SELECT body FROM outbound_parts WHERE bot_update_id=%s ORDER BY part_index",
                    (ident,),
                ).fetchall()
                body = "\n".join(p[0] for p in body)
                for command in [
                    "/start",
                    "/menu",
                    "/help",
                    "/status",
                    "/overview",
                    "/monitor",
                    "/cancel",
                    "/pause",
                    "/resume",
                    "/digest",
                    "/prepare",
                    "/do",
                ]:
                    self.assertIn(command, body)
                self.assertIn("/cancel <task-id>", body)
            self.assertEqual(conn.execute("SELECT count(*) FROM assistant_tasks").fetchone()[0], 0)
            self.assertTrue(
                persist_bot_update(
                    conn, self.update(5, "/do explain my queue"), settings.config, NOW
                )
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM assistant_tasks").fetchone()[0], 1)

    def test_status_reports_poll_errors_backlog_and_schedules_without_private_content(self):
        settings = self.setup_owner()
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "UPDATE bot_poll_state SET last_error_code='transport_failure',consecutive_failures=3,next_retry_at=%s",
                (NOW + timedelta(minutes=1),),
            )
            conn.execute(
                "INSERT INTO bot_send_state VALUES(true,%s,'destination_forbidden')", (NOW,)
            )
            persist_bot_update(conn, self.update(2, "/status"), settings.config, NOW)
            body = "\n".join(
                p[0]
                for p in conn.execute(
                    "SELECT body FROM outbound_parts WHERE bot_update_id=2 ORDER BY part_index"
                ).fetchall()
            )
            for expected in [
                "Polling:",
                "transport_failure",
                "3",
                "destination_forbidden",
                "Last successful poll:",
                "Last confirmed delivery:",
                "Pending:",
                "Jobs:",
                "Quiet hours:",
                "23:00",
                "Asia/Yekaterinburg",
                "Scheduled digests: disabled",
                "Live overview: off",
            ]:
                self.assertIn(expected, body)
            self.assertNotIn("Synthetic systems", body)

    def test_poll_success_timestamp_and_owner_language_are_returned(self):
        from job_watcher.telegram_bot.live_runtime import poll_once

        settings = self.setup_owner()
        with HttpBotServer() as server:
            server.updates = [
                {
                    "update_id": 2,
                    "message": {
                        "from": {"id": 123456, "language_code": "ru"},
                        "chat": {"id": 123456, "type": "private"},
                        "text": "/menu",
                    },
                }
            ]
            result = poll_once(settings, server.client(), lambda: NOW)
        self.assertEqual(getattr(result, "owner_language_codes", ()), ("ru",))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT last_success_at FROM bot_poll_state").fetchone()[0], NOW
            )

    def ready_lifecycle(self, settings, at=NOW):
        from job_watcher.telegram_bot.lifecycle import BotLifecycle

        with self.role_connection("telegram_bot") as conn:
            conn.execute("UPDATE bot_poll_state SET last_success_at=%s", (at,))
        lifecycle = BotLifecycle(settings, started_at=at)
        self.assertTrue(lifecycle.startup(at))
        return lifecycle

    def test_lifecycle_waits_for_current_poll_and_owner_start(self):
        from job_watcher.telegram_bot.lifecycle import BotLifecycle

        settings = make_live_settings(self, "telegram_bot")
        lifecycle = BotLifecycle(settings, started_at=NOW)
        self.assertFalse(lifecycle.startup(NOW))
        settings = self.setup_owner()
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "UPDATE bot_poll_state SET last_success_at=%s", (NOW - timedelta(seconds=1),)
            )
        self.assertFalse(lifecycle.startup(NOW))
        with self.role_connection("telegram_bot") as conn:
            conn.execute("UPDATE bot_poll_state SET last_success_at=%s", (NOW,))
        self.assertTrue(lifecycle.startup(NOW))
        self.assertTrue(lifecycle.startup(NOW))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE purpose='lifecycle'"
                ).fetchone()[0],
                1,
            )

    def test_shutdown_targets_only_its_message_and_bypasses_quiet_pause_and_drain(self):
        from job_watcher.telegram_bot.delivery import send_once

        night = NOW.replace(hour=20)
        settings = self.setup_owner()
        lifecycle = self.ready_lifecycle(settings, night)
        with self.role_connection("telegram_bot") as conn:
            conn.execute("UPDATE bot_control SET paused=true")
            persist_bot_update(conn, self.update(2, "/status"), settings.config, night)
            conn.execute("UPDATE runtime_control SET drain_operation=%s", (uuid4(),))
        part_id = lifecycle.shutdown(night)
        self.assertIsNotNone(part_id)
        with HttpBotServer() as server:
            self.assertTrue(send_once(settings, server.client(), lambda: night, part_id=part_id))
            self.assertFalse(
                send_once(
                    settings, server.client(), lambda: night + timedelta(seconds=2), part_id=part_id
                )
            )
            self.assertEqual(len(server.messages), 1)
            self.assertIn("stopping", server.messages[0]["text"])
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT state FROM outbound_parts WHERE bot_update_id=2").fetchone()[
                    0
                ],
                "pending",
            )

    def test_restart_supersedes_stale_lifecycle_including_abandoned_sending_parts(self):
        from job_watcher.telegram_bot.delivery_repository import claim_part
        from job_watcher.telegram_bot.delivery import send_once

        settings = self.setup_owner()
        old = self.ready_lifecycle(settings)
        with self.role_connection("telegram_bot") as conn:
            abandoned = claim_part(conn, NOW, settings.config)
            self.assertEqual(abandoned.purpose, "lifecycle")
        current = self.ready_lifecycle(settings, NOW + timedelta(seconds=2))
        with HttpBotServer() as server:
            self.assertTrue(
                send_once(settings, server.client(), lambda: NOW + timedelta(seconds=2))
            )
            self.assertEqual(len(server.messages), 1)
            self.assertIn("online", server.messages[0]["text"])
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state,lease_token FROM outbound_parts WHERE part_id=%s",
                    (abandoned.part_id,),
                ).fetchone(),
                ("superseded", None),
            )
            self.assertNotEqual(old.run_id, current.run_id)
            self.assertEqual(
                conn.execute(
                    "SELECT outcome FROM outbound_attempts WHERE token=%s", (abandoned.token,)
                ).fetchone()[0],
                "uncertain",
            )

    def test_lifecycle_identity_failure_records_durable_outcome_without_sending(self):
        from job_watcher.telegram_bot.api import BotIdentity
        from job_watcher.telegram_bot.delivery import send_once

        settings = self.setup_owner()
        self.ready_lifecycle(settings)

        class WrongBot:
            def get_me(self):
                return BotIdentity(id=987655)

            def send_message(self, *a, **k):
                raise AssertionError("wrong bot sent private content")

        self.assertTrue(send_once(settings, WrongBot(), lambda: NOW))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state,last_error_code FROM outbound_parts WHERE purpose='lifecycle'"
                ).fetchone(),
                ("failed", "bot_identity_mismatch"),
            )

    def test_restart_cannot_send_old_shutdown_before_its_first_successful_poll(self):
        from job_watcher.telegram_bot.lifecycle import BotLifecycle
        from job_watcher.telegram_bot.delivery import send_once

        settings = self.setup_owner()
        old = self.ready_lifecycle(settings)
        old.shutdown(NOW)
        restarted = BotLifecycle(settings, started_at=NOW + timedelta(seconds=1))
        self.assertFalse(restarted.startup(NOW + timedelta(seconds=1)))
        with HttpBotServer() as server:
            self.assertFalse(
                send_once(settings, server.client(), lambda: NOW + timedelta(seconds=1))
            )
            self.assertEqual(server.messages, [])

    def test_lifecycle_uses_global_cooldown_and_records_uncertain_sends(self):
        from job_watcher.telegram_bot.api import BotApiError, BotIdentity
        from job_watcher.telegram_bot.delivery import send_once

        settings = self.setup_owner()
        lifecycle = self.ready_lifecycle(settings)
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "INSERT INTO bot_send_state VALUES(true,%s,NULL)", (NOW + timedelta(seconds=90),)
            )
        part_id = lifecycle.shutdown(NOW)

        class Uncertain:
            def get_me(self):
                return BotIdentity(id=987654)

            def send_message(self, *a, **k):
                raise BotApiError("transport_failure", "uncertain")

        self.assertFalse(send_once(settings, Uncertain(), lambda: NOW, part_id=part_id))
        self.assertTrue(
            send_once(settings, Uncertain(), lambda: NOW + timedelta(seconds=90), part_id=part_id)
        )
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state,attempt_count FROM outbound_parts WHERE part_id=%s", (part_id,)
                ).fetchone(),
                ("uncertain", 1),
            )

    def test_sender_loop_delivers_online_then_graceful_shutdown_and_closes_transport(self):
        from itertools import count
        from unittest.mock import patch
        from job_watcher.infrastructure.runtime import _live_sender

        settings = self.setup_owner()
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "UPDATE bot_poll_state SET last_success_at=%s", (NOW + timedelta(minutes=1),)
            )

        class Stop:
            stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                self.stopped = True

        ticks = count()
        with HttpBotServer() as server:
            client = server.client()
            with (
                patch(
                    "job_watcher.telegram_bot.live_runtime.create_bot_client", return_value=client
                ),
                patch(
                    "job_watcher.infrastructure.runtime._clock",
                    side_effect=lambda: NOW + timedelta(seconds=next(ticks)),
                ),
            ):
                _live_sender(settings, Stop())
            self.assertEqual(len(server.messages), 2)
            self.assertIn("online", server.messages[0]["text"])
            self.assertIn("stopping", server.messages[1]["text"])

    def test_menu_registration_failure_does_not_block_successful_polling(self):
        from itertools import count
        from unittest.mock import patch
        from job_watcher.infrastructure.runtime import _live_poller

        settings = self.setup_owner()

        class Stop:
            waits = 0

            def is_set(self):
                return self.waits >= 2

            def wait(self, seconds):
                self.waits += 1

        ticks = count()
        with HttpBotServer() as server:
            server.menu_error = {"error_code": 403, "description": "private text must not escape"}
            with (
                patch(
                    "job_watcher.telegram_bot.live_runtime.create_bot_client",
                    return_value=server.client(),
                ),
                patch(
                    "job_watcher.infrastructure.runtime._clock",
                    side_effect=lambda: NOW + timedelta(seconds=next(ticks)),
                ),
            ):
                _live_poller(settings, Stop())
            self.assertEqual(server.poll_requests, 2)
            self.assertGreaterEqual(len(server.command_requests), 1)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT last_error_code,consecutive_failures FROM bot_poll_state"
                ).fetchone(),
                (None, 0),
            )

    def test_enabled_digest_status_shows_configured_days_time_and_next_planned_run(self):
        settings = self.setup_owner(
            match_thresholds={},
            digest_schedule={"enabled": True, "weekdays": [1, 5], "time": "10:30", "version": 2},
        )
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "INSERT INTO digest_schedule_state VALUES(true,2,'synthetic',%s)",
                (NOW + timedelta(days=1),),
            )
            persist_bot_update(conn, self.update(2, "/status"), settings.config, NOW)
            body = "\n".join(
                p[0]
                for p in conn.execute(
                    "SELECT body FROM outbound_parts WHERE bot_update_id=2 ORDER BY part_index"
                ).fetchall()
            )
            self.assertIn("Mon, Fri at 10:30 Asia/Yekaterinburg (v2)", body)
            self.assertIn("Next planned digest: 2026-11-18", body)


class SearchSettingsControlTests(ServiceCase):
    setup_owner = BotControlsTests.setup_owner
    update = BotControlsTests.update

    def callback(self, ident, data, message_id):
        return BotUpdate(
            update_id=ident,
            sender_id=123456,
            chat_id=123456,
            chat_type="private",
            message_id=message_id,
            callback_id=f"cb{ident}",
            callback_data=data,
        )

    def test_profile_buttons_store_settings_publish_snapshot_and_redraw_in_place(self):
        import json

        settings = self.setup_owner()
        config = settings.config
        profile = config.profiles[0]
        with self.role_connection("telegram_bot") as conn:
            self.assertTrue(persist_bot_update(conn, self.update(2, "/profiles"), config, NOW))
            body, markup = conn.execute(
                "SELECT body,reply_markup FROM outbound_parts WHERE bot_update_id=2"
            ).fetchone()
            self.assertIn("weight 1.0", body)
            buttons = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
            self.assertIn(f"s:pw:{profile.id}:-", buttons)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=7 WHERE bot_update_id=2"
            )
            press = self.callback(3, f"s:pw:{profile.id}:-", 7)
            self.assertTrue(persist_bot_update(conn, press, config, NOW))
            self.assertFalse(persist_bot_update(conn, press, config, NOW))
            revision, payload = conn.execute(
                "SELECT revision,payload FROM owner_search_settings"
            ).fetchone()
            self.assertEqual(revision, 1)
            self.assertEqual(payload["profiles"][profile.id]["weight"], "0.9")
            event = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='owner.search-settings.changed'"
            ).fetchone()[0]
            event = json.loads(bytes(event)) if not isinstance(event, dict) else event
            self.assertEqual(event["payload"]["revision"], 1)
            operation, target, body = conn.execute(
                """SELECT p.operation,t.telegram_message_id,p.body FROM outbound_parts p
                JOIN outbound_parts t ON t.part_id=p.target_part_id WHERE p.bot_update_id=3"""
            ).fetchone()
            self.assertEqual((operation, target), ("edit", 7))
            self.assertIn("weight 0.9", body)
            persist_bot_update(conn, self.callback(4, f"s:pt:{profile.id}", 7), config, NOW)
            body = conn.execute("SELECT body FROM outbound_parts WHERE bot_update_id=4").fetchone()[
                0
            ]
            self.assertIn("— off", body)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='owner.search-settings.changed'"
                ).fetchone()[0],
                2,
            )

    def test_location_panel_switches_to_remote_only(self):
        settings = self.setup_owner()
        config = settings.config
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, self.update(2, "/location"), config, NOW)
            self.assertIn(
                "remote + on-site",
                conn.execute("SELECT body FROM outbound_parts WHERE bot_update_id=2").fetchone()[0],
            )
            persist_bot_update(conn, self.callback(3, "s:lm:r", None), config, NOW)
            payload = conn.execute("SELECT payload FROM owner_search_settings").fetchone()[0]
            self.assertTrue(payload["location"]["remote_only"])
            operation, body = conn.execute(
                "SELECT operation,body FROM outbound_parts WHERE bot_update_id=3"
            ).fetchone()
            self.assertEqual(operation, "send")
            self.assertIn("Mode: remote only", body)
