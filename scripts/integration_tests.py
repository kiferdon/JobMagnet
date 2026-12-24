"""Real-infrastructure gate: skipped cases are a failed acceptance run."""

import sys
import unittest


def main():
    suite = unittest.defaultTestLoader.discover("tests/integration", top_level_dir=".")

    # Container cases have no Docker socket. The owning host harness runs the
    # compiler acceptance separately and rejects its skips/failures.
    def database_cases(value):
        for item in value:
            if isinstance(item, unittest.TestSuite):
                yield from database_cases(item)
            elif not item.id().startswith("tests.integration.test_resume_compilation."):
                yield item

    suite = unittest.TestSuite(database_cases(suite))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.skipped:
        print("Integration acceptance failed: required cases were skipped.", file=sys.stderr)
    return 0 if result.wasSuccessful() and not result.skipped and result.testsRun else 1


if __name__ == "__main__":
    raise SystemExit(main())
