from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from job_watcher.application_writer.artifacts import ArtifactStore
from job_watcher.application_writer.catalog import publish_catalog
from job_watcher.application_writer.localization import derive_variant
from job_watcher.application_writer.phrasebook import parse_phrasebook
from job_watcher.application_writer.repository import _template
from job_watcher.application_writer.templates import (
    TemplateRegistration,
    load_master,
    register_template,
    snapshot_path,
    write_snapshot,
)
from job_watcher.contracts.applications import TemplateCatalog, TemplateChoice
from tests.unit.test_localization import FIXTURE, MASTER

NOW = datetime(2026, 11, 26, tzinfo=UTC)


class TemplateVariantStorageTests(unittest.TestCase):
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
        self.master = register_template(
            bundle,
            TemplateRegistration(template_id="hft", version=3, owner_id="owner", language="en"),
            self.store,
        )
        self.book = parse_phrasebook(FIXTURE.read_bytes())
        self.variant = derive_variant(self.master, self.book, "ru", self.store)

    def request(self, language, version=3):
        return SimpleNamespace(
            template_id="hft", template_version=version, language=language, owner_id="owner"
        )

    def test_master_and_variant_are_stored_per_language(self):
        write_snapshot(self.templates, self.master)
        write_snapshot(self.templates, self.variant)
        self.assertTrue((self.templates / "hft" / "3.en.json").exists())
        self.assertTrue((self.templates / "hft" / "3.ru.json").exists())
        options = SimpleNamespace(template_directory=self.templates)
        self.assertEqual(_template(options, self.request("ru")).source, self.variant.source)
        self.assertEqual(_template(options, self.request("en")).source, self.master.source)
        self.assertEqual(load_master(self.templates, "hft", 3).source, self.master.source)

    def test_registered_versions_are_immutable_but_variants_can_be_rederived(self):
        write_snapshot(self.templates, self.master)
        write_snapshot(self.templates, self.variant)
        with self.assertRaisesRegex(ValueError, "already registered"):
            write_snapshot(self.templates, self.master)
        with self.assertRaisesRegex(ValueError, "already registered"):
            write_snapshot(self.templates, self.variant)
        again = derive_variant(self.master, self.book, "ru", self.store)
        write_snapshot(self.templates, again, replace_variant=True)
        self.assertEqual(
            _template(
                SimpleNamespace(template_directory=self.templates), self.request("ru")
            ).artifact.artifact_id,
            again.artifact.artifact_id,
        )

    def test_a_variant_never_replaces_a_master(self):
        russian_master = self.master.model_copy(
            update={"metadata": self.master.metadata.model_copy(update={"language": "ru"})}
        )
        write_snapshot(self.templates, russian_master)
        with self.assertRaisesRegex(ValueError, "already registered"):
            write_snapshot(self.templates, self.variant, replace_variant=True)

    def test_legacy_single_language_snapshot_still_loads(self):
        folder = self.templates / "hft"
        folder.mkdir(parents=True, mode=0o700)
        self.templates.chmod(0o700)
        legacy = json.loads(self.master.model_dump_json())
        legacy["metadata"]["market"] = "international"
        (folder / "3.json").write_text(json.dumps(legacy))
        (folder / "3.json").chmod(0o600)
        self.assertEqual(snapshot_path(self.templates, "hft", 3, "en"), folder / "3.json")
        options = SimpleNamespace(template_directory=self.templates)
        self.assertEqual(_template(options, self.request("en")).source, self.master.source)
        with self.assertRaisesRegex(ValueError, "selection mismatch"):
            _template(options, self.request("ru"))
        with self.assertRaisesRegex(ValueError, "already registered"):
            write_snapshot(self.templates, self.master)
        write_snapshot(self.templates, self.variant)
        self.assertEqual(_template(options, self.request("ru")).source, self.variant.source)

    def test_catalog_lists_each_language_variant_with_a_baseline(self):
        baseline = dict(baseline_pdf=self.master.artifact, compiler_image_id="sha256:" + "0" * 64)
        write_snapshot(self.templates, self.master.model_copy(update=baseline))
        write_snapshot(self.templates, self.variant)  # no baseline yet
        config = SimpleNamespace(
            owner_id="owner", writer=SimpleNamespace(template_directory=self.templates)
        )
        with mock.patch("job_watcher.application_writer.catalog.enqueue_event") as enqueue:
            self.assertEqual(publish_catalog(mock.Mock(), config, NOW), 1)
            write_snapshot(
                self.templates, self.variant.model_copy(update=baseline), replace_variant=True
            )
            self.assertEqual(publish_catalog(mock.Mock(), config, NOW), 2)
        payload = enqueue.call_args.args[2].payload
        self.assertEqual(
            [(t.template_id, t.version, t.language) for t in payload.templates],
            [("hft", 3, "en"), ("hft", 3, "ru")],
        )

    def test_retired_template_leaves_the_catalog_but_still_loads(self):
        baseline = dict(baseline_pdf=self.master.artifact, compiler_image_id="sha256:" + "0" * 64)
        write_snapshot(self.templates, self.master.model_copy(update=baseline))
        config = SimpleNamespace(
            owner_id="owner", writer=SimpleNamespace(template_directory=self.templates)
        )
        (self.templates / "hft" / "retired").touch()
        with mock.patch("job_watcher.application_writer.catalog.enqueue_event"):
            self.assertEqual(publish_catalog(mock.Mock(), config, NOW), 0)
        options = SimpleNamespace(template_directory=self.templates)
        self.assertEqual(_template(options, self.request("en")).source, self.master.source)


class TemplateCatalogContractTests(unittest.TestCase):
    def test_retired_market_is_ignored_and_variants_are_unique(self):
        choice = TemplateChoice.model_validate(
            dict(template_id="hft", version=1, job_family="hft", market="russia", language="ru")
        )
        self.assertNotIn("market", choice.model_dump())
        self.assertNotIn("job_family", choice.model_dump())
        TemplateCatalog(
            owner_id="owner",
            templates=[choice, choice.model_copy(update={"language": "en"})],
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            TemplateCatalog(owner_id="owner", templates=[choice, choice])


if __name__ == "__main__":
    unittest.main()
