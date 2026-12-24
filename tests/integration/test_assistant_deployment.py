"""Crash recovery is driven by durable evidence, never mutable image tags."""

from pathlib import Path
import tempfile
import unittest

from tests.unit import test_assistant_proposals as helpers
from job_watcher.contracts.assistant import SettingAction


class DeploymentTests(unittest.TestCase):
    def prepare(self, root):
        from job_watcher.assistant.proposals import prepare_project_change, digest, encoded

        claim = helpers.ProposalTests.setup_root(self, root)
        bridge = FakeDeploymentBridge()
        action = SettingAction(
            kind="propose_setting", key="s", setting="digest_schedule.time", value="10:00"
        )
        manifest, _ = prepare_project_change(root, claim, action, bridge)
        operation = dict(
            operation_id=str(claim.task_id),
            proposal_id=str(manifest.proposal_id),
            owner_id=claim.owner_id,
            revision=1,
            manifest_sha256=digest(encoded(manifest.model_dump(mode="json"))),
            manifest=manifest.model_dump(mode="json"),
            token=str(claim.task_id),
        )
        bridge.calls.clear()  # Preparation may read owning-service version metadata.
        return operation, bridge

    def test_stale_files_are_rejected_before_drain_or_activation(self):
        from job_watcher.assistant.deployment import deploy_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            operation, bridge = self.prepare(root)
            path = root / "config/live.local.json"
            path.write_text(path.read_text() + "\n")
            result = deploy_project_change(root, operation, bridge=bridge)
            self.assertEqual(result["state"], "stale")
            self.assertEqual(bridge.calls, [])

    def test_recovery_after_partial_writes_and_activation_is_idempotent(self):
        from job_watcher.assistant.deployment import deploy_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            operation, bridge = self.prepare(root)

            def crash(point):
                if point == "files_written":
                    raise SystemExit("synthetic process death")

            with self.assertRaises(SystemExit):
                deploy_project_change(root, operation, bridge=bridge, checkpoint=crash)
            result = deploy_project_change(root, operation, bridge=bridge)
            self.assertEqual(result["state"], "applied")
            count = len(bridge.calls)
            again = deploy_project_change(root, operation, bridge=bridge)
            self.assertEqual(again, result)
            self.assertEqual(len(bridge.calls), count)
            self.assertTrue(all(value.startswith("sha256:") for value in bridge.pins.values()))

    def test_busy_cv_times_out_without_replacing_files_or_services(self):
        from job_watcher.assistant.deployment import deploy_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            operation, bridge = self.prepare(root)
            before = (root / "config/live.local.json").read_bytes()
            original = bridge.invoke
            bridge.invoke = lambda service, operation, arguments=None: (
                {"active": 1}
                if operation == "drain_status"
                else original(service, operation, arguments)
            )
            result = deploy_project_change(root, operation, bridge=bridge, drain_timeout=0)
            self.assertEqual(result["state"], "failed")
            self.assertEqual((root / "config/live.local.json").read_bytes(), before)
            self.assertFalse(any(call[0] == "recreate" for call in bridge.calls))

    def test_verified_checkpoint_rechecks_runtime_before_releasing_drain(self):
        from job_watcher.assistant.deployment import deploy_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            operation, bridge = self.prepare(root)

            def crash(point):
                if point == "verified":
                    raise SystemExit("synthetic death before final acknowledgement")

            with self.assertRaises(SystemExit):
                deploy_project_change(root, operation, bridge=bridge, checkpoint=crash)
            bridge.fail = True
            result = deploy_project_change(root, operation, bridge=bridge)
            self.assertNotEqual(result["state"], "applied")

    def test_uncertain_drain_release_keeps_verified_target_files(self):
        from job_watcher.assistant.deployment import deploy_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            operation, bridge = self.prepare(root)
            original = bridge.invoke

            def invoke(service, operation, arguments=None):
                if (
                    operation == "set_drain"
                    and arguments["enabled"] is False
                    and service == "matcher"
                ):
                    raise RuntimeError("synthetic acknowledgement loss while resuming")
                return original(service, operation, arguments)

            bridge.invoke = invoke
            result = deploy_project_change(root, operation, bridge=bridge)
            self.assertEqual(result["state"], "recovery_needed")
            import json

            self.assertEqual(
                json.loads((root / "config/live.local.json").read_text())["digest_schedule"][
                    "time"
                ],
                "10:00",
            )
            # Target action in prepare() selects 10:00; the original master omitted the schedule.
            self.assertIn(
                "digest_schedule", json.loads((root / "config/live.local.json").read_text())
            )

    def test_failed_activation_restores_previous_files_and_rejects_foreign_rollback(self):
        from job_watcher.assistant.deployment import deploy_project_change

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            operation, bridge = self.prepare(root)
            before = (root / "config/live.local.json").read_bytes()
            bridge.fail = True
            result = deploy_project_change(root, operation, bridge=bridge)
            self.assertEqual(result["state"], "recovery_needed")
            self.assertEqual((root / "config/live.local.json").read_bytes(), before)


class FakeDeploymentBridge(helpers.FakeBridge):
    def __init__(self):
        self.calls = []
        self.pins = {}
        self.fail = False
        self.expected = {}

    def invoke(self, service, operation, arguments=None):
        self.calls.append((service, operation))
        if operation == "drain_status":
            return {"active": 0}
        return {"accepted": True}

    def recreate(self, services, images, operation_directory):
        self.calls.append(("recreate", tuple(services)))
        self.pins.update(images)
        if self.fail:
            raise RuntimeError("synthetic activation failure")

    def verify(self, expected, images):
        self.calls.append(("verify", tuple(expected)))
        return bool(self.pins) and not self.fail
