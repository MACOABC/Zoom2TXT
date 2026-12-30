"""3.5: nada se pierde al leer y trocear, y las fuentes antiguas se releen solas."""

from __future__ import annotations

import json
import random
import sqlite3
import unittest
from contextlib import closing

import test_hardening as base

from zoom2txt import rag_engine as rag
from zoom2txt.documents import (
    INDEX_VERSION,
    SectionData,
    chunk_sections,
    chunk_text,
    extract_sections_from_file,
    join_chunks,
)
from zoom2txt.storage import SCHEMA_VERSION, StateStore, atomic_write


def words(tag: str, count: int) -> str:
    return " ".join(f"{tag}{i}" for i in range(count))


def rebuilt(chunks) -> list[str]:
    return join_chunks([(c.content, c.metadata["overlap"]) for c in chunks]).split()


class LosslessChunkTests(unittest.TestCase):
    def check(self, paragraphs: list[str], **options) -> list:
        chunks = chunk_sections([SectionData(p) for p in paragraphs], **options)
        self.assertEqual(rebuilt(chunks), " ".join(paragraphs).split())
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
        chunks = chunk_text(f"[~0:10] {sentences}", is_transcript=True)
        self.assertTrue(all(c.content.endswith(".") for c in chunks))
        minutes = [c.metadata["approx_minute"] for c in chunks]
        self.assertEqual(minutes[0], 10)
        self.assertEqual(minutes, sorted(minutes))
        self.assertGreater(minutes[-1], 20)

    def test_line_breaks_inside_a_paragraph_are_kept(self):
        code = "def media(x):\n    return sum(x) / len(x)"
        chunks = chunk_sections([SectionData(words("a", 640)), SectionData(code), SectionData("fin")])
        self.assertIn(code, join_chunks([(c.content, c.metadata["overlap"]) for c in chunks]))


class DocumentFormatTests(base.HardeningTests):
    """Reutiliza solo la preparación de carpetas; los casos heredados no se repiten."""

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


# La herencia solo aporta setUp/tearDown.
for _name in [n for n in dir(base.HardeningTests) if n.startswith("test")]:
    setattr(DocumentFormatTests, _name, None)


class ReindexTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_sources_from_older_versions_are_read_again_keeping_their_identity(self):
        path = self.s.transcripts_dir / "Redes_Semana02_Para_NotebookLM.txt"
        text = "\n\n".join([words("a", 300), words("b", 900)])
        atomic_write(path, text)
        store = StateStore(self.s)
        sid = rag.ingest_file(self.s, path, "c1", "Curso", "transcript", store=store)
        with store.connect() as db:  # como quedaba en 3.4.0: índice viejo y sin las primeras 300
            db.execute("UPDATE knowledge_sources SET index_version=1, is_active=0 WHERE id=?", (sid,))
            db.execute("DELETE FROM knowledge_chunks WHERE source_id=? AND chunk_index=0", (sid,))
        engine = rag.RAGEngine(self.s, store)
        self.assertNotIn("a299", engine.source_text(sid).split())
        self.assertEqual(rag.ingest_file(self.s, path, "c1", "Curso", "transcript", store=store), sid)
        self.assertEqual(engine.source_text(sid).split(), text.split())
        with store.connect() as db:
            row = db.execute("SELECT index_version, is_active FROM knowledge_sources WHERE id=?", (sid,)).fetchone()
            before = db.execute("SELECT MIN(id) FROM knowledge_chunks").fetchone()
        self.assertEqual(tuple(row), (INDEX_VERSION, 0))  # la casilla del estudiante se respeta
        rag.ingest_file(self.s, path, "c1", "Curso", "transcript", store=store)
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT MIN(id) FROM knowledge_chunks").fetchone(), before)

    def test_a_version_3_database_is_upgraded_with_a_backup(self):
        store = StateStore(self.s)
        store.put("job", "uno", name="Clase")
        with closing(sqlite3.connect(store.path)) as db:
            db.execute("ALTER TABLE knowledge_sources DROP COLUMN index_version")
            db.execute("PRAGMA user_version=3")
            db.commit()
        upgraded = StateStore(self.s)
        self.assertEqual(upgraded.get("job", "uno")["name"], "Clase")
        with upgraded.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            columns = {r[1] for r in db.execute("PRAGMA table_info(knowledge_sources)")}
        self.assertIn("index_version", columns)
        self.assertTrue(store.path.with_name(f"state-backup-v3-antes-de-v{SCHEMA_VERSION}.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
