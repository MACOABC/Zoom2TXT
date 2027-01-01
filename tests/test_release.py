"""Lo que se publica: la misma versión en todas partes y documentos sin enlaces rotos."""

import re
import tomllib
import unittest
from pathlib import Path

from zoom2txt import __version__

ROOT = Path(__file__).resolve().parents[1]


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8-sig")


class ReleaseTests(unittest.TestCase):
    def test_every_file_names_the_same_version(self):
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")
        project = tomllib.loads(read("pyproject.toml"))["project"]
        self.assertEqual(project["version"], __version__)
        self.assertTrue(read("LEEME.txt").startswith(f"ZOOM2TXT GEMINI {__version__}"))
        latest = re.search(r"^## (\S+)", read("CHANGELOG.md"), re.MULTILINE)
        self.assertEqual(latest.group(1), __version__)
        info = read("assets/version_info.txt")
        numbers = ",".join([*__version__.split("."), "0"])
        for expected in (
            f"filevers=({numbers})",
            f"prodvers=({numbers})",
            f"'FileVersion', '{__version__}.0'",
            f"'ProductVersion', '{__version__}'",
        ):
            self.assertIn(expected, info)

    def test_the_documents_link_to_files_that_exist(self):
        documents = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
        self.assertGreater(len(documents), 5)
        for document in documents:
            text = document.read_text(encoding="utf-8-sig")
            for link in re.findall(r"\]\(([^)#\s]+)", text):
                if "://" not in link and not link.startswith("mailto:"):
                    with self.subTest(document=document.name, link=link):
                        self.assertTrue((document.parent / link).exists())


if __name__ == "__main__":
    unittest.main()
