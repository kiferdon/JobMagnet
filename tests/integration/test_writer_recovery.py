"""Writer backup restores typed DB rows, private inputs and immutable artifacts."""

from pathlib import Path
import tempfile
from tests.integration import test_application_writer as writer_helpers
from tests.integration.support import ServiceCase
from tests.integration.test_application_writer import NOW
from job_watcher.application_writer.repository import claim_generation


class WriterRecoveryTests(ServiceCase):
    def test_private_backup_restores_in_a_fresh_schema_and_detects_tampering(self):
        from scripts.backup_writer import backup_writer, restore_writer

        helper = writer_helpers.ApplicationWriterTests(
            "test_duplicate_requests_pin_one_job_and_confirmed_facts_only"
        )
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        with helper.role_connection("application_writer") as conn:
            helper.seed(conn)
            claim = claim_generation(conn, helper.settings, NOW)
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "backup"
            backup_writer(helper.settings.database, helper.settings.config.writer, backup)
            target = Path(directory) / "restored"
            # This test's writer schema is empty and has independently applied migrations.
            settings = self.settings("application_writer")
            restore_writer(settings.database, backup, target)
            self.assertEqual(
                (target / "experience.md").read_bytes(),
                (helper.root / "experience.md").read_bytes(),
            )
            with self.role_connection("application_writer") as conn:
                self.assertEqual(
                    conn.execute("SELECT job_id FROM draft_jobs").fetchone()[0],
                    claim.request.job_id,
                )
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM inference_attempts").fetchone()[0], 1
                )
            from job_watcher.application_writer.artifacts import ArtifactStore

            item = claim.template.artifact
            with ArtifactStore(target / "artifacts").open(
                item.owner_id, item.job_id, item.artifact_id
            ) as stream:
                self.assertTrue(stream.read())
            (backup / "files/experience.md").write_text("tampered")
            with self.assertRaisesRegex(ValueError, "checksum"):
                restore_writer(settings.database, backup, Path(directory) / "other")

    def test_selector_generation_restart_retrieval_and_revision_journey(self):
        from datetime import timedelta
        from io import BytesIO
        import json
        from zipfile import ZipFile
        from job_watcher.application_writer.artifacts import ArtifactStore
        from job_watcher.application_writer.templates import TemplateSnapshot
        from job_watcher.application_writer.repository import (
            GenerationClaim,
            save_inference,
            complete_generation,
            defer_generation,
        )
        from job_watcher.application_writer.validation_repository import (
            reserve_validation,
            save_validation,
            reserve_correction,
        )
        from job_watcher.application_writer.processor import WriterProcessor
        from job_watcher.application_writer.compiler import CompileError, CompiledResume
        from job_watcher.dashboard.writer_worker import run_writer_once
        from job_watcher.contracts.applications import DraftRequest
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.contracts.events import EventEnvelope, decode_event
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.preparation_repository import request_draft
        from job_watcher.telegram_bot.api import BotUpdate, SendResult
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
        from job_watcher.telegram_bot.delivery import perform_outbound
        from tests.integration import test_document_delivery as bot_helpers
        from tests.unit.test_tailoring import tailored_answer
        from uuid import uuid4

        bot = bot_helpers.DocumentDeliveryTests
        # Helpers operate on this database; private writer fixtures supply synthetic inputs.
        self.accept = lambda conn, config, value: bot.accept(self, conn, config, value)
        self.callback = lambda token, number=3: bot.callback(self, token, number)
        config = bot.prepare(self).config
        inputs = writer_helpers.ApplicationWriterTests(
            "test_duplicate_requests_pin_one_job_and_confirmed_facts_only"
        )
        inputs.setUp()
        self.addCleanup(inputs.doCleanups)
        settings = inputs.settings.model_copy(
            update={"database": self.settings("application_writer").database}
        )
        store = ArtifactStore(inputs.root / "objects")
        image = "sha256:" + "1" * 64
        manifest = settings.config.writer.template_directory / "cpp-en/1.json"
        template = TemplateSnapshot.model_validate_json(manifest.read_bytes())
        baseline = store.put(
            config.owner_id,
            template.artifact.job_id,
            "pdf",
            b"%PDF-baseline",
            filename="baseline.pdf",
        )
        template = template.model_copy(
            update={"baseline_pdf": baseline, "baseline_pages": 1, "compiler_image_id": image}
        )
        manifest.write_text(template.model_dump_json())
        with self.role_connection("telegram_bot") as conn:
            _, _, token = bot.setup_selection(self, conn, config)
            conn.execute(
                "UPDATE resume_catalog SET templates=jsonb_set(templates,'{0,version}','1')"
            )
            persist_bot_update(conn, self.callback(token), config, NOW)
            session_id = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0]
            request = request_draft(conn, session_id, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=10 WHERE purpose!='preparation'"
            )
            complete_part(conn, claim_part(conn, NOW, config), 20, NOW)
        processor = WriterProcessor(settings)

        def accept(payload):
            with self.role_connection("application_writer") as conn:
                processor.handle(
                    conn,
                    EventEnvelope(
                        event_id=uuid4(),
                        schema_version=1,
                        occurred_at=NOW,
                        correlation_id=uuid4(),
                        payload=payload,
                    ),
                    NOW,
                )

        accept(
            ApiVacancyContent(
                application_url="https://hirify.me/jobs/42", text="C++ job", fetched_at=NOW
            )
        )
        accept(request.context)
        accept(request)
        clock = [NOW]
        calls = {"model": 0, "compile": 0, "reviews": 0}

        def command(root, name, payload=None):
            if name == "matcher-ready":
                return {"ready": False}
            with self.role_connection("application_writer") as conn:
                if name == "writer-claim":
                    claim = claim_generation(conn, settings, clock[0])
                    return claim.model_dump(mode="json") if claim else None
                claim = GenerationClaim.model_validate_json(json.dumps(payload["claim"]))
                if name == "writer-inference":
                    save_inference(
                        conn,
                        claim,
                        payload["response"],
                        payload["usage"],
                        clock[0],
                        invocation_token=payload.get("invocation_token"),
                    )
                elif name == "writer-validation-claim":
                    return reserve_validation(conn, claim, clock[0])
                elif name == "writer-validation":
                    save_validation(
                        conn,
                        claim,
                        payload["response"],
                        payload["usage"],
                        clock[0],
                        invocation_token=payload["invocation_token"],
                    )
                elif name == "writer-correction-claim":
                    return reserve_correction(conn, claim, clock[0])
                elif name == "writer-complete":
                    complete_generation(conn, claim, payload["result"], clock[0])
                elif name == "writer-defer":
                    defer_generation(conn, claim, payload["error_code"], clock[0])
                else:
                    raise AssertionError(name)
                return {"accepted": True}

        class Artifacts:
            def download(self, item):
                with store.open(item.owner_id, item.job_id, item.artifact_id) as stream:
                    return stream.read()

            def upload(self, owner, job, kind, filename, data):
                return store.put(owner, job, kind, data, filename=filename)

        class Client:
            def tailor(self, claim):
                calls["model"] += 1
                if claim.request.revision > 1:
                    self_test.assertIsNotNone(claim.previous_inference)
                return tailored_answer(), {"input_tokens": 50, "output_tokens": 20}

            def review(self, claim, response):
                calls["reviews"] += 1
                return {"findings": []}, {"input_tokens": 30, "output_tokens": 5}

        self_test = self

        def compiler(bundle, options):
            calls["compile"] += 1
            if calls["compile"] == 1:
                raise CompileError("compiler_unavailable")
            source = (bundle / "main.tex").read_text()
            self.assertIn(r"C++ \& Python\_ developer", source)
            self.assertNotIn(r"\textbf", source)
            output = BytesIO()
            with ZipFile(output, "w") as archive:
                archive.write(bundle / "main.tex", "main.tex")
            return CompiledResume(
                pdf=b"%PDF-synthetic-journey", source_zip=output.getvalue(), text="C++", pages=1
            )

        def run():
            return run_writer_once(
                inputs.root,
                command=command,
                client_factory=lambda _: Client(),
                reviewer_factory=lambda _: Client(),
                compiler=compiler,
                artifacts=Artifacts(),
                image_resolver=lambda _: image,
            )

        self.assertTrue(run())
        clock[0] += timedelta(minutes=20)
        self.assertTrue(run())
        self.assertEqual(calls["model"], 1)
        self.assertEqual(calls["reviews"], 1)

        def deliver_events():
            with self.role_connection("application_writer") as conn:
                events = conn.execute(
                    "SELECT routing_key,body FROM outbox WHERE routing_key LIKE 'application.draft.%' ORDER BY created_at,event_id"
                ).fetchall()
            with self.role_connection("telegram_bot") as conn:
                for route, body in events:
                    LiveNotificationProcessor(config).handle(conn, decode_event(bytes(body), route))

        deliver_events()

        class Telegram:
            def edit_message(self, message_id, *args, **kwargs):
                return SendResult(message_id)

            def send_message(self, *args, **kwargs):
                return SendResult(25)

            def send_document(self, *args, **kwargs):
                return SendResult(30)

        with self.role_connection("telegram_bot") as conn:
            while part := claim_part(
                conn, clock[0], config, allow_alerts=False, allow_digests=False
            ):
                result = perform_outbound(part, Telegram(), config, artifacts=Artifacts())
                complete_part(conn, part, result.message_id, clock[0])
            self.assertIsNotNone(
                conn.execute("SELECT delivered_at FROM preparation_jobs").fetchone()[0]
            )
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE action='retrieve' LIMIT 1"
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 30), config, clock[0])
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 1)
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE action='revision' LIMIT 1"
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 31), config, clock[0])
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=555 WHERE preparation_role='revision'"
            )
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=32,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="Shorten summary",
                    reply_to_message_id=555,
                ),
                config,
                clock[0],
            )
            raw = conn.execute("SELECT request FROM preparation_jobs WHERE revision=2").fetchone()[
                0
            ]
        accept(DraftRequest.model_validate_json(json.dumps(raw)))
        self.assertTrue(run())
        self.assertEqual(calls["model"], 2)
        deliver_events()
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT revision,generation_state FROM preparation_sessions"
                ).fetchone(),
                (2, "ready"),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM manual_applications").fetchone()[0], 0
            )
