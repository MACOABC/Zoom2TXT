"""Fuentes sintéticas del asistente y un cliente de Gemini que no usa la red."""

import os
import unittest
from unittest.mock import MagicMock, patch

import test_hardening as base

from zoom2txt.rag_engine import ingest_file
from zoom2txt.storage import atomic_write

KEY = "AIzaSyTestFakeKeyForUnitTest123456"  # gitleaks:allow (clave ficticia)


def long_text(seed: str, paragraphs: int = 14, words: int = 180) -> str:
    return "\n\n".join(
        " ".join(f"{seed}{p}_{w}" for w in range(words)) + f" tema {seed} número {p}"
        for p in range(paragraphs)
    )


class AssistantTestCase(unittest.TestCase):
    """Con una clave ficticia y un cliente falso: ``self.client`` recibe los pedidos."""

    tearDown = base.HardeningTests.tearDown

    def setUp(self):
        base.HardeningTests.setUp(self)
        self.client = MagicMock()
        for change in (
            patch.dict(os.environ, {"GEMINI_API_KEY": KEY}),
            patch("google.genai.Client", return_value=self.client),
        ):
            change.start()
            self.addCleanup(change.stop)

    def source(self, name: str, text: str, course: str = "c1", course_name: str = "Curso 1") -> int:
        path = self.s.transcripts_dir / f"{name}_Para_NotebookLM.txt"
        atomic_write(path, text)
        return ingest_file(self.s, path, course_id=course, course_name=course_name)
