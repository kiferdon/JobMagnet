from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.application_writer.artifacts import ArtifactStore
from job_watcher.application_writer.baseline import record_baseline
from job_watcher.application_writer.compiler import CompiledResume, CompileError
from job_watcher.application_writer.localization import derive_variant
from job_watcher.application_writer.phrasebook import parse_phrasebook
from job_watcher.application_writer.templates import (
    TemplateRegistration,
    read_snapshot,
    register_template,
    snapshot_path,
    write_snapshot,
)
from tests.unit.test_localization import FIXTURE, MASTER

IMAGE_ID = "sha256:" + "1" * 64


class BaselineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.root.chmod(0o700)
        self.templates = self.root / "templates"
        self.store = ArtifactStore(self.root / "objects")
        bundle = self.root / "bundle"
        bundle.mkdir()
        (bundle / "main.tex").write_text(MASTER)
        master = register_template(
            bundle,
            TemplateRegistration(template_id="hft", version=1, owner_id="owner", language="en"),
            self.store,
        )
        write_snapshot(self.templates, master)
        variant = derive_variant(master, parse_phrasebook(FIXTURE.read_bytes()), "ru", self.store)
        write_snapshot(self.templates, variant)
        self.lock = self.root / "lock.json"
        self.lock.write_text(json.dumps({"compiler_image_id": IMAGE_ID}))
        self.compiled = []

    def compiler(self, bundle, settings):
        source = (bundle / settings.entrypoint).read_text()
        self.compiled.append((settings, sha256(source.encode()).hexdigest()))
        return CompiledResume(
            pdf=b"%PDF-1.7 baseline", source_zip=b"", text="x", pages=2, overflows_pt=(1.25,)
        )

    def record(self, **changes):
        options = dict(
            image="jobmagnique-latex:local",
            lock_file=self.lock,
            resolve_image=lambda image: IMAGE_ID,
            compiler=self.compiler,
        )
        options.update(changes)
        return record_baseline(self.templates, "hft", 1, "ru", self.store, **options)

    def test_variant_baseline_uses_locked_image_and_records_only_baseline_fields(self):
        path = snapshot_path(self.templates, "hft", 1, "ru")
        before = read_snapshot(path)
        result = self.record()
        self.assertEqual((result["pages"], result["overflows"], result["language"]), (2, 1, "ru"))
        settings, source_hash = self.compiled[0]
        self.assertEqual(
            (settings.image, settings.engine, settings.language, settings.measure_baseline),
            (IMAGE_ID, "xelatex", "ru", True),
        )
        self.assertEqual(source_hash, before.source_sha256)
        after = read_snapshot(path)
        self.assertEqual(after.compiler_image_id, IMAGE_ID)
        self.assertEqual((after.baseline_pages, after.baseline_overflows_pt), (2, [1.25]))
        self.assertEqual(
            self.store.open(
                "owner", after.baseline_pdf.job_id, after.baseline_pdf.artifact_id
            ).read(),
            b"%PDF-1.7 baseline",
        )
        self.assertEqual(after.source, before.source)
        self.assertEqual(after.bindings, before.bindings)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_unlocked_image_or_compile_failure_records_nothing(self):
        path = snapshot_path(self.templates, "hft", 1, "ru")
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "locked image"):
            self.record(resolve_image=lambda image: "sha256:" + "2" * 64)

        def failing(bundle, settings):
            raise CompileError("resume_page_limit")

        with self.assertRaises(CompileError):
            self.record(compiler=failing)
        self.assertEqual(path.read_bytes(), before)
        self.lock.write_text("{}")
        with self.assertRaisesRegex(ValueError, "lock"):
            self.record()


if __name__ == "__main__":
    unittest.main()
