"""T21. La identidad de la entrega coincide en los archivos publicados.

Cierre manual del paquete (nota 13): el responsable de publicación registra
el paquete entregable, responsable, fecha y resultado. En Windows desechable
sin red, perfiles reales, claves ni FFmpeg global, usa carpetas temporales
sintéticas y el ffmpeg.exe distribuido. Ejecuta el --self-test del EXE y
comprueba en el JSON passed=true y version=3.3.0. La publicación queda
pendiente hasta registrar la evidencia del paquete final.
"""

import ast
import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def test_python_and_project_metadata_both_identify_current_version(self):
        # pyproject también contiene la versión del SDK de Google.
        with (ROOT / "pyproject.toml").open("rb") as stream:
            self.assertEqual(tomllib.load(stream)["project"]["version"], "3.4.0")
        code = ast.parse((ROOT / "zoom2txt" / "__init__.py").read_text(encoding="utf-8-sig"))
        versions = [
            ast.literal_eval(node.value)
            for node in code.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
        ]
        self.assertEqual(versions, ["3.4.0"])

    def test_windows_resource_identifies_file_and_product(self):
        info = (ROOT / "assets" / "version_info.txt").read_text(encoding="utf-8-sig")
        for field in ("filevers", "prodvers"):
            self.assertRegex(info, rf"\b{field}\s*=\s*\(\s*3\s*,\s*4\s*,\s*0\s*,\s*0\s*\)")
        for field, version in (("FileVersion", "3.4.0.0"), ("ProductVersion", "3.4.0")):
            self.assertRegex(info, rf"""['"]{field}['"]\s*,\s*['"]{re.escape(version)}['"]""")

    def test_current_release_leads_readme_and_changelog(self):
        first_line = (ROOT / "LEEME.txt").read_text(encoding="utf-8-sig").splitlines()[0]
        self.assertTrue(first_line.startswith("ZOOM2TXT GEMINI 3.4.0"), first_line)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8-sig")
        heading = next((line for line in changelog.splitlines() if line.startswith("## ")), "")
        self.assertTrue(heading.startswith("## 3.4.0"), heading)

    def test_audit_accounts_for_all_findings_decisions_and_assumptions(self):
        path = ROOT / "docs" / "AUDITORIA_3.3.0.md"
        self.assertTrue(path.is_file(), "Falta la auditoría de la versión 3.3.0")
        report = path.read_text(encoding="utf-8-sig")
        for prefix, count in (("H", 36), ("D", 6), ("S", 7), ("R", 8)):
            for number in range(1, count + 1):
                with self.subTest(prefix=prefix, number=number):
                    self.assertRegex(report, rf"\b{prefix}{number}\b")
