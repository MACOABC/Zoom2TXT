"""Los índices citan el minuto de la transcripción que están mostrando."""

from __future__ import annotations

import unittest

import test_hardening as base
from test_gemini_engine import varied

from zoom2txt import library
from zoom2txt import rag_engine as rag


class RagMarksTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def check_minutes(self, paragraphs, expected, **options):
        text = "\n\n".join(paragraphs)
        path = self.root / "Clase.txt"
        path.write_text(text, encoding="utf-8")
        sections = rag.extract_sections_from_file(path, source_type="transcript")
        self.assertEqual([s.text for s in sections], paragraphs)
        self.assertEqual([s.metadata["approx_minute"] for s in sections], expected)
        chunks = rag.chunk_text(text, is_transcript=True, **options)
        self.assertEqual([c.metadata["approx_minute"] for c in chunks], expected)
        for para, chunk in zip(paragraphs, chunks, strict=True):
            self.assertIn(para, chunk.content)

    def test_marked_paragraphs_anchor_estimates_and_reset_later_chunks(self):
        paragraphs = [
            f"[~0:00] {varied('uno', 699)}",
            varied("dos", 700),
            f"[~1:05] {varied('tres', 699)}",
        ]
        self.check_minutes(paragraphs, [1, 5, 65])

    def test_small_chunks_use_their_own_mark_after_flush(self):
        paragraphs = [
            f"[~0:00] {varied('uno', 11)}",
            varied("dos", 12),
            f"[~1:05] {varied('tres', 11)}",
        ]
        self.check_minutes(paragraphs, [1, 1, 65], target_words=10, max_words=20, overlap_words=0)

    def test_next_paragraph_replaces_metadata_after_giant_paragraph(self):
        text = f"[~0:02] {varied('larga', 30)}\n\n[~1:05] {varied('fin', 11)}"
        chunks = rag.chunk_text(
            text, is_transcript=True, target_words=10, max_words=20, overlap_words=0
        )
        self.assertTrue(all(c.metadata["approx_minute"] == 2 for c in chunks[:-1]))
        self.assertIn("[~1:05]", chunks[-1].content)
        self.assertEqual(chunks[-1].metadata["approx_minute"], 65)

    def test_unmarked_transcript_still_uses_previous_estimate(self):
        self.check_minutes([varied("a", 700), varied("b", 700), varied("c", 700)], [1, 6, 11])

    def test_optional_tilde_and_seconds_and_nonzero_anchor(self):
        paragraphs = [f"[1:05:30] {varied('primera', 279)}", varied("después", 280)]
        self.check_minutes(paragraphs, [65, 67], target_words=270, max_words=300, overlap_words=0)

    def test_exact_marks_are_cited_without_the_estimate_sign(self):
        text = "\n\n".join(
            [
                f"[0:00] {varied('inicio', 700)}",
                f"[~0:35] {varied('estimado', 700)}",
                f"[1:05] {varied('exacto', 700)}",
                varied("sigue", 700),
            ]
        )
        chunks = rag.chunk_text(text, is_transcript=True, overlap_words=0)
        labels = [rag._locator(c.metadata, "transcript") for c in chunks]
        self.assertEqual(labels, ["min 0", "min ~35", "1 h 05 min", "~1 h 10 min"])

    def test_metrics_count_only_spoken_words_and_prompts_describe_transcription(self):
        path = self.root / "Clase.txt"
        text = "[~0:00] uno dos\n\n[~1:05] tres cuatro cinco.\n"
        path.write_text(text, encoding="utf-8")
        self.assertEqual(library.text_metrics(path), (5, len(text)))
        for prompt in (rag.STRICT_SYSTEM_PROMPT, rag.TUTOR_SYSTEM_PROMPT):
            self.assertNotIn("subtítulos automáticos", prompt.lower())
