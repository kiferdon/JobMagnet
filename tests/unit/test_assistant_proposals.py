"""Proposal preparation is private, immutable and has no activation side effects."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4

from tests.unit import test_search_policy as policy_helpers
from job_watcher.contracts.assistant import ProfileAction, SettingAction, SourceAction


class ProposalTests(unittest.TestCase):
    def setup_root(self, root):
        (root / "config").mkdir()
        path = policy_helpers.SearchConfigurationTests.setup_config(self, root / "config")
        path.rename(root / "config/live.local.json")
        (root / "config/live.local.json").chmod(0o600)
        return SimpleNamespace(task_id=uuid4(), owner_id="100", revision=1)

    def test_profile_inherits_shared_policy_without_changing_live_files(self):
        from job_watcher.assistant.proposals import prepare_project_change, ProjectChangeStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            claim = self.setup_root(root)
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            action = ProfileAction.model_validate_json(
                json.dumps(
                    dict(
                        kind="propose_profile",
                        key="p",
                        operation="create",
                        profile_id="hft",
                        name="HFT",
                        professional_focus="Low latency trading",
                        required=[dict(field="skills", operator="all_of", operand=["C++"])],
                    )
                )
            )
            manifest, diff = prepare_project_change(root, claim, action, FakeBridge())
            bundle = ProjectChangeStore(root).open(
                claim.owner_id, manifest.proposal_id, manifest.bundle_id
            )
            matcher = json.loads(bundle["after"]["private/live/matcher.json"])
            self.assertEqual([p["id"] for p in matcher["profiles"]], ["synthetic-cpp", "hft"])
            self.assertEqual(matcher["profiles"][-1]["policy_version"], 1)
            self.assertEqual(
                matcher["profiles"][-1]["candidate"], matcher["profiles"][0]["candidate"]
            )
            self.assertNotIn("Built a synthetic", diff)
            self.assertNotIn("UNCONFIRMED", diff)
            self.assertTrue(all(p.read_bytes() == content for p, content in before.items()))
            again, _ = prepare_project_change(root, claim, action, FakeBridge())
            self.assertEqual(manifest, again)
            with self.assertRaises(ValueError):
                ProjectChangeStore(root).open(
                    "wrong-owner", manifest.proposal_id, manifest.bundle_id
                )

    def test_duplicate_profile_and_invalid_setting_are_rejected(self):
        from job_watcher.assistant.proposals import prepare_project_change

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            claim = self.setup_root(root)
            action = ProfileAction.model_validate_json(
                json.dumps(
                    dict(
                        kind="propose_profile",
                        key="p",
                        profile_id="synthetic-cpp",
                        name="Duplicate",
                        professional_focus="C++",
                        required=[dict(field="skills", operator="all_of", operand=["C++"])],
                    )
                )
            )
            with self.assertRaisesRegex(ValueError, "exists"):
                prepare_project_change(root, claim, action, FakeBridge())
            with self.assertRaises(ValueError):
                prepare_project_change(
                    root,
                    claim,
                    SettingAction(
                        kind="propose_setting",
                        key="s",
                        setting="digest_schedule.time",
                        value="99:99",
                    ),
                    FakeBridge(),
                )

    def test_shared_policy_change_increments_policy_and_every_profile(self):
        from job_watcher.assistant.proposals import prepare_project_change, ProjectChangeStore
        from job_watcher.contracts.assistant import PolicyAction
        from tests.unit.test_search_policy import work_policy

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            claim = self.setup_root(root)
            policy = work_policy()
            policy["excluded_remote_regions"] = ["EU", "EEA"]
            action = PolicyAction.model_validate_json(
                json.dumps(
                    dict(
                        kind="propose_search_policy",
                        key="policy",
                        work_options=policy,
                        required=[
                            dict(field="experience_years_min", operator="at_most", operand="8")
                        ],
                    )
                )
            )
            manifest, _ = prepare_project_change(root, claim, action, FakeBridge())
            bundle = ProjectChangeStore(root).open(
                claim.owner_id, manifest.proposal_id, manifest.bundle_id
            )
            profiles = json.loads(bundle["after"]["private/live/matcher.json"])["profiles"]
            self.assertTrue(all(p["version"] == 2 and p["policy_version"] == 2 for p in profiles))

    def test_show_changes_includes_before_and_after_values(self):
        from job_watcher.assistant.proposals import prepare_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            claim = self.setup_root(root)
            master = root / "config/live.local.json"
            raw = json.loads(master.read_text())
            raw["digest_schedule"] = {"time": "12:00"}
            master.write_text(json.dumps(raw))
            action = SettingAction(
                kind="propose_setting", key="time", setting="digest_schedule.time", value="10:30"
            )
            _, diff = prepare_project_change(root, claim, action, FakeBridge())
            self.assertIn("Before", diff)
            self.assertIn("After", diff)
            self.assertIn("12:00", diff)
            self.assertIn("10:30", diff)
            self.assertNotIn("Built a synthetic", diff)

    def test_versions_advance_past_persisted_state_after_rollback(self):
        from job_watcher.assistant.proposals import prepare_project_change, ProjectChangeStore
        from job_watcher.contracts.assistant import PolicyAction
        from tests.unit.test_search_policy import work_policy

        class Bridge(FakeBridge):
            def invoke(self, service, operation, arguments=None):
                return {"profiles": {"synthetic-cpp": 7}, "policy_version": 5, "digest_version": 9}

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            claim = self.setup_root(root)
            action = SettingAction(
                kind="propose_setting", key="time", setting="digest_schedule.time", value="10:30"
            )
            manifest, _ = prepare_project_change(root, claim, action, Bridge())
            bundle = ProjectChangeStore(root).open(
                claim.owner_id, manifest.proposal_id, manifest.bundle_id
            )
            self.assertEqual(
                json.loads(bundle["after"]["config/live.local.json"])["digest_schedule"]["version"],
                10,
            )
            claim.task_id = uuid4()
            policy = PolicyAction.model_validate_json(
                json.dumps(
                    {
                        "kind": "propose_search_policy",
                        "key": "policy",
                        "work_options": work_policy(),
                    }
                )
            )
            manifest, _ = prepare_project_change(root, claim, policy, Bridge())
            bundle = ProjectChangeStore(root).open(
                claim.owner_id, manifest.proposal_id, manifest.bundle_id
            )
            p = json.loads(bundle["after"]["private/live/matcher.json"])["profiles"][0]
            self.assertEqual((p["version"], p["policy_version"]), (8, 6))

    def test_unreviewed_or_inaccessible_sources_have_no_deploy(self):
        from job_watcher.assistant.proposals import prepare_project_change, ProposalPrerequisite

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            claim = self.setup_root(root)
            with self.assertRaises(ProposalPrerequisite):
                prepare_project_change(
                    root,
                    claim,
                    SourceAction(kind="propose_source", key="s", address="@testjobs"),
                    FakeBridge(),
                )
            self.assertFalse((root / "private/live").exists())


class FakeBridge:
    def running_images(self, services):
        return {s: "sha256:" + "a" * 64 for s in services}

    def invoke(self, service, operation, arguments=None):
        return {"unavailable": True}


class SourcePreparationTests(unittest.TestCase):
    def test_reviewed_new_source_only_enters_staged_allowlist(self):
        from job_watcher.assistant.proposals import prepare_project_change, ProjectChangeStore
        from tests.live_helpers import live_config_data
        from uuid import uuid4

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "config").mkdir()
            data = live_config_data(reader_enabled=True, reader_credentials_file="credentials.json")
            path = root / "config/live.local.json"
            path.write_text(json.dumps(data))
            path.chmod(0o600)
            claim = SimpleNamespace(task_id=uuid4(), owner_id="123456", model_dump=lambda **_: {})

            class Bridge(FakeBridge):
                def invoke(self, service, operation, arguments=None):
                    return (
                        {"confirmed": True}
                        if operation == "source_review_proof"
                        else {"address": "@testjobs", "peer_id": -100999, "accessible": True}
                    )

            action = SourceAction(
                kind="propose_source",
                key="source",
                address="@testjobs",
                review_confirmation_id=uuid4(),
            )
            manifest, _ = prepare_project_change(root, claim, action, Bridge())
            bundle = ProjectChangeStore(root).open(
                claim.owner_id, manifest.proposal_id, manifest.bundle_id
            )
            updated = json.loads(bundle["after"]["config/live.local.json"])
            self.assertEqual(len(updated["sources"]), 2)
            self.assertEqual(updated["sources"][0]["id"], data["sources"][0]["id"])
            self.assertTrue(updated["sources"][1]["collection_reviewed"])
            self.assertEqual(json.loads(path.read_text()), data)
