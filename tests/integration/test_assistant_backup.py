"""Private snapshots restore into a separate isolated owning schema."""

from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile

from tests.integration.support import ServiceCase
from tests.integration import test_assistant_intake as helpers
from job_watcher.telegram_bot.control import persist_bot_update


class AssistantBackupTests(ServiceCase):
    def test_bot_tasks_and_host_bundles_survive_isolated_restore(self):
        from job_watcher.assistant.backup import (
            export_owned_state,
            restore_owned_state,
            backup_host_files,
            restore_host_files,
        )

        config = helpers.AssistantIntakeTests.config(self)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(
                conn, helpers.AssistantIntakeTests.update(self), config, datetime.now(UTC)
            )
            persist_bot_update(
                conn,
                helpers.AssistantIntakeTests.update(self, 2, "saved private request"),
                config,
                datetime.now(UTC),
            )
            snapshot = export_owned_state(conn, "telegram_bot")
        # Fresh target DB with owning migrations, independently created by the existing fixture.
        other = helpers.AssistantIntakeTests(methodName="runTest")
        other.setUp()
        try:
            with other.role_connection("telegram_bot", "migrator") as conn:
                restore_owned_state(conn, "telegram_bot", json.loads(json.dumps(snapshot)))
                self.assertEqual(
                    conn.execute("SELECT text_body FROM assistant_receipts").fetchone()[0],
                    "saved private request",
                )
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM assistant_tasks").fetchone()[0], 1
                )
        finally:
            other.doCleanups()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name) / "root"
            source = root / "private/project-changes/bundle.json"
            source.parent.mkdir(parents=True, mode=0o700)
            source.write_text("private synthetic bundle")
            source.chmod(0o600)
            backup = Path(name) / "backup"
            backup_host_files(root, backup)
            target = Path(name) / "restored"
            restore_host_files(backup, target)
            self.assertEqual((target / source.relative_to(root)).read_bytes(), source.read_bytes())
            self.assertEqual((target / source.relative_to(root)).stat().st_mode & 0o777, 0o600)

    def test_custom_request_context_and_session_survive_fresh_isolated_restore(self):
        from job_watcher.assistant.backup import export_owned_state, restore_owned_state
        from job_watcher.telegram_bot.application_events import store_application_event
        from tests.integration import test_custom_preparation as custom_helpers

        workflow = custom_helpers.CustomPreparationTests
        with self.role_connection("telegram_bot") as conn:
            # Reuse the real action/intake path so request FK dependencies are present.
            self.apply = workflow.apply.__get__(self)
            settings, claim, pending, request_id = workflow.setup_task(self, conn)
            event = workflow.result(self, settings, request_id)
            store_application_event(conn, event, settings.config)
            session = conn.execute(
                "SELECT session_id,vacancy_id,vacancy_version,origin_part_id,evaluation FROM preparation_sessions"
            ).fetchone()
            context = conn.execute("SELECT payload FROM application_contexts").fetchone()[0]
            snapshot = export_owned_state(conn, "telegram_bot")
        other = helpers.AssistantIntakeTests(methodName="runTest")
        other.setUp()
        try:
            with other.role_connection("telegram_bot", "migrator") as conn:
                restore_owned_state(conn, "telegram_bot", json.loads(json.dumps(snapshot)))
                row = conn.execute(
                    "SELECT owner_id,task_id,action_key,state,result FROM custom_job_requests WHERE request_id=%s",
                    (request_id,),
                ).fetchone()
                self.assertEqual(
                    row[:4], (settings.config.owner_id, claim.task_id, "cv", "complete")
                )
                self.assertEqual(row[4]["content"]["content_sha256"], context["content"]["sha256"])
                self.assertEqual(
                    conn.execute(
                        "SELECT state FROM assistant_actions WHERE task_id=%s AND action_key=%s",
                        (claim.task_id, "cv"),
                    ).fetchone()[0],
                    "applied",
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT session_id,vacancy_id,vacancy_version,origin_part_id,evaluation FROM preparation_sessions"
                    ).fetchone(),
                    session,
                )
                restored = conn.execute(
                    "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
                    (session[1], session[2]),
                ).fetchone()[0]
                self.assertEqual(restored, context)
                self.assertTrue(session[4]["unassessed"])
                self.assertEqual(
                    conn.execute(
                        "SELECT assistant_task_id FROM outbound_parts WHERE part_id=%s",
                        (session[3],),
                    ).fetchone()[0],
                    claim.task_id,
                )
        finally:
            other.doCleanups()
