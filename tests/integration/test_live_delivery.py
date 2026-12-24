from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread
from urllib.request import Request, urlopen

from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.api import BotIdentity, BotUpdate, SendResult
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings, make_live_evaluation, live_evaluation_event

NOW = datetime(2026, 10, 23, 6, tzinfo=UTC)


class GoodClient:
    def __init__(self):
        self.messages = []

    def get_me(self):
        return BotIdentity(id=987654)

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text))
        return SendResult(len(self.messages) + 100)


class LiveDeliveryIntegrationTests(ServiceCase):
    def test_html_mode_is_stored_with_claim_and_kept_on_uncertain_retry(self):
        from job_watcher.telegram_bot.delivery import mark_part_outcome, SendOutcome

        settings, _ = self.prepare()
        with self.role_connection("telegram_bot") as conn:
            first = claim_part(conn, NOW, settings.config)
            self.assertEqual(first.parse_mode, "HTML")
            self.assertIn("<b>", first.body)
            self.assertNotIn("[", first.body.splitlines()[0])
            mark_part_outcome(conn, first, SendOutcome(kind="uncertain"), NOW, settings.config)
        with self.role_connection("telegram_bot") as conn:
            retry = claim_part(conn, NOW + timedelta(seconds=2), settings.config)
            self.assertEqual(retry.parse_mode, first.parse_mode)
            self.assertEqual(retry.body, first.body)

    def test_attempt_observer_sees_committed_failure_and_confirmed_recovery(self):
        from job_watcher.telegram_bot.delivery import send_once
        from job_watcher.telegram_bot.api import BotApiError

        settings, _ = self.prepare()

        class Failing(GoodClient):
            def send_message(self, *args, **kwargs):
                raise BotApiError(
                    "transport_failure",
                    "uncertain",
                    reason="tls_handshake_timeout",
                    operation="sendMessage",
                )

        outcomes = []

        def observe(error):
            with self.role_connection("telegram_bot") as conn:
                state = conn.execute(
                    "SELECT state FROM outbound_parts WHERE purpose='alert'"
                ).fetchone()[0]
            outcomes.append((error.reason if error else None, state))

        self.assertTrue(send_once(settings, Failing(), lambda: NOW, on_outcome=observe))
        self.assertEqual(outcomes, [("tls_handshake_timeout", "uncertain")])
        self.assertFalse(send_once(settings, GoodClient(), lambda: NOW, on_outcome=observe))
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(
            send_once(
                settings, GoodClient(), lambda: NOW + timedelta(seconds=5), on_outcome=observe
            )
        )
        self.assertEqual(outcomes[-1], (None, "sent"))

    def test_unattempted_snapshot_waits_for_current_profile_evaluation_after_config_change(self):
        from scripts.prepare_live_runtime import scoped_configurations
        from job_watcher.config_live import LiveConfig
        from job_watcher.contracts.live import EvaluationV2

        settings, delivery_id = self.prepare()
        master = settings.config.model_copy(
            update={"profiles": [settings.config.profiles[0].model_copy(update={"version": 2})]}
        )
        current = LiveConfig.model_validate_json(
            json.dumps(scoped_configurations(master)["telegram_bot"])
        )
        with self.role_connection("telegram_bot") as conn:
            self.assertIsNone(claim_part(conn, NOW, current))
            self.assertEqual(
                conn.execute(
                    "SELECT attempt_count FROM outbound_parts WHERE purpose='alert'"
                ).fetchone()[0],
                0,
            )
            previous = EvaluationV2.model_validate_json(
                json.dumps(conn.execute("SELECT payload FROM evaluations").fetchone()[0])
            )
            updated = previous.model_copy(
                update={
                    "vacancy_version": 2,
                    "profile_results": [
                        previous.profile_results[0].model_copy(update={"profile_version": 2})
                    ],
                }
            )
            LiveNotificationProcessor(current).handle(conn, live_evaluation_event(updated))
            claim = claim_part(conn, NOW, current)
            self.assertEqual(claim.delivery_id, delivery_id)
            self.assertEqual(claim.attempt, 1)

    def test_started_snapshot_keeps_its_selected_profile_version_after_config_change(self):
        from scripts.prepare_live_runtime import scoped_configurations
        from job_watcher.config_live import LiveConfig

        settings, delivery_id = self.prepare(long=True)
        with self.role_connection("telegram_bot") as conn:
            first = claim_part(conn, NOW, settings.config)
            complete_part(conn, first, 100, NOW)
            master = settings.config.model_copy(
                update={"profiles": [settings.config.profiles[0].model_copy(update={"version": 2})]}
            )
            current = LiveConfig.model_validate_json(
                json.dumps(scoped_configurations(master)["telegram_bot"])
            )
            second = claim_part(conn, NOW, current)
            self.assertEqual(second.delivery_id, delivery_id)
            self.assertEqual(second.part_index, 1)

    def delivery_settings(self):
        return make_live_settings(
            self, "telegram_bot", notifications_enabled=True, notification_bot_id=987654
        )

    def prepare(self, *, long=False):
        settings = self.delivery_settings()
        evaluation = make_live_evaluation()
        if long:
            evaluation = evaluation.model_copy(
                update={"facts": evaluation.facts.model_copy(update={"company": "😀" * 2500})}
            )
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
                settings.config,
                NOW,
            )
            control = claim_part(conn, NOW, settings.config)
            complete_part(conn, control, 1, NOW)
            LiveNotificationProcessor(settings.config).handle(
                conn, live_evaluation_event(evaluation)
            )
            delivery_id = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE transport='telegram'"
            ).fetchone()[0]
        return settings, delivery_id

    def test_network_call_observes_committed_claim_and_confirmed_parts_are_not_resent(self):
        from job_watcher.telegram_bot.delivery import send_once

        settings, delivery_id = self.prepare()
        case = self

        class Client(GoodClient):
            def send_message(self, chat_id, text, **kwargs):
                with case.role_connection("telegram_bot") as conn:
                    row = conn.execute(
                        "SELECT state FROM outbound_parts WHERE purpose='alert' FOR UPDATE NOWAIT"
                    ).fetchone()
                    if row[0] != "sending":
                        raise AssertionError("request happened before durable claim")
                return super().send_message(chat_id, text)

        client = Client()
        self.assertTrue(send_once(settings, client, lambda: NOW))
        self.assertFalse(send_once(settings, client, lambda: NOW + timedelta(seconds=2)))
        self.assertEqual(len(client.messages), 1)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT telegram_message_id FROM outbound_parts WHERE purpose='alert'"
                ).fetchone()[0],
                101,
            )

    def test_quiet_hours_do_not_consume_attempts_but_owner_controls_still_reply(self):
        from job_watcher.telegram_bot.delivery import send_once

        settings, delivery_id = self.prepare()
        night = NOW.replace(hour=18, minute=30)
        client = GoodClient()
        self.assertFalse(send_once(settings, client, lambda: night))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT attempt_count FROM outbound_parts WHERE purpose='alert'"
                ).fetchone()[0],
                0,
            )
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=2,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/status",
                ),
                settings.config,
                night,
            )
        self.assertTrue(send_once(settings, client, lambda: night))
        self.assertEqual(len(client.messages), 1)
        self.assertTrue(send_once(settings, client, lambda: NOW + timedelta(days=1, hours=-3)))

    def test_quiet_hours_start_between_parts_and_resume_does_not_override_them(self):
        from job_watcher.telegram_bot.delivery import send_once

        settings, delivery_id = self.prepare(long=True)
        client = GoodClient()
        self.assertTrue(
            send_once(settings, client, lambda: NOW.replace(hour=17, minute=59, second=59))
        )
        night = NOW.replace(hour=18, minute=30)
        with self.role_connection("telegram_bot") as conn:
            conn.execute("UPDATE bot_control SET paused=true")
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=2,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/resume",
                ),
                settings.config,
                night,
            )
        self.assertTrue(send_once(settings, client, lambda: night))  # explicit command reply
        self.assertFalse(send_once(settings, client, lambda: night + timedelta(seconds=2)))
        self.assertEqual(len(client.messages), 2)
        self.assertTrue(send_once(settings, client, lambda: NOW + timedelta(days=1, hours=-3)))

    def test_rate_limit_cooldown_is_global_and_survives_a_new_sender(self):
        from job_watcher.telegram_bot.delivery import send_once
        from job_watcher.telegram_bot.api import BotApiError

        settings, delivery_id = self.prepare()

        class Limited(GoodClient):
            def send_message(self, chat_id, text, **kwargs):
                raise BotApiError("rate_limited", "rate_limited", 90)

        self.assertTrue(send_once(settings, Limited(), lambda: NOW))
        later = GoodClient()
        self.assertFalse(send_once(settings, later, lambda: NOW + timedelta(seconds=89)))
        self.assertTrue(send_once(settings, later, lambda: NOW + timedelta(seconds=90)))
        self.assertEqual(len(later.messages), 1)

    def test_crash_after_request_start_recovers_uncertain_then_retries(self):
        from job_watcher.telegram_bot.delivery import recover_sending_parts, send_once

        settings, delivery_id = self.prepare()
        with self.role_connection("telegram_bot") as conn:
            claim_part(conn, NOW, settings.config)
        with self.role_connection("telegram_bot") as conn:
            recover_sending_parts(conn, NOW + timedelta(seconds=61), settings.config)
            self.assertEqual(
                conn.execute("SELECT state FROM outbound_parts WHERE purpose='alert'").fetchone()[
                    0
                ],
                "uncertain",
            )
        client = GoodClient()
        self.assertTrue(send_once(settings, client, lambda: NOW + timedelta(seconds=62)))
        self.assertEqual(len(client.messages), 1)

    def test_exhaustion_publishes_error_and_explicit_replay_preserves_attempt_audit(self):
        from job_watcher.telegram_bot.delivery import send_once, replay_delivery
        from job_watcher.telegram_bot.api import BotApiError

        settings, delivery_id = self.prepare()
        settings = settings.model_copy(
            update={
                "config": settings.config.model_copy(
                    update={
                        "retry": settings.config.retry.model_copy(
                            update={"max_attempts": 1, "delays_seconds": []}
                        )
                    }
                )
            }
        )

        class Failed(GoodClient):
            def send_message(self, chat_id, text, **kwargs):
                raise BotApiError("transport_failure", "uncertain")

        self.assertTrue(send_once(settings, Failed(), lambda: NOW))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT state FROM outbound_parts WHERE purpose='alert'").fetchone()[
                    0
                ],
                "failed",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='processing.failed'"
                ).fetchone()[0],
                1,
            )
            self.assertTrue(replay_delivery(conn, delivery_id, NOW + timedelta(seconds=2)))
        self.assertTrue(send_once(settings, GoodClient(), lambda: NOW + timedelta(seconds=2)))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_attempts a JOIN outbound_parts p USING(part_id) WHERE p.purpose='alert'"
                ).fetchone()[0],
                2,
            )

    def test_destination_change_suspends_pending_private_content(self):
        from job_watcher.telegram_bot.delivery import send_once

        settings, delivery_id = self.prepare()
        settings = settings.model_copy(
            update={"config": settings.config.model_copy(update={"destination_chat_id": 999})}
        )
        client = GoodClient()
        with self.assertRaises(ValueError):
            send_once(settings, client, lambda: NOW)
        self.assertEqual(client.messages, [])

    def test_http_accept_then_drop_records_ambiguity_and_allows_rare_duplicate(self):
        from job_watcher.telegram_bot.delivery import send_once
        from job_watcher.telegram_bot.api import BotApiClient

        settings, delivery_id = self.prepare()
        accepted = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/getMe"):
                    result = {"id": 987654, "is_bot": True, "username": "ExampleBot"}
                else:
                    accepted.append(body)
                    if len(accepted) == 1:
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                    result = {"message_id": 42, "chat": {"id": 123456, "type": "private"}}
                data = json.dumps({"ok": True, "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

        def transport(request, timeout):
            path = request.full_url.split("api.telegram.org", 1)[1]
            return urlopen(
                Request(
                    "http://127.0.0.1:" + str(server.server_port) + path,
                    data=request.data,
                    headers=dict(request.header_items()),
                    method="POST",
                ),
                timeout=timeout,
            )

        client = BotApiClient("987654:synthetic-secret-not-real", transport=transport)
        self.assertTrue(send_once(settings, client, lambda: NOW))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT state FROM outbound_parts WHERE purpose='alert'").fetchone()[
                    0
                ],
                "uncertain",
            )
        self.assertTrue(send_once(settings, client, lambda: NOW + timedelta(seconds=2)))
        self.assertEqual(len(accepted), 2)
        self.assertEqual(accepted[0], accepted[1])

    def test_single_sender_lock_prevents_a_second_request_while_first_is_in_flight(self):
        from job_watcher.telegram_bot.delivery import send_once

        settings, delivery_id = self.prepare(long=True)
        other = GoodClient()
        case = self

        class First(GoodClient):
            def send_message(self, chat_id, text, **kwargs):
                case.assertFalse(send_once(settings, other, lambda: NOW))
                return super().send_message(chat_id, text)

        first = First()
        self.assertTrue(send_once(settings, first, lambda: NOW))
        self.assertEqual(len(first.messages), 1)
        self.assertEqual(other.messages, [])

    def test_permanent_auth_failure_blocks_other_pending_commands_without_losing_them(self):
        from job_watcher.telegram_bot.delivery import send_once
        from job_watcher.telegram_bot.api import BotApiError

        settings, delivery_id = self.prepare()

        class Unauthorized(GoodClient):
            def send_message(self, chat_id, text, **kwargs):
                raise BotApiError("unauthorized", "permanent")

        self.assertTrue(send_once(settings, Unauthorized(), lambda: NOW))
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=2,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/status",
                ),
                settings.config,
                NOW,
            )
        later = GoodClient()
        self.assertFalse(send_once(settings, later, lambda: NOW + timedelta(seconds=2)))
        self.assertEqual(later.messages, [])
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT blocked_code FROM bot_send_state").fetchone()[0],
                "unauthorized",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE purpose='control' AND state='pending'"
                ).fetchone()[0],
                1,
            )
