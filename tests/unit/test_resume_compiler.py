"""Compilation must be isolated and reject unusable documents."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from job_watcher.application_writer.compiler import (
    CompilerSettings,
    CompileError,
    compile_resume,
    validate_quality,
)


class ResumeCompilerTests(unittest.TestCase):
    def test_existing_baseline_overflow_does_not_allow_new_or_larger_overflow(self):
        settings = CompilerSettings(
            image="test", engine="pdflatex", allowed_overflows_pt=[5.0, 5.0]
        )

        def info(values):
            return dict(
                pages=1,
                text="C++ resume",
                log="\n".join(
                    "Overfull \\hbox (" + str(value) + "pt too wide)" for value in values
                ),
            )

        validate_quality(info([5.0, 5.0]), settings)
        for values in ([5.0, 5.0, 5.0], [5.1], [8.0]):
            with self.subTest(values=values), self.assertRaises(CompileError):
                validate_quality(info(values), settings)

    def test_failed_compilation_retains_private_diagnostics_without_exposing_them_in_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "main.tex").write_text("synthetic")

            def runner(args, **kwargs):
                mount = next(
                    value
                    for value in args
                    if value.startswith("type=bind,src=") and ",dst=/output" in value
                )
                output = Path(mount.split(",src=", 1)[1].split(",dst=", 1)[0])
                (output / "compiler.log").write_bytes(b"font unavailable: private diagnostic")
                return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"")

            with self.assertRaises(CompileError) as caught:
                compile_resume(
                    root, CompilerSettings(image="test", engine="pdflatex"), runner=runner
                )
            self.assertIn(b"font unavailable", caught.exception.diagnostics)
            self.assertNotIn("private diagnostic", str(caught.exception))

    def test_quality_rejects_blank_overflow_missing_glyph_and_excess_pages(self):
        settings = CompilerSettings(image="test", engine="pdflatex", max_pages=1)
        for info in [
            dict(pages=1, text="", log=""),
            dict(pages=2, text="C++ resume", log=""),
            dict(pages=1, text="C++ resume", log="Missing character: There is no X"),
            dict(pages=1, text="C++ resume", log="Overfull \\hbox (3.2pt too wide)"),
        ]:
            with self.subTest(info=info), self.assertRaises(CompileError):
                validate_quality(info, settings)

    def test_container_is_bounded_and_removed_after_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "main.tex").write_text("synthetic")
            calls = []

            def runner(args, **kwargs):
                calls.append(args)
                if args[1] == "run":
                    raise subprocess.TimeoutExpired(args, 1)
                return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

            with self.assertRaises(CompileError):
                compile_resume(
                    root,
                    CompilerSettings(image="test", engine="pdflatex", timeout_seconds=1),
                    runner=runner,
                )
            run = calls[0]
            self.assertIn("--read-only", run)
            self.assertEqual(run[run.index("--network") + 1], "none")
            self.assertIn("--memory", run)
            self.assertIn("--pids-limit", run)
            self.assertEqual(calls[-1][1:3], ["rm", "-f"])
            self.assertEqual(calls[-1][-1], run[run.index("--name") + 1])
