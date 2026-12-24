from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from job_watcher.config_live import LiveConfig
from tests.live_helpers import live_config_data

NOW = datetime(2026, 10, 23, 6, tzinfo=UTC)


class RestrictedRaw:
    def __init__(self, ident, *, noforwards=False, ttl_period=None):
        self.id, self.noforwards, self.ttl_period = ident, noforwards, ttl_period

    @property
    def message(self):
        raise AssertionError("restricted body accessed")


class LiveReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_protected_source_is_refused_before_history_or_updates(self):
        import json
        from telethon.tl.types import Channel, ChatPhotoEmpty
        from job_watcher.telegram_reader.client import TelethonSourceClient, SourceError

        class Network:
            async def get_entity(self, address):
                return Channel(
                    id=123,
                    access_hash=42,
                    title="Synthetic",
                    photo=ChatPhotoEmpty(),
                    date=NOW,
                    noforwards=True,
                )

        config = live_config_data()
        config["sources"][0]["peer_id"] = None
        client = TelethonSourceClient(LiveConfig.model_validate_json(json.dumps(config)), Network())
        with self.assertRaises(SourceError) as raised:
            await client.resolve_source("@example")
        self.assertEqual(raised.exception.code, "source_protected")
        self.assertTrue(raised.exception.terminal)
        self.assertFalse(client.peers)

    def test_restricted_messages_are_filtered_before_body_access(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient

        client = TelethonSourceClient(self.config(), object())
        for raw in (RestrictedRaw(101, noforwards=True), RestrictedRaw(102, ttl_period=60)):
            with self.subTest(ident=raw.id):
                self.assertIsNone(client.message(-100123, raw))

    async def test_restricted_updates_never_enter_the_ingestion_queue(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient

        client = TelethonSourceClient(self.config(), object())
        client.peers[-100123] = object()
        for raw in (RestrictedRaw(101, noforwards=True), RestrictedRaw(102, ttl_period=60)):
            await client.capture_update(SimpleNamespace(chat_id=-100123, message=raw))
        self.assertTrue(client.updates.empty())

    async def test_history_and_edit_reads_omit_restricted_bodies_and_keep_ordinary_messages(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient

        ordinary = SimpleNamespace(id=102, message="Synthetic vacancy", date=NOW, edit_date=None)
        messages = [
            RestrictedRaw(101, noforwards=True),
            ordinary,
            RestrictedRaw(103, ttl_period=60),
        ]

        class Network:
            def iter_messages(self, peer, **kwargs):
                async def generate():
                    for raw in messages:
                        yield raw

                return generate()

            async def get_messages(self, peer, ids):
                return messages

        client = TelethonSourceClient(self.config(), Network())
        client.peers[-100123] = object()
        history = [page async for page in client.iter_history(-100123, 100, 103, 1)]
        self.assertEqual([[m.id for m in page] for page in history], [[102]])
        edits = await client.get_messages(-100123, [101, 102, 103])
        self.assertEqual([m.id for m in edits], [102])

    def config(self):
        import json

        return LiveConfig.model_validate_json(json.dumps(live_config_data()))

    def test_revision_order_rejects_stale_originals_and_requires_equal_time_refetch(self):
        from job_watcher.telegram_reader.live_repository import revision_action

        self.assertEqual(revision_action("old", NOW, "new", None), "stale")
        self.assertEqual(revision_action("old", NOW, "new", NOW), "refetch")
        self.assertEqual(revision_action("old", NOW, "new", NOW, authoritative=True), "changed")
        self.assertEqual(revision_action("old", NOW, "old", NOW), "duplicate")
        self.assertEqual(revision_action("old", NOW, "new", NOW + timedelta(seconds=1)), "changed")

    def test_session_lock_excludes_competing_reader_and_can_be_reacquired(self):
        from job_watcher.telegram_reader.auth import session_lock

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session"
            with session_lock(path):
                with self.assertRaises(ValueError):
                    with session_lock(path):
                        pass
            with session_lock(path):
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    def test_credentials_reject_unsafe_permissions_without_disclosure(self):
        from job_watcher.telegram_reader.auth import load_reader_credentials

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "keys.json"
            path.write_text('{"api_id":12345,"api_hash":"canary-secret"}')
            path.chmod(0o644)
            with self.assertRaises(ValueError) as raised:
                load_reader_credentials(path)
            self.assertNotIn("canary-secret", str(raised.exception))

    async def test_unlisted_updates_are_rejected_before_body_access(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient

        class Update:
            chat_id = 999

            @property
            def message(self):
                raise AssertionError("unlisted body accessed")

        client = TelethonSourceClient(self.config(), object())
        await client.capture_update(Update())
        self.assertTrue(client.updates.empty())

    async def test_resolved_identity_change_is_not_followed(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient, SourceError
        from telethon.tl.types import User

        class Network:
            async def get_entity(self, address):
                return User(id=999)

        client = TelethonSourceClient(self.config(), Network())
        with self.assertRaises(SourceError) as raised:
            await client.resolve_source("@example")
        self.assertEqual(raised.exception.code, "peer_changed")

    async def test_service_connect_does_not_interactively_log_in(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient, SourceError

        class Network:
            async def connect(self):
                pass

            async def is_user_authorized(self):
                return False

        with self.assertRaises(SourceError) as raised:
            await TelethonSourceClient(self.config(), Network()).connect()
        self.assertEqual(raised.exception.code, "auth_required")

    async def test_two_factor_requirement_reaches_interactive_authorization(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient
        from telethon import errors

        async def request():
            raise errors.SessionPasswordNeededError(request=None)

        with self.assertRaises(errors.SessionPasswordNeededError):
            await TelethonSourceClient(self.config(), object())._call(request)

    def test_channel_permalink_is_separate_from_external_application_candidates(self):
        from types import SimpleNamespace
        from job_watcher.telegram_reader.client import TelethonSourceClient

        client = TelethonSourceClient(self.config(), object())
        raw = SimpleNamespace(
            id=101,
            message="Apply: https://careers.example.test/jobs/42",
            date=NOW,
            edit_date=None,
            entities=[],
            reply_markup=None,
        )
        message = client.message(-100123, raw)
        self.assertEqual(message.publication_url, "https://t.me/example/101")
        self.assertEqual(message.links, ["https://careers.example.test/jobs/42"])

    async def test_configured_but_unverified_peer_is_filtered_before_body_access(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient

        class Update:
            chat_id = -100123

            @property
            def message(self):
                raise AssertionError("unverified body accessed")

        client = TelethonSourceClient(self.config(), object())
        await client.capture_update(Update())
        self.assertTrue(client.updates.empty())

    async def test_resolved_regular_user_is_not_accepted_as_a_bot_dialog(self):
        import json
        from telethon.tl.types import User
        from job_watcher.telegram_reader.client import TelethonSourceClient, SourceError

        config = LiveConfig.model_validate_json(
            json.dumps(
                live_config_data(
                    sources=[
                        {
                            "id": "allowed",
                            "type": "telegram",
                            "address": "@example",
                            "peer_id": 123999,
                            "collection_reviewed": True,
                        }
                    ]
                )
            )
        )

        class Network:
            async def get_entity(self, address):
                return User(id=123999, bot=False)

        with self.assertRaises(SourceError) as raised:
            await TelethonSourceClient(config, Network()).resolve_source("@example")
        self.assertEqual(raised.exception.code, "source_type_unsupported")

    async def test_deleted_message_placeholder_is_unavailable_not_an_empty_edit(self):
        from job_watcher.telegram_reader.client import TelethonSourceClient
        from telethon.tl.types import MessageEmpty, PeerChannel

        class Network:
            async def get_messages(self, peer, ids):
                return [MessageEmpty(id=101, peer_id=PeerChannel(123))]

        client = TelethonSourceClient(self.config(), Network())
        client.peers[-100123] = object()
        self.assertEqual(await client.get_messages(-100123, [101]), [])
