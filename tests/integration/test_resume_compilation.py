"""Explicit host Docker compiler acceptance with synthetic documents only."""

import os
from pathlib import Path
import tempfile
import unittest
from io import BytesIO
from zipfile import ZipFile

from job_watcher.application_writer.compiler import CompilerSettings, CompileError, compile_resume


@unittest.skipUnless(
    os.environ.get("JOB_WATCHER_COMPILER_IMAGE"),
    "compiler image acceptance requires explicit JOB_WATCHER_COMPILER_IMAGE",
)
class ResumeCompilationTests(unittest.TestCase):
    def test_empty_tailored_bullets_compile_without_discarding_role_heading(self):
        from job_watcher.application_writer.artifacts import ArtifactStore
        from job_watcher.application_writer.templates import (
            TemplateRegistration,
            register_template,
            render_template,
        )
        from tests.unit.test_resume_inputs import SOURCE

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "bundle"
            bundle.mkdir()
            (bundle / "main.tex").write_text(
                SOURCE.replace(r"\documentclass{moderncv}", r"\documentclass{article}")
            )
            template = register_template(
                bundle,
                TemplateRegistration(
                    template_id="synthetic-cpp",
                    version=1,
                    market="international",
                    language="en",
                ),
                ArtifactStore(root / "artifacts"),
            )
            rendered = render_template(template, {"experience-1": [], "skills-1": ["C++"]})
            result = self.compile(rendered)
            self.assertIn("Example", result.text)
            self.assertIn("C++", result.text)
            self.assertIn("Education", result.text)
            self.assertNotIn("Improved correctness", result.text)

    def compile(self, source, engine="pdflatex", language="en", max_pages=1):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "main.tex").write_text(source)
            return compile_resume(
                root,
                CompilerSettings(
                    image=os.environ["JOB_WATCHER_COMPILER_IMAGE"],
                    engine=engine,
                    language=language,
                    max_pages=max_pages,
                ),
            )

    def test_pdf_and_self_contained_source_bundle(self):
        result = self.compile(
            r"\documentclass{article}\begin{document}C++ engineer building reliable systems.\end{document}"
        )
        self.assertEqual(result.pages, 1)
        self.assertIn("C++", result.text)
        self.assertTrue(result.pdf.startswith(b"%PDF-"))
        with ZipFile(BytesIO(result.source_zip)) as archive:
            self.assertEqual(archive.namelist(), ["main.tex"])

    def test_cyrillic_font_and_extractable_text(self):
        result = self.compile(
            r"\documentclass{article}\usepackage{fontspec}\setmainfont{DejaVu Sans}"
            r"\begin{document}Разработчик C++ и многопоточных систем.\end{document}",
            engine="xelatex",
            language="ru",
        )
        self.assertIn("Разработчик", result.text)

    def test_invalid_latex_is_a_sanitized_failure_with_private_diagnostics(self):
        with self.assertRaises(CompileError) as caught:
            self.compile(r"\documentclass{article}\begin{document}\undefinedcommand\end{document}")
        self.assertEqual(caught.exception.code, "resume_compile_failed")
        self.assertIn(b"Undefined control sequence", caught.exception.diagnostics)

    def test_container_deadline_survives_host_worker_kill(self):
        import signal
        import subprocess
        import sys
        import time

        name = None
        process = None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "bundle"
            bundle.mkdir()
            (bundle / "main.tex").write_text(
                r"\documentclass{article}\begin{document}\loop\iftrue\repeat\end{document}"
            )
            marker = root / "container-name"
            code = """from pathlib import Path
import subprocess,sys
from job_watcher.application_writer.compiler import CompilerSettings,compile_resume

def runner(args,**kwargs):
    if args[1]=='run':Path(sys.argv[2]).write_text(args[args.index('--name')+1])
    return subprocess.run(args,**kwargs)
compile_resume(Path(sys.argv[1]),CompilerSettings(image=sys.argv[3],engine='pdflatex',timeout_seconds=3),runner=runner)
"""
            try:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        code,
                        str(bundle),
                        str(marker),
                        os.environ["JOB_WATCHER_COMPILER_IMAGE"],
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if marker.exists():
                        name = marker.read_text()
                        result = subprocess.run(
                            ["docker", "inspect", "--format", "{{.State.Running}}", name],
                            capture_output=True,
                            text=True,
                            timeout=3,
                        )
                        if result.returncode == 0 and result.stdout.strip() == "true":
                            break
                    time.sleep(0.05)
                else:
                    self.fail("compiler container did not start")
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    result = subprocess.run(
                        ["docker", "inspect", name], capture_output=True, timeout=3
                    )
                    if result.returncode:
                        break
                    time.sleep(0.1)
                else:
                    self.fail("compiler container outlived its independent deadline")
            finally:
                if process and process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                if name:
                    subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
