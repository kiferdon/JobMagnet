"""Durable writer approval cannot trust an empty cached or model presentation review."""

from psycopg.types.json import Jsonb
from pathlib import Path
import tempfile
from uuid import uuid4

from job_watcher.application_writer.artifacts import ArtifactStore, private_write
from job_watcher.application_writer.repository import (
    claim_generation,
    save_inference,
    complete_generation,
)
from job_watcher.application_writer.review import review_fingerprint
from job_watcher.application_writer.templates import TemplateRegistration, register_template
from job_watcher.application_writer.validation_repository import (
    assert_validated,
    reserve_correction,
    reserve_validation,
    save_validation,
)
from job_watcher.contracts.applications import DraftCompleted
from tests.integration import test_application_writer as writer_tests
from tests.integration.support import ServiceCase
from tests.unit.test_cv_validation import presentation_answer
from tests.unit.test_resume_inputs import SOURCE, INVENTORY


class PresentationGateTests(ServiceCase):
    seed = writer_tests.ApplicationWriterTests.seed
    event = writer_tests.ApplicationWriterTests.event

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        private_write(self.root / "experience.md", INVENTORY.encode())
        (self.root / "incoming").mkdir(mode=0o700)
        source = SOURCE.replace(
            "\\begin{itemize}\n\\item C++, Python.\n\\end{itemize}",
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}",
        )
        private_write(self.root / "incoming" / "main.tex", source.encode())
        template = register_template(
            self.root / "incoming",
            TemplateRegistration(
                template_id="cpp-en",
                version=1,
                owner_id="123456",
                market="international",
                language="en",
            ),
            ArtifactStore(self.root / "objects"),
        )
        (self.root / "templates" / "cpp-en").mkdir(parents=True, mode=0o700)
        private_write(
            self.root / "templates" / "cpp-en" / "1.json", template.model_dump_json().encode()
        )
        options = writer_tests.WriterSettings(
            enabled=True,
            experience_file=self.root / "experience.md",
            template_directory=self.root / "templates",
            artifact_directory=self.root / "objects",
        )
        self.settings = writer_tests.make_live_settings(
            self,
            "application_writer",
            sources=[],
            profiles=[],
            writer=options.model_dump(mode="json"),
        )
        self.processor = writer_tests.WriterProcessor(self.settings)
        self.context = writer_tests.ApplicationContext(
            vacancy_id=uuid4(),
            vacancy_version=1,
            content=writer_tests.source_content_reference(
                "A C++ systems vacancy", "https://hirify.me/jobs/42"
            ),
            fetched_at=writer_tests.NOW,
        )
        self.request = writer_tests.DraftRequest(
            owner_id="123456",
            session_id=uuid4(),
            job_id=uuid4(),
            revision=1,
            context=self.context,
            template_id="cpp-en",
            template_version=1,
            language="en",
        )

    def duplicate_draft(self, conn):
        self.seed(conn)
        claim = claim_generation(conn, self.settings, writer_tests.NOW)
        save_inference(conn, claim, presentation_answer(), {}, writer_tests.NOW)
        return claim

    def test_empty_model_review_persists_findings_and_cannot_complete(self):
        with self.role_connection("application_writer") as conn:
            claim = self.duplicate_draft(conn)
            grant = reserve_validation(conn, claim, writer_tests.NOW)
            save_validation(
                conn,
                claim,
                {"findings": []},
                {},
                writer_tests.NOW,
                invocation_token=grant["token"],
            )
            cached = reserve_validation(conn, claim, writer_tests.NOW)
            self.assertEqual(cached["report"]["findings"][0]["binding_id"], "skills-1")
            self.assertIsNotNone(reserve_correction(conn, claim, writer_tests.NOW)["token"])
            self.assert_complete_rejected(conn, claim)

    def test_empty_cached_report_with_current_fingerprint_cannot_bypass_final_gate(self):
        with self.role_connection("application_writer") as conn:
            claim = self.duplicate_draft(conn)
            validation = {
                "input_sha256": review_fingerprint(claim, presentation_answer()),
                "report": {"findings": []},
            }
            conn.execute("UPDATE draft_jobs SET validation=%s", (Jsonb(validation),))
            cached = reserve_validation(conn, claim, writer_tests.NOW)
            self.assertIsNone(cached["token"])
            self.assertTrue(cached["report"]["findings"])
            self.assertIsNotNone(reserve_correction(conn, claim, writer_tests.NOW)["token"])
            self.assert_complete_rejected(conn, claim)

    def assert_complete_rejected(self, conn, claim):
        with self.assertRaisesRegex(ValueError, "unresolved validation"):
            assert_validated(conn, claim)
        store = ArtifactStore(self.root / "objects")
        artifacts = [
            store.put("123456", self.request.job_id, kind, b"test", filename=name)
            for kind, name in [("pdf", "resume.pdf"), ("latex", "resume.zip")]
        ]
        result = DraftCompleted(
            owner_id="123456",
            session_id=self.request.session_id,
            job_id=self.request.job_id,
            revision=1,
            state_version=1,
            artifacts=artifacts,
        )
        with self.assertRaisesRegex(ValueError, "unresolved validation"):
            complete_generation(conn, claim, result, writer_tests.NOW)
