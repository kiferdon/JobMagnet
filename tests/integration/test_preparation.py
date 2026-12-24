"""Real bot-owned callbacks, selectors and immutable preparation sessions."""

from datetime import timedelta
from psycopg.types.json import Jsonb
from tests.integration import test_digests as digest_helpers
from tests.integration.test_digests import scored, NOW
from tests.integration.support import ServiceCase
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update


class PreparationTests(ServiceCase):
    prepare = digest_helpers.DigestDatabaseTests.prepare
    accept = digest_helpers.DigestDatabaseTests.accept

    # Inherit helpers, not the digest regression suite.
    def callback(self, token, number=3, **updates):
        return BotUpdate(
            update_id=number,
            sender_id=123456,
            chat_id=123456,
            chat_type="private",
            callback_id=str(number),
            callback_data=token,
            **updates,
        )

    def setup_selection(self, conn, config, catalog=None):
        from job_watcher.telegram_bot.preparation_repository import plan_selector_parts

        value = scored("0.7")
        value = value.model_copy(
            update={"facts": value.facts.model_copy(update={"title": "C++ engineer"})}
        )
        self.accept(conn, config, value)
        catalog = catalog or [
            dict(
                template_id="cpp-en",
                version=4,
                market="international",
                language="en",
            )
        ]
        conn.execute(
            "INSERT INTO resume_catalog VALUES(%s,%s,%s)", (config.owner_id, Jsonb(catalog), NOW)
        )
        from job_watcher.contracts.applications import ApplicationContext, source_content_reference

        context = ApplicationContext(
            vacancy_id=value.vacancy_id,
            vacancy_version=1,
            content=source_content_reference("C++ job", "https://hirify.me/jobs/42"),
            fetched_at=NOW,
        )
        conn.execute(
            "INSERT INTO application_contexts VALUES(%s,%s,%s)",
            (value.vacancy_id, 1, Jsonb(context.model_dump(mode="json"))),
        )
        conn.execute("INSERT INTO bot_updates VALUES(2,'digest',%s)", (NOW,))
        parts = plan_selector_parts(
            conn,
            {"members": [value.model_dump(mode="json")]},
            config,
            NOW,
            manual=True,
            bot_update_id=2,
        )
        token = conn.execute(
            "SELECT reply_markup FROM outbound_parts WHERE part_id=%s", (parts[0],)
        ).fetchone()[0]["inline_keyboard"][0][0]["callback_data"]
        return value, parts[0], token

    def test_restart_and_rerank_keep_original_selection_and_repeat_click_one_session(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, part, token = self.setup_selection(conn, config)
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, scored("0.95", vacancy_id=value.vacancy_id, version=2))
            self.assertTrue(persist_bot_update(conn, self.callback(token), config, NOW))
            self.assertTrue(persist_bot_update(conn, self.callback(token, 4), config, NOW))
            row = conn.execute(
                "SELECT vacancy_id,vacancy_version FROM preparation_sessions"
            ).fetchall()
            self.assertEqual(row, [(value.vacancy_id, 1)])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE purpose='preparation'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)

    def test_forged_wrong_owner_wrong_chat_and_duplicate_generate_are_safe(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, config)
            self.assertFalse(persist_bot_update(conn, self.callback("a:forged"), config, NOW))
            wrong = self.callback(token, 4).model_copy(update={"sender_id": 999})
            self.assertFalse(persist_bot_update(conn, wrong, config, NOW))
            wrong = self.callback(token, 5).model_copy(update={"chat_id": 999})
            self.assertFalse(persist_bot_update(conn, wrong, config, NOW))
            persist_bot_update(conn, self.callback(token, 6), config, NOW)
            session = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0]
            from job_watcher.telegram_bot.preparation_repository import request_draft

            one = request_draft(conn, session, config, NOW)
            two = request_draft(conn, session, config, NOW + timedelta(seconds=1))
            self.assertEqual(one.job_id, two.job_id)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='application.draft.requested'"
                ).fetchone()[0],
                1,
            )

    def test_recovery_recreates_anchor_without_generation(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, config)
            persist_bot_update(conn, self.callback(token), config, NOW)
            short = conn.execute("SELECT short_id FROM preparation_sessions").fetchone()[0]
            update = BotUpdate(
                update_id=4,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                text="/prepare " + short,
            )
            self.assertTrue(persist_bot_update(conn, update, config, NOW))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE purpose='preparation'"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='application.draft.requested'"
                ).fetchone()[0],
                0,
            )

    def test_latest_version_is_an_explicit_new_selection(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, _, token = self.setup_selection(conn, config)
            persist_bot_update(conn, self.callback(token), config, NOW)
            self.accept(conn, config, scored("0.9", vacancy_id=value.vacancy_id, version=2))
            session = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0]
            from job_watcher.telegram_bot.preparation_repository import plan_preparation_update

            plan_preparation_update(conn, session, config, NOW)
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE action='latest'"
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 4), config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT vacancy_version FROM preparation_sessions ORDER BY vacancy_version"
                ).fetchall(),
                [(1,), (2,)],
            )

    def test_language_switch_keeps_the_same_template_variant(self):
        catalog = [
            dict(template_id="cpp", version=2, language="en"),
            dict(template_id="cpp", version=2, language="ru"),
            dict(template_id="cpp-ru", version=6, language="ru"),
        ]
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, config, catalog)
            persist_bot_update(conn, self.callback(token), config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT language,template_id,template_version FROM preparation_sessions"
                ).fetchone(),
                ("en", "cpp", 2),
            )
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE action='language' AND target->>'language'='ru'"
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 4), config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT language,template_id,template_version FROM preparation_sessions"
                ).fetchone(),
                ("ru", "cpp", 2),
            )

    def test_one_button_per_template_and_marks_for_template_and_language(self):
        catalog = [
            dict(template_id="gamedev", version=3, language="en"),
            dict(template_id="gamedev", version=3, language="ru"),
            dict(template_id="hft", version=3, language="en"),
        ]
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, config, catalog)
            persist_bot_update(conn, self.callback(token), config, NOW)
            session_id = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0]
            conn.execute(
                "UPDATE preparation_sessions SET template_id='gamedev',template_version=3,language='ru' WHERE session_id=%s",
                (session_id,),
            )
            from job_watcher.telegram_bot.preparation_repository import (
                session_keyboard,
                session_row,
            )

            keyboard = session_keyboard(
                conn, session_row(conn, session_id, config), config, NOW, selection_only=True
            )
            labels = [button["text"] for row in keyboard["inline_keyboard"] for button in row]
            self.assertEqual(labels, ["✓ gamedev", "hft", "English", "✓ Русский"])
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE action='template' AND target->>'template_id'='hft'"
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 4), config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT language,template_id,template_version FROM preparation_sessions"
                ).fetchone(),
                ("en", "hft", 3),
            )

    def test_unsupported_language_clears_template_and_requires_selection(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, config)
            persist_bot_update(conn, self.callback(token), config, NOW)
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE action='language' AND target->>'language'='ru'"
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 4), config, NOW)
            self.assertEqual(
                conn.execute("SELECT language,template_id FROM preparation_sessions").fetchone(),
                ("ru", None),
            )
            from job_watcher.telegram_bot.preparation_repository import request_draft

            with self.assertRaisesRegex(ValueError, "choose_supported"):
                request_draft(
                    conn,
                    conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0],
                    config,
                    NOW,
                )
