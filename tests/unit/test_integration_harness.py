import unittest
import json
from io import StringIO
import subprocess
from unittest.mock import patch

from scripts.check_local_pipeline import check_pipeline

from scripts.run_integration import validate_project_name


class HarnessTests(unittest.TestCase):
    def test_compiler_build_uses_its_test_project_tag_instead_of_live_tag(self):
        from scripts.run_integration import build_compiler_image

        builds = []

        def runner(args, **kwargs):
            builds.append(args)
            return subprocess.CompletedProcess(args, 0, "synthetic-image", "")

        first = build_compiler_image("jwtest-0123456789ab", StringIO(), runner=runner)
        second = build_compiler_image("jwtest-abcdef012345", StringIO(), runner=runner)
        self.assertNotEqual(first, second)
        for args, image in zip(builds, [first, second]):
            self.assertNotEqual(image, "jobmagnique-latex:local")
            self.assertEqual(args[args.index("-t") + 1], image)

    def test_recovery_waits_for_new_message_and_pending_work_completion(self):
        reads = []

        def compose(args):
            if args[-1] == "messages":
                reads.append(True)
                count = 4 if len(reads) == 1 else 5
                return json.dumps(
                    [{"vacancy_id": str(i), "body": "Remote C++ Systems C++"} for i in range(count)]
                )
            return json.dumps(
                {
                    "pending_outbox": 1 if len(reads) < 3 else 0,
                    "unfinished_jobs": 0,
                    "failed_jobs": 0,
                }
            )

        with patch("scripts.check_local_pipeline.time.sleep"):
            messages = check_pipeline(compose, submit=False, expected_messages=5)
        self.assertEqual(len(messages), 5)
        self.assertGreaterEqual(len(reads), 3)

    def test_unrelated_projects_cannot_be_restarted_or_removed(self):
        for name in ["jobmagnique", "production", "jwtest-main", "", "jwtest-0123456789ab --all"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_project_name(name)
        self.assertEqual(validate_project_name("jwtest-0123456789ab"), "jwtest-0123456789ab")


class OwnedNetworkCleanupTests(unittest.TestCase):
    def test_cleanup_removes_only_empty_networks_with_exact_owned_project_label(self):
        import json
        import subprocess
        from scripts.run_integration import cleanup_project_networks

        project = "jwtest-123456abcdef"
        calls = []

        def runner(args, **kwargs):
            calls.append(args)
            if args[2] == "ls":
                return subprocess.CompletedProcess(
                    args, 0, "aaaaaaaaaaaa\nbbbbbbbbbbbb\ncccccccccccc\n", ""
                )
            if args[2] == "inspect":
                ident = args[-1]
                data = {
                    "Labels": {
                        "com.docker.compose.project": project
                        if ident != "bbbbbbbbbbbb"
                        else "jobmagnique-live"
                    },
                    "Containers": {"live": {}} if ident == "cccccccccccc" else {},
                }
                return subprocess.CompletedProcess(args, 0, json.dumps([data]), "")
            return subprocess.CompletedProcess(args, 0, "", "")

        cleanup_project_networks(project, runner=runner)
        self.assertEqual([c[-1] for c in calls if c[2] == "rm"], ["aaaaaaaaaaaa"])
        with self.assertRaises(ValueError):
            cleanup_project_networks("jobmagnique-live", runner=runner)
