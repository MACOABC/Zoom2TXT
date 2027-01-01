"""Leer documentos y partirlos en trozos: nada se pierde y cada trozo sabe su minuto o página."""

from __future__ import annotations

import json
import random
import unittest

import test_hardening as base
from cache_fixtures import varied

from zoom2txt import library
from zoom2txt.documents import (
    SectionData,
    chunk_sections,
    extract_sections_from_file,
    locator,
    minute_at,
    transcript_sections,
)
from zoom2txt.search import Chunk, without_repeats


def words(tag: str, count: int) -> str:
    return " ".join(f"{tag}{i}" for i in range(count))


def chunk_class(text: str, **options) -> list:
    """Los trozos de una transcripción, como quedan en el índice."""
    return chunk_sections(transcript_sections(text), **options)


def rebuilt(chunks) -> str:
    """El texto original, a partir de sus trozos."""
    saved = [Chunk(c.chunk_index, 1, c.chunk_index, c.content, c.metadata) for c in chunks]
    return "\n\n".join(text for _, text in without_repeats(saved))


class LosslessChunkTests(unittest.TestCase):
    def check(self, paragraphs: list[str], **options) -> list:
        chunks = chunk_sections([SectionData(p) for p in paragraphs], **options)
        self.assertEqual(rebuilt(chunks).split(), " ".join(paragraphs).split())
        limit = options.get("max_words", 800)
        self.assertTrue(all(len(c.content.split()) <= limit for c in chunks))
        self.assertEqual([c.chunk_index for c in chunks], list(range(len(chunks))))
        return chunks

    def test_text_before_and_after_a_giant_paragraph_survives(self):
        # Antes se perdían las 300 palabras previas y las 60 finales.
        self.check([words("a", 300), words("b", 900)])
        self.check([words("b", 900), words("c", 60)])
        self.check([words("a", 250), words("b", 850), words("c", 200), words("d", 870), words("e", 90)])

    def test_random_documents_never_lose_or_repeat_words(self):
        rng = random.Random(35)  # noqa: S311 — datos de prueba reproducibles
        for case in range(300):
            sizes = [rng.choice((1, 3, 40, 180, 324, 326, 700, 801, 1500, 4000)) for _ in range(rng.randint(1, 9))]
            paragraphs = [words(f"c{case}p{i}_", n) for i, n in enumerate(sizes)]
            target = rng.choice((10, 120, 650))
            self.check(
                paragraphs, target_words=target, max_words=target + rng.choice((10, 150)),
                overlap_words=rng.choice((0, 5, 100)),
            )  # fmt: skip

    def test_long_paragraphs_break_at_sentences_and_advance_the_minute(self):
        sentences = " ".join(f"{words(f's{i}_', 19)} fin{i}." for i in range(150))  # 3000 palabras
        chunks = chunk_class(f"[~0:10] {sentences}")
        self.assertTrue(all(c.content.endswith(".") for c in chunks))
        minutes = [c.metadata["approx_minute"] for c in chunks]
        self.assertEqual(minutes[0], 10)
        self.assertEqual(minutes, sorted(minutes))
        self.assertGreater(minutes[-1], 20)

    def test_line_breaks_inside_a_paragraph_are_kept(self):
        code = "def media(x):\n    return sum(x) / len(x)"
        chunks = chunk_sections([SectionData(words("a", 640)), SectionData(code), SectionData("fin")])
        self.assertIn(code, rebuilt(chunks))


    def test_each_chunk_repeats_the_end_of_the_previous_one(self):
        chunks = chunk_class("\n\n".join(varied(f"p{p}_", 180) for p in range(12)))
        self.assertGreaterEqual(len(chunks), 3)
        for before, after in zip(chunks, chunks[1:], strict=False):
            self.assertEqual(before.content.split()[-100:], after.content.split()[:100])
            self.assertEqual(after.metadata["overlap"], 100)
        self.assertTrue(all(600 <= len(c.content.split()) <= 800 for c in chunks[:-1]))


class DocumentFormatTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_notebook_cells_headings_code_and_results(self):
        path = self.root / "Lab.ipynb"
        cells = [
            {"cell_type": "markdown", "source": ["# Regresión lasso\n", "Penaliza coeficientes."]},
            {"cell_type": "code", "source": "modelo.fit(X, y)", "outputs": [
                {"output_type": "stream", "text": ["R2 = 0.91\n"]},
                {"output_type": "display_data", "data": {"image/png": "AAAA"}},
                {"output_type": "error", "ename": "ValueError", "evalue": "X vacío"},
            ]},
        ]  # fmt: skip
        path.write_text(json.dumps({"cells": cells}), encoding="utf-8")
        sections = extract_sections_from_file(path)
        self.assertEqual([s.metadata["cell"] for s in sections], [1, 2])
        self.assertTrue(all(s.metadata["section"] == "Regresión lasso" for s in sections))
        self.assertIn("modelo.fit(X, y)\nResultado:\nR2 = 0.91\nValueError: X vacío", sections[1].text)
        self.assertNotIn("AAAA", sections[1].text)
        (self.root / "roto.ipynb").write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            extract_sections_from_file(self.root / "roto.ipynb")

    def test_word_tables_keep_their_place(self):
        from docx import Document

        doc = Document()
        doc.add_paragraph("Antes de la tabla.")
        table = doc.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Parcial", "30 %"
        doc.add_heading("Entregas", level=1)
        doc.add_paragraph("Después de la tabla.")
        path = self.root / "Silabo.docx"
        doc.save(str(path))
        sections = extract_sections_from_file(path)
        self.assertEqual(sections[0].text, "Antes de la tabla.\n\nParcial | 30 %")
        self.assertEqual(sections[1].metadata, {"section": "Entregas"})
        self.assertIn("Después de la tabla.", sections[1].text)

    def test_grouped_shapes_in_slides_are_read(self):
        from pptx import Presentation
        from pptx.util import Inches

        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        group = slide.shapes.add_group_shape()
        box = group.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1))
        box.text_frame.text = "Texto dentro de un grupo"
        path = self.root / "Clase.pptx"
        deck.save(str(path))
        self.assertEqual(extract_sections_from_file(path)[0].text, "Texto dentro de un grupo")

    def test_html_and_legacy_encoding(self):
        page = self.root / "tema.html"
        page.write_text(
            "<head><title>x</title><style>p{}</style></head><h1>Título</h1><p>Uno &amp; dos</p><script>no()</script>",
            encoding="utf-8",
        )
        self.assertEqual([s.text for s in extract_sections_from_file(page)], ["Título", "Uno & dos"])
        old = self.root / "apunte.txt"
        old.write_bytes("Año académico".encode("cp1252"))
        self.assertEqual(extract_sections_from_file(old)[0].text, "Año académico")
        with self.assertRaises(ValueError):
            extract_sections_from_file(self.root / "video.mp4")

    def test_slides_and_pages_say_where_they_are(self):
        from pptx import Presentation
        from pypdf import PdfWriter

        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[0])
        slide.shapes.title.text = "Principios SOLID"
        slide.placeholders[1].text = "Inversión de dependencias."
        path = self.root / "Clase.pptx"
        deck.save(str(path))
        (section,) = extract_sections_from_file(path)
        self.assertEqual(section.metadata["slide"], 1)
        self.assertIn("diap. 1", locator(section.metadata, "pptx"))
        self.assertIn("Inversión de dependencias.", section.text)
        blank = self.root / "Escaneado.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with blank.open("wb") as file:
            writer.write(file)
        self.assertEqual(extract_sections_from_file(blank), [])  # sin texto, pero sin falla


class TranscriptMinuteTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def check_minutes(self, paragraphs, expected, **options):
        text = "\n\n".join(paragraphs)
        path = self.root / "Clase.txt"
        path.write_text(text, encoding="utf-8")
        sections = extract_sections_from_file(path, source_type="transcript")
        self.assertEqual([s.text for s in sections], paragraphs)
        self.assertEqual([s.metadata["approx_minute"] for s in sections], expected)
        chunks = chunk_class(text, **options)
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
        chunks = chunk_class(text, target_words=10, max_words=20, overlap_words=0)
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
        chunks = chunk_class(text, overlap_words=0)
        labels = [locator(c.metadata, "transcript") for c in chunks]
        self.assertEqual(labels, ["min 0", "min ~35", "1 h 05 min", "~1 h 10 min"])

    def test_a_place_inside_a_chunk_has_its_own_minute(self):
        text = f"[0:10] {varied('a', 140)}\n\n[~0:20] {varied('b', 280)} fin"
        start = {"approx_minute": 10, "exact_minute": True}

        def minute(position):
            found = minute_at(text, position, start)
            return found["approx_minute"], found["exact_minute"]

        self.assertEqual(minute(0), (10, True))
        self.assertEqual(minute(text.index("a50")), (10, True))
        self.assertEqual(minute(text.index("b0")), (20, False))
        self.assertEqual(minute(text.index("fin")), (22, False))  # avanza a 140 palabras por minuto
        self.assertEqual(minute_at(varied("c", 420), 1500, {"approx_minute": 5})["approx_minute"], 7)
        self.assertEqual(minute_at("sin minutos", 4, {"page": 3}), {"page": 3})

    def test_only_spoken_words_are_counted(self):
        path = self.root / "Clase.txt"
        path.write_text("[~0:00] uno dos\n\n[~1:05] tres cuatro cinco.\n", encoding="utf-8")
        self.assertEqual(library.word_count(path), 5)


if __name__ == "__main__":
    unittest.main()
