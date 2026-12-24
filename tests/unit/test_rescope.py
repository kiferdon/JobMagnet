from datetime import UTC, datetime
from pathlib import Path
import tempfile
import unittest

from job_watcher.application_writer.artifacts import ArtifactStore, private_directory
from job_watcher.application_writer.experience import parse_experience
from job_watcher.application_writer.experience_layout import (
    ExperienceEntry,
    legacy_role_scope,
)
from job_watcher.application_writer.latex_intake import scan_latex
from job_watcher.application_writer.rescope import rescope_inventory, scope_mapping
from job_watcher.application_writer.templates import TemplateRegistration, register_template
from tests.unit.test_role_scope import entry, source

MASTER = source(entry("2022 -- Present", "(Example Labs)"), entry("2020 -- 2021", "Example Works"))


def legacy_snapshot(root, store, text, template_id):
    """A snapshot as registered before start-year IDs: entries carry legacy hashes."""
    bundle = root / template_id
    bundle.mkdir()
    (bundle / "main.tex").write_text(text)
    template = register_template(
        bundle,
        TemplateRegistration(
            template_id=template_id,
            version=1,
            market="international",
            language="en",
        ),
        store,
    )
    spans = [s for s in scan_latex(text) if s.command == "customcventry" and len(s.arguments) == 6]
    entries = [
        ExperienceEntry(**{**e.model_dump(), "scope_id": legacy_role_scope(text, span)})
        for e, span in zip(template.experience_entries, spans)
    ]
    directory = private_directory(root / "templates" / template_id)
    (directory / "1.json").write_text(
        template.model_copy(update={"experience_entries": entries}).model_dump_json()
    )
    (directory / "1.json").chmod(0o600)
    return [e.scope_id for e in entries]


def inventory(*scopes):
    parts = ["# Candidate experience\nInventory-Version: 1\n"]
    for number, scope in enumerate(scopes):
        parts.append(
            f"## fact-{number}\nStatus: confirmed\nKind: experience\nLanguage: en\n"
            f"Scope: {scope}\nSource: owner:test\nText:\nPrivate fact text {number}.\n"
        )
    return "\n".join(parts)


class RescopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o700)
        self.store = ArtifactStore(self.root / "objects")
        self.legacy = legacy_snapshot(self.root, self.store, MASTER, "cpp")
        self.experience = self.root / "experience.md"
        self.experience.write_text(inventory(*self.legacy, "project:hft-simulator", "role:x-2020"))
        self.experience.chmod(0o600)

    def test_mapping_is_derived_from_the_same_entries(self):
        self.assertEqual(
            scope_mapping(self.root / "templates"),
            {
                self.legacy[0]: "role:example-labs-2022",
                self.legacy[1]: "role:example-works-2020",
            },
        )

    def test_dry_run_reports_ids_only_and_changes_nothing(self):
        before = self.experience.read_bytes()
        result = rescope_inventory(self.experience, self.root / "templates")
        self.assertEqual((result["changed"], result["applied"]), (2, False))
        self.assertEqual(self.experience.read_bytes(), before)
        self.assertNotIn("Private fact text", repr(result))

    def test_apply_rewrites_only_scope_lines_with_backup_and_is_idempotent(self):
        before = self.experience.read_text()
        now = datetime(2026, 11, 26, tzinfo=UTC)
        result = rescope_inventory(self.experience, self.root / "templates", apply=True, now=now)
        self.assertTrue(result["applied"])
        self.assertTrue(result["restart_writer"])
        after = self.experience.read_text()
        self.assertEqual(
            [line for line in after.splitlines() if not line.startswith("Scope:")],
            [line for line in before.splitlines() if not line.startswith("Scope:")],
        )
        scopes = [f.scope_id for f in parse_experience(after.encode()).facts]
        self.assertEqual(
            scopes,
            [
                "role:example-labs-2022",
                "role:example-works-2020",
                "project:hft-simulator",
                "role:x-2020",
            ],
        )
        self.assertEqual(self.experience.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / result["backup"]).read_text(), before)
        again = rescope_inventory(self.experience, self.root / "templates", apply=True)
        self.assertEqual((again["changed"], again["applied"]), (0, False))

    def test_unmapped_legacy_scope_is_reported(self):
        self.experience.write_text(inventory("role:" + "a" * 20))
        result = rescope_inventory(self.experience, self.root / "templates")
        self.assertEqual(result["unmapped"], ["role:" + "a" * 20])

    def test_one_legacy_scope_mapping_to_two_ids_is_rejected(self):
        templates = self.root / "templates"
        path = templates / "cpp" / "1.json"
        snapshot = path.read_text()
        directory = private_directory(templates / "other")
        # Same stored legacy IDs, but the entry now derives a different company.
        (directory / "1.json").write_text(snapshot.replace("Example Labs", "Renamed"))
        (directory / "1.json").chmod(0o600)
        with self.assertRaisesRegex(ValueError, "several role IDs"):
            scope_mapping(templates)


if __name__ == "__main__":
    unittest.main()
