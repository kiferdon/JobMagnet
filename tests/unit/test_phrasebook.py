import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.application_writer.phrasebook import load_phrasebook, parse_phrasebook

FIXTURE = Path(__file__).parents[1] / "fixtures" / "phrasebook.json"


def variant(**changes):
    data = json.loads(FIXTURE.read_text())
    data.update(changes)
    return json.dumps(data).encode()


class PhrasebookTests(unittest.TestCase):
    def test_fixture_is_valid_and_hashed(self):
        snapshot = parse_phrasebook(FIXTURE.read_bytes())
        self.assertEqual(set(snapshot.phrasebook.languages), {"en", "ru"})
        self.assertEqual(snapshot.phrasebook.languages["ru"].compiler, "xelatex")
        self.assertEqual(len(snapshot.sha256), 64)

    def test_invalid_phrasebooks_are_rejected_without_echoing_content(self):
        cases = {
            "missing language": dict(phrases=[{"en": "Remote"}]),
            "latex in phrase": dict(phrases=[{"en": r"\textbf{Remote}", "ru": "Удалённо"}]),
            "duplicate": dict(phrases=[{"en": "A", "ru": "Б"}, {"en": "A", "ru": "В"}]),
            "untrimmed": dict(phrases=[{"en": " Remote", "ru": "Удалённо"}]),
            "single language": dict(languages={"en": {"compiler": "pdflatex", "preamble": "x"}}),
            "unknown field": dict(extra=True),
            "unknown language": dict(phrases=[{"en": "A", "ru": "Б", "de": "C"}]),
            "wrong version": dict(phrasebook_version=2),
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                parse_phrasebook(variant(**change))
            self.assertEqual(str(caught.exception), "invalid resume phrasebook")
        with self.assertRaises(ValueError):
            parse_phrasebook(b"\xff")
        with self.assertRaises(ValueError):
            parse_phrasebook(b" " * 262145)

    def test_special_characters_are_plain_text(self):
        phrases = [{"en": "C# & R_D 100%", "ru": "C# и R_D 100%"}]
        snapshot = parse_phrasebook(variant(phrases=phrases))
        self.assertEqual(snapshot.phrasebook.phrases[0].en, "C# & R_D 100%")

    def test_header_scope_allows_a_second_meaning_for_the_same_text(self):
        phrases = [
            {"en": "Helsinki, Finland", "ru": "Хельсинки, Финляндия"},
            {"en": "Helsinki, Finland", "ru": "Финляндия", "scope": "header"},
        ]
        snapshot = parse_phrasebook(variant(phrases=phrases))
        self.assertEqual([p.scope for p in snapshot.phrasebook.phrases], ["anywhere", "header"])
        with self.assertRaises(ValueError):
            parse_phrasebook(variant(phrases=[{**phrases[1]}, {**phrases[1]}]))
        with self.assertRaises(ValueError):
            parse_phrasebook(variant(phrases=[{**phrases[0], "scope": "footer"}]))

    def test_load_requires_private_regular_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "phrasebook.json"
            path.write_bytes(FIXTURE.read_bytes())
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "private"):
                load_phrasebook(path)
            path.chmod(0o600)
            self.assertEqual(load_phrasebook(path).phrasebook.phrasebook_version, 1)
            link = Path(directory) / "link.json"
            link.symlink_to(path)
            with self.assertRaisesRegex(ValueError, "private"):
                load_phrasebook(link)


if __name__ == "__main__":
    unittest.main()
