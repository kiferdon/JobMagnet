from datetime import UTC, datetime, timedelta

from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = datetime(2026, 10, 23, 6, tzinfo=UTC)


class LiveReaderIntegrationTests(ServiceCase):
    def test_flooded_scan_yields_next_turn_without_reconnecting(self):
        import asyncio
        from threading import Event

        from job_watcher.telegram_reader.client import SourceError
        from job_watcher.telegram_reader.live import run_reader
        from tests.live_helpers import live_config_data

        original = live_config_data()["sources"][0]
        second = dict(original, id="second", peer_id=-100456, address="@another")
        settings = make_live_settings(
            self,
            "telegram_reader",
            sources=[original, second],
            reader_enabled=True,
            reader_credentials_file="/private/reader.json",
        )
        stop = Event()
        scanned = []
        connects = []

        class Client:
            async def connect(self):
                connects.append(True)

            def cooldown_seconds(self):
                # The transport unit test checks denial before expiry.
                return 0

            async def resolve_source(self, address):
                return {
                    original["address"]: original["peer_id"],
                    second["address"]: second["peer_id"],
                }[address]

            async def latest_message_id(self, peer):
                scanned.append(peer)
                if peer == original["peer_id"]:
                    raise SourceError("flood_wait", retry_after=121)
                stop.set()
                return 10

            async def incoming_updates(self):
                while True:
                    yield await asyncio.Future()

        async def run():
            await asyncio.wait_for(run_reader(settings, Client(), stop), 5)

        asyncio.run(run())
        self.assertEqual(connects, [True])
        self.assertEqual(scanned, [original["peer_id"], second["peer_id"]])
        with self.role_connection("telegram_reader") as conn:
            rows = conn.execute(
                "SELECT source_id,initialized,consecutive_failures FROM telegram_source_state ORDER BY source_id"
            ).fetchall()
        self.assertEqual(rows, [("allowed", False, 1), ("second", True, 0)])

    def test_daily_scan_incident_is_delivered_once_and_recovery_is_silent(self):
        from job_watcher.contracts.events import decode_event
        from job_watcher.contracts.incidents import READER_SCAN_ROUTE
        from job_watcher.infrastructure.runtime import reader_startup_delay
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.telegram_reader.client import SourceError
        from job_watcher.telegram_reader.incidents import check_scan_health
        from job_watcher.telegram_reader.live import persist_cooldown

        settings = make_live_settings(self, "telegram_reader")
        stale_at = NOW
        early = NOW - timedelta(hours=2)
        persist_cooldown(settings, SourceError("flood_wait", 121, premium=True), stale_at)
        self.assertEqual(
            reader_startup_delay(settings, stale_at + timedelta(seconds=120)), (1, "flood_wait")
        )
        self.assertEqual(
            reader_startup_delay(settings, stale_at + timedelta(seconds=121)), (0, None)
        )
        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
            conn.execute("UPDATE telegram_source_state SET last_success_at=%s", (early,))
            self.assertFalse(check_scan_health(conn, settings.config, early))
            self.assertTrue(check_scan_health(conn, settings.config, stale_at))
            self.assertFalse(
                check_scan_health(conn, settings.config, stale_at + timedelta(seconds=1))
            )
            self.assertFalse(check_scan_health(conn, settings.config, stale_at + timedelta(days=1)))
            recovered_at = stale_at + timedelta(days=2)
            conn.execute("UPDATE telegram_source_state SET last_success_at=%s", (recovered_at,))
            self.assertFalse(check_scan_health(conn, settings.config, recovered_at))
            self.assertFalse(check_scan_health(conn, settings.config, recovered_at))
            self.assertIsNone(
                conn.execute("SELECT incident_started_at FROM reader_scan_health").fetchone()[0]
            )
            events = [
                decode_event(bytes(row[0]), READER_SCAN_ROUTE)
                for row in conn.execute(
                    "SELECT body FROM outbox WHERE routing_key=%s ORDER BY created_at",
                    (READER_SCAN_ROUTE,),
                ).fetchall()
            ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload.wait_seconds, 121)
        self.assertEqual(events[0].payload.retry_at, stale_at + timedelta(seconds=121))
        self.assertEqual(events[0].payload.codes, ["flood_premium_wait"])
        bot = LiveNotificationProcessor(make_live_settings(self, "telegram_bot").config)
        with self.role_connection("telegram_bot") as conn:
            for event in [*events, *events]:
                bot.handle(conn, event)
            bodies = [row[0] for row in conn.execute("SELECT body FROM outbound_parts").fetchall()]
        self.assertEqual(len(bodies), 1)
        self.assertTrue(any("121 seconds" in body for body in bodies))

    def message(self, ident=101, **changes):
        from job_watcher.telegram_reader.client import TelegramMessage

        value = dict(
            id=ident,
            peer_id=-100123,
            text="Role: C++ engineer",
            published_at=NOW,
            edited_at=None,
            links=[],
        )
        value.update(changes)
        return TelegramMessage(**value)

    def init_source(self, conn, baseline=100):
        from job_watcher.telegram_reader.live_repository import initialize_source

        source = make_live_settings(self, "telegram_reader").config.sources[0]
        initialize_source(conn, source, baseline, NOW)

    def test_live_high_id_does_not_skip_lower_history_and_replay_is_duplicate_free(self):
        from job_watcher.telegram_reader.live_repository import ingest_message, persist_history_page

        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
            ingest_message(conn, "allowed", self.message(105), NOW)
            self.assertEqual(
                conn.execute("SELECT history_cursor FROM telegram_source_state").fetchone()[0], 100
            )
            persist_history_page(
                conn, "allowed", [self.message(i) for i in range(101, 106)], 105, NOW
            )
            persist_history_page(
                conn, "allowed", [self.message(i) for i in range(101, 106)], 105, NOW
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 5)
            self.assertEqual(
                conn.execute("SELECT history_cursor FROM telegram_source_state").fetchone()[0], 105
            )

    def test_baseline_and_unknown_peer_never_persist_body(self):
        from job_watcher.telegram_reader.live_repository import ingest_message

        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
            self.assertFalse(ingest_message(conn, "allowed", self.message(100), NOW).created)
            with self.assertRaises(ValueError):
                ingest_message(conn, "allowed", self.message(peer_id=999), NOW)
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 0)

    def test_revision_conflict_refetch_and_stale_replay(self):
        from job_watcher.telegram_reader.live_repository import ingest_message, NeedsRefetch

        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
            ingest_message(conn, "allowed", self.message(edited_at=NOW), NOW)
            changed = self.message(text="Role: senior engineer", edited_at=NOW)
            with self.assertRaises(NeedsRefetch):
                ingest_message(conn, "allowed", changed, NOW)
            ingest_message(conn, "allowed", changed, NOW, authoritative=True)
            ingest_message(conn, "allowed", self.message(), NOW)
            self.assertEqual(
                conn.execute("SELECT source_revision FROM publication_heads").fetchone()[0], 2
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

    def test_page_rollback_preserves_cursor_and_event_atomicity(self):
        from job_watcher.telegram_reader.live_repository import persist_history_page

        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
        with self.assertRaises(RuntimeError):
            with self.role_connection("telegram_reader") as conn:
                persist_history_page(conn, "allowed", [self.message()], 101, NOW)
                raise RuntimeError("synthetic database transaction interruption")
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT history_cursor FROM telegram_source_state").fetchone()[0], 100
            )
            persist_history_page(conn, "allowed", [self.message()], 101, NOW)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

    def test_invalid_publication_is_quarantined_before_history_advances(self):
        from job_watcher.telegram_reader.live_repository import persist_history_page

        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
            bad = self.message().model_copy(update={"text": "x" * 500001})
            persist_history_page(conn, "allowed", [bad], 101, NOW)
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT history_cursor FROM telegram_source_state").fetchone()[0], 101
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_history_scan_recovers_after_library_has_already_observed_high_id(self):
        import asyncio
        from job_watcher.telegram_reader.live import scan_source

        settings = make_live_settings(self, "telegram_reader")
        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
        messages = [self.message(i) for i in range(101, 106)]

        class Client:
            async def latest_message_id(self, peer):
                return 105

            async def iter_history(self, peer, after_id, through_id, page_size):
                self_after = after_id
                if self_after != 100:
                    raise AssertionError("library position incorrectly replaced durable cursor")
                yield messages

        self.assertEqual(asyncio.run(scan_source(settings, Client(), "allowed", NOW)), 5)
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT history_cursor FROM telegram_source_state").fetchone()[0], 105
            )

    def test_interrupted_history_scan_resumes_from_last_committed_page(self):
        import asyncio
        from job_watcher.telegram_reader.live import scan_source
        from job_watcher.telegram_reader.client import SourceError

        settings = make_live_settings(self, "telegram_reader")
        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
        messages = [self.message(i) for i in range(101, 106)]

        class Interrupted:
            async def latest_message_id(self, peer):
                return 105

            async def iter_history(self, peer, after_id, through_id, page_size):
                yield messages[:2]
                raise SourceError("source_disconnected")

        with self.assertRaises(SourceError):
            asyncio.run(scan_source(settings, Interrupted(), "allowed", NOW))

        class Recovered:
            async def latest_message_id(self, peer):
                return 105

            async def iter_history(self, peer, after_id, through_id, page_size):
                if after_id != 102:
                    raise AssertionError("committed page progress lost")
                yield messages[2:]

        asyncio.run(scan_source(settings, Recovered(), "allowed", NOW))
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 5)

    def test_first_connection_floodwait_survives_restart_without_early_request(self):
        import asyncio
        from job_watcher.telegram_reader.live import scan_source, persist_source_failure
        from job_watcher.telegram_reader.client import SourceError

        settings = make_live_settings(self, "telegram_reader")
        source = settings.config.sources[0]
        persist_source_failure(settings, source, SourceError("flood_wait", retry_after=121), NOW)

        class TooEarly:
            async def latest_message_id(self, peer):
                raise AssertionError("FloodWait ignored")

        self.assertEqual(
            asyncio.run(scan_source(settings, TooEarly(), "allowed", NOW + timedelta(seconds=120))),
            0,
        )
        with self.role_connection("telegram_reader") as conn:
            row = conn.execute(
                "SELECT next_retry_at,last_error_code,initialized FROM telegram_source_state"
            ).fetchone()
            self.assertEqual(row, (NOW + timedelta(seconds=121), "flood_wait", False))

    def test_invalid_live_update_is_quarantined_without_crashing_receiver(self):
        import asyncio
        from job_watcher.telegram_reader.live import ingest_update

        settings = make_live_settings(self, "telegram_reader")
        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
        bad = self.message().model_copy(update={"text": "x" * 500001})
        asyncio.run(ingest_update(settings, object(), bad, NOW))
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 0)

    def test_unavailable_edit_targets_are_visible_without_fabricating_revisions(self):
        import asyncio
        from job_watcher.telegram_reader.live import reconcile_edits
        from job_watcher.telegram_reader.live_repository import ingest_message

        settings = make_live_settings(self, "telegram_reader")
        with self.role_connection("telegram_reader") as conn:
            self.init_source(conn)
            ingest_message(conn, "allowed", self.message(), NOW)

        class Missing:
            async def get_messages(self, peer, ids):
                return []

        asyncio.run(reconcile_edits(settings, Missing(), "allowed", NOW))
        with self.role_connection("telegram_reader") as conn:
            self.assertTrue(
                conn.execute("SELECT unavailable FROM telegram_message_state").fetchone()[0]
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
