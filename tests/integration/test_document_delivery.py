"""Results survive event reordering and Telegram failures without regenerating."""

from datetime import timedelta
from uuid import uuid4
from tests.integration import test_preparation as helpers
from tests.integration.support import ServiceCase
from tests.integration.test_digests import NOW
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.contracts.applications import DraftProgress, DraftCompleted, ArtifactMetadata
from job_watcher.contracts.events import EventEnvelope


class DocumentDeliveryTests(ServiceCase):
    prepare = helpers.PreparationTests.prepare
    accept = helpers.PreparationTests.accept
    setup_selection = helpers.PreparationTests.setup_selection
    callback = helpers.PreparationTests.callback

    def seed_job(self, conn, config):
        _, _, token = self.setup_selection(conn, config)
        persist_bot_update(conn, self.callback(token), config, NOW)
        session = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0]
        from job_watcher.telegram_bot.preparation_repository import request_draft

        request = request_draft(conn, session, config, NOW)
        conn.execute(
            "UPDATE outbound_parts SET state='sent',telegram_message_id=10 WHERE purpose!='preparation'"
        )
        anchor = claim_part(conn, NOW, config)
        complete_part(conn, anchor, 20, NOW)
        return request

    def completed(self, request, version=4):
        identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
        artifacts = [
            ArtifactMetadata(
                artifact_id=uuid4(),
                owner_id=request.owner_id,
                job_id=request.job_id,
                kind=kind,
                sha256="0" * 64,
                size_bytes=10,
                filename="CV.pdf" if kind == "pdf" else "CV.zip",
                created_at=NOW,
            )
            for kind in ("pdf", "latex")
        ]
        return DraftCompleted(
            **identity,
            state_version=version,
            artifacts=artifacts,
            changes=["Highlighted C++"],
            unsupported_requirements=["No confirmed HFT evidence"],
        )

    def ingest(self, conn, config, payload):
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        LiveNotificationProcessor(config).handle(
            conn,
            EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=payload.job_id,
                payload=payload,
            ),
        )

    def test_out_of_order_progress_coalesces_and_completion_plans_one_pdf(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            self.ingest(conn, config, DraftProgress(**identity, state_version=3, state="compiling"))
            self.ingest(conn, config, DraftProgress(**identity, state_version=2, state="tailoring"))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='edit' AND state='pending'"
                ).fetchone()[0],
                1,
            )
            result = self.completed(request)
            self.ingest(conn, config, DraftProgress(**identity, state_version=4, state="ready"))
            self.ingest(conn, config, result)
            self.ingest(conn, config, result)
            self.assertEqual(
                conn.execute("SELECT generation_state FROM preparation_sessions").fetchone()[0],
                "ready",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='document'"
                ).fetchone()[0],
                1,
            )
            self.assertIsNone(
                conn.execute("SELECT delivered_at FROM preparation_jobs").fetchone()[0]
            )

    def test_revision_replies_target_prompt_and_latex_retrieval_uses_existing_result(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            result = self.completed(request)
            self.ingest(conn, config, result)
            from job_watcher.telegram_bot.preparation_actions import (
                handle_session_action,
                handle_prompt_reply,
            )
            from job_watcher.telegram_bot.preparation_repository import session_row

            session = session_row(conn, request.session_id, config)
            target = {"job_id": str(request.job_id)}
            handle_session_action(conn, "latex", target, session, config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='document'"
                ).fetchone()[0],
                2,
            )
            handle_session_action(conn, "revision", target, session, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=77 WHERE preparation_role='revision'"
            )
            update = BotUpdate(
                update_id=20,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                text="Shorten the summary",
                reply_to_message_id=77,
            )
            self.assertTrue(handle_prompt_reply(conn, update, config, NOW))
            self.assertFalse(
                handle_prompt_reply(conn, update.model_copy(update={"update_id": 21}), config, NOW)
            )
            rows = conn.execute("SELECT request FROM preparation_jobs ORDER BY revision").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1][0]["parent_job_id"], str(request.job_id))
            self.assertEqual(rows[1][0]["instructions"], "Shorten the summary")

    def test_document_recovery_and_pause_never_create_another_generation(self):
        from job_watcher.telegram_bot.delivery import (
            mark_part_outcome,
            SendOutcome,
            recover_sending_parts,
        )

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            conn.execute("UPDATE bot_control SET paused=true")
            # Direct owner operations remain admissible when automatic delivery is disabled.
            for _ in range(4):
                claim = claim_part(conn, NOW, config, allow_alerts=False, allow_digests=False)
                self.assertIsNotNone(claim)
                if claim.operation == "document":
                    break
                complete_part(conn, claim, 20, NOW)
            self.assertEqual(claim.operation, "document")
            artifact = claim.artifact
            recover_sending_parts(
                conn, NOW + timedelta(seconds=config.delivery_limits.lease_seconds + 1), config
            )
            retry = claim_part(
                conn, NOW + timedelta(seconds=120), config, allow_alerts=False, allow_digests=False
            )
            self.assertEqual(retry.artifact, artifact)
            mark_part_outcome(
                conn,
                retry,
                SendOutcome(kind="sent", message_id=50),
                NOW + timedelta(seconds=120),
                config,
            )
            self.assertIsNotNone(
                conn.execute("SELECT delivered_at FROM preparation_jobs").fetchone()[0]
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='application.draft.requested'"
                ).fetchone()[0],
                1,
            )

    def test_cv_files_reply_to_the_kept_vacancy_card(self):
        from job_watcher.telegram_bot.delivery import SendOutcome, mark_part_outcome
        from job_watcher.telegram_bot.interaction_cleanup import retire_panel
        from job_watcher.telegram_bot.preparation_repository import session_row
        from job_watcher.telegram_bot.preparation_actions import queue_document

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            anchor = conn.execute("SELECT anchor_part_id FROM preparation_sessions").fetchone()[0]
            self.assertEqual(
                conn.execute(
                    "SELECT DISTINCT reply_part_id FROM outbound_parts WHERE operation='document'"
                ).fetchall(),
                [(anchor,)],
            )
            for index in range(6):
                claim = claim_part(conn, NOW, config)
                if claim.operation == "document":
                    break
                complete_part(conn, claim, 30 + index, NOW)
            self.assertEqual(claim.operation, "document")
            card_message = conn.execute(
                """SELECT COALESCE(s.anchor_message_id,p.telegram_message_id) FROM preparation_sessions s
                JOIN outbound_parts p ON p.part_id=s.anchor_part_id"""
            ).fetchone()[0]
            self.assertIsNotNone(card_message)
            self.assertEqual(claim.reply_to_message_id, card_message)
            mark_part_outcome(conn, claim, SendOutcome(kind="sent", message_id=60), NOW, config)
            # Delivering the PDF keeps the card; it is only edited to show the new state.
            self.assertIsNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (anchor,)
                ).fetchone()[0]
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='delete'"
                ).fetchone()[0],
                0,
            )

            # A card the owner closed is shown again, and the next file replies to the new one.
            retire_panel(conn, request.session_id, config, NOW)
            part = queue_document(
                conn,
                session_row(conn, request.session_id, config),
                config,
                self.completed(request),
                NOW,
            )
            fresh = conn.execute("SELECT anchor_part_id FROM preparation_sessions").fetchone()[0]
            self.assertNotEqual(fresh, anchor)
            self.assertEqual(
                conn.execute(
                    "SELECT reply_part_id FROM outbound_parts WHERE part_id=%s", (part,)
                ).fetchone()[0],
                fresh,
            )

    def test_retained_result_caption_uses_generated_language_after_template_change(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            conn.execute("UPDATE preparation_sessions SET language='ru'")
            from job_watcher.telegram_bot.preparation_repository import session_row
            from job_watcher.telegram_bot.preparation_actions import queue_document

            row = session_row(conn, request.session_id, config)
            part = queue_document(conn, row, config, self.completed(request), NOW)
            caption = conn.execute(
                "SELECT body FROM outbound_parts WHERE part_id=%s", (part,)
            ).fetchone()[0]
            self.assertIn("/ en / CV revision 1", caption)

    def test_ready_recovery_offers_explicit_latest_vacancy_selection(self):
        from tests.integration.test_digests import scored

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            self.accept(
                conn, config, scored("0.9", vacancy_id=request.context.vacancy_id, version=2)
            )
            short = conn.execute("SELECT short_id FROM preparation_sessions").fetchone()[0]
            update = BotUpdate(
                update_id=40,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                text="/prepare " + short,
            )
            persist_bot_update(conn, update, config, NOW)
            tokens = conn.execute(
                "SELECT token FROM action_tokens WHERE action='latest'"
            ).fetchall()
            self.assertTrue(tokens)
            persist_bot_update(conn, self.callback("a:" + tokens[0][0], 41), config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT vacancy_version FROM preparation_sessions ORDER BY vacancy_version"
                ).fetchall(),
                [(1,), (2,)],
            )

    def test_updated_inputs_retry_keeps_the_revision_instructions(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            from job_watcher.telegram_bot.preparation_repository import request_draft

            revision = request_draft(
                conn,
                request.session_id,
                config,
                NOW,
                instructions="Include the newly confirmed project and shorten the summary.",
                new_revision=True,
            )
            identity = revision.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=1,
                    state="waiting_information",
                    error_code="writer_needs_information",
                ),
            )
            retry = request_draft(
                conn, request.session_id, config, NOW, new_revision=True, refresh_inputs=True
            )
            self.assertEqual(retry.instructions, revision.instructions)
