"""Leer una clase dentro de la app: buscar, llegar a la frase citada y lo que se ve en pantalla."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_hardening as base
from assistant_fixtures import AssistantTestCase
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel
from ui_fixtures import observe, wait_until, window_for

from zoom2txt.assistant import Assistant
from zoom2txt.class_cards import save
from zoom2txt.gui.class_card import CardRow
from zoom2txt.gui.command_palette import CommandPalette, match_score
from zoom2txt.gui.highlight import ScreenText
from zoom2txt.gui.markdown import render_markdown_to_html
from zoom2txt.gui.reader_dialog import ReaderDialog
from zoom2txt.knowledge import class_source
from zoom2txt.library import friendly_title
from zoom2txt.storage import StateStore, atomic_write

RISK = "Un riesgo combina la probabilidad de una amenaza con su impacto."
TASK = "Para el martes traigan la lista de riesgos de su casa."
CARD = {
    "resumen": "Qué es un riesgo.",
    "temas": [{"titulo": "Riesgo", "idea": "Combina probabilidad con impacto.", "pasaje": 1}],
    "avisos": [
        {"tipo": "tarea", "texto": "Traer la lista de riesgos.", "fecha": "2026-09-08", "pasaje": 1}
    ],
}


class ReaderTests(AssistantTestCase):
    def tearDown(self):
        self.doCleanups()
        super().tearDown()

    def write(self, name: str, text: str) -> Path:
        path = self.s.transcripts_dir / f"{name}_Para_NotebookLM.txt"
        atomic_write(path, text)
        return path

    def reader(self, path: Path, **options) -> ReaderDialog:
        reader = ReaderDialog(path, **options)
        self.addCleanup(reader.deleteLater)
        self.addCleanup(reader.close)
        return reader

    def test_it_finds_counts_and_goes_around(self):
        path = self.write("Lectura_Semana01", "La derivada mide.\n\nOtra derivada parcial.\n\nFin.")
        reader = self.reader(path, find="derivada")
        self.assertEqual(reader.search.text(), "derivada")
        counts = [reader.count_label.text()]
        for step in (1, 1, -1):
            reader._step(step)
            counts.append(reader.count_label.text())
        self.assertEqual(counts, ["1/2", "2/2", "1/2", "2/2"])
        reader.search.setText("no está")
        reader._step(1)
        self.assertEqual(reader.count_label.text(), "0")
        self.assertIn("7 palabras", reader.meta_label.text())
        self.assertEqual(reader.title_label.fullText(), "Lectura · Semana 1")
        asked = observe(reader.ask_requested)
        reader.ask_button.click()
        self.assertEqual(asked, [(str(path),)])

    def test_the_card_works_as_an_index(self):
        path = self.write("Datos_Semana02_2026-09-01", f"[0:00] {RISK}\n\n[0:30] {TASK}\n\n{'x ' * 200}")
        ai = Assistant(self.s)
        self.client.models.generate_content.return_value = NS(text=json.dumps(CARD))
        reader = self.reader(path, ai=ai, store=ai.store, find="riesgo")
        self.assertFalse(reader.card.isHidden())
        self.assertFalse(reader.card.prepare_btn.isHidden())
        reader.card.prepare_btn.click()
        self.assertFalse(reader.card.prepare_btn.isEnabled())
        self.assertTrue(wait_until(reader.card.prepare_btn.isHidden))

        topic, notice = reader.card.findChildren(CardRow)
        self.assertIn("Tarea · mar 08/09", [label.text() for label in notice.findChildren(QLabel)])
        notice.clicked.emit()
        self.assertEqual(reader.search.text(), "")
        (selection,) = reader.view.extraSelections()
        self.assertEqual(selection.cursor.selectedText(), TASK)
        QTest.keyClick(topic, Qt.Key.Key_Return)
        (selection,) = reader.view.extraSelections()
        self.assertEqual(selection.cursor.selectedText(), RISK)
        reader.card.copy_btn.click()
        self.assertIn("**Riesgo** (min 0)", base.APP.clipboard().text())

        path.write_text(path.read_text(encoding="utf-8") + " corregido", encoding="utf-8")
        again = self.reader(path, ai=ai, store=ai.store)
        self.assertIn("cambió", again.card.note.text())
        again.card_button.click()
        self.assertTrue(again.card.isHidden())

    def test_a_card_that_fails_explains_why(self):
        path = self.write("Datos_Semana02_2026-09-01", f"[0:00] {RISK}")
        ai = Assistant(self.s)
        self.client.models.generate_content.side_effect = RuntimeError("API key not valid")
        reader = self.reader(path, ai=ai, store=ai.store)
        reader.card.prepare_btn.click()
        self.assertTrue(wait_until(reader.card.prepare_btn.isEnabled))
        self.assertIn("La clave API no es válida", reader.card.note.text())
        with patch.dict("os.environ", {"GEMINI_API_KEY": ""}):
            keyless = self.reader(path, ai=ai, store=ai.store)
        self.assertTrue(keyless.card.prepare_btn.isHidden())
        self.assertIn("clave de Gemini", keyless.card.note.text())

    def test_only_classes_have_a_card(self):
        path = self.s.transcripts_dir / "notas.txt"
        atomic_write(path, RISK)
        reader = self.reader(path, ai=Assistant(self.s))
        self.assertTrue(reader.card.isHidden() and reader.card_button.isHidden())

    def test_a_cited_sentence_is_highlighted_and_searches_start_there(self):
        filler = "\n\n".join(f"Párrafo {i} sobre la varianza." for i in range(60))
        path = self.write("Datos_Semana02", f"{filler}\n\nLa mediana resiste\nvalores extremos.\n\n{filler}")
        reader = self.reader(path, quote="La MEDIANA resiste valores extremos.")
        (selection,) = reader.view.extraSelections()
        marked = selection.cursor.selectedText()
        self.assertEqual(marked.replace("\u2029", " "), "La mediana resiste valores extremos.")
        reader.search.setText("varianza")
        reader._step(1)
        self.assertEqual(reader.count_label.text(), "61/120")  # la primera después de la cita
        missing = self.reader(path, quote="Esta frase no está en el archivo.")
        self.assertEqual(missing.view.extraSelections(), [])

    def test_a_missing_or_empty_file_is_explained(self):
        for path in (self.write("Vacía", " "), self.s.transcripts_dir / "ya no existe.txt"):
            reader = self.reader(path)
            self.assertIn("No hay texto que mostrar", reader.view.toPlainText())
            self.assertFalse(reader.ask_button.isEnabled())

    def test_what_the_assistant_already_read_opens_without_its_file(self):
        path = self.s.materials_dir / "guia.html"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, "<p>Guía de subredes.</p>")
        from zoom2txt.knowledge import ingest_file

        source = ingest_file(self.s, path, "c1", "Redes")
        path.unlink()
        reader = self.reader(path, store=StateStore(self.s), source_id=source)
        self.assertIn("Guía de subredes.", reader.view.toPlainText())

    def test_a_deleted_class_opens_with_what_the_assistant_kept(self):
        path = self.write("Datos_Semana02_2026-09-01", f"[0:00] {RISK}")
        ai = Assistant(self.s)
        source = class_source(self.s, ai.store, path)
        save(ai.store, source, {"summary": "Riesgos.", "topics": [], "notices": []}, "modelo")
        path.unlink()
        reader = self.reader(path, ai=ai, store=ai.store, source_id=source["id"])
        self.assertIn(RISK, reader.view.toPlainText())
        self.assertFalse(reader.open_file.isEnabled())
        self.assertTrue(reader.card.note.isHidden())  # no dice que el texto cambió


class ScreenTextTests(unittest.TestCase):
    def found(self, text: str, wanted: str) -> list[str]:
        """Lo resaltado, contando los lugares como Qt (un emoji ocupa dos)."""
        units = text.encode("utf-16-le")
        return [
            units[start * 2 : end * 2].decode("utf-16-le")
            for start, end in ScreenText(text).find(wanted)
        ]

    def test_accents_case_and_line_breaks_do_not_matter(self):
        text = "🎓 Regresión\n  LOGÍSTICA: la regresión lineal no."
        self.assertEqual(self.found(text, "regresion logistica"), ["Regresión\n  LOGÍSTICA"])
        self.assertEqual(self.found(text, "lineal regresión"), ["Regresión", "regresión", "lineal"])
        self.assertEqual(self.found("Las derivadas y derivar", "función derivada"), ["derivadas"])
        self.assertEqual(self.found(text, "…"), [])


class PaletteTests(AssistantTestCase):
    def test_it_ranks_actions_and_searches_what_was_said(self):
        self.assertGreater(match_score("bib", "Ir a Biblioteca"), 0)
        self.assertGreater(match_score("Ir a", "Ir a Biblioteca"), match_score("bib", "Ir a Biblioteca"))
        self.assertGreater(match_score("configuracion", "Abrir configuración"), 0)  # sin tilde
        self.assertEqual(match_score("zzz", "Ir a Biblioteca"), 0)
        self.source("Economia_Semana03", "La elasticidad precio de la demanda mide sensibilidad.")
        with window_for(self.s) as window:
            titles = [action["title"] for action in window._palette_actions()]
            self.assertIn("Buscar clases nuevas", titles)
            library = {"icon": "search", "title": "Ir a Biblioteca", "hint": "", "run": lambda: None}
            palette = CommandPalette(window, [library], window._palette_search)
            hit = palette.entries_for("elasticidad")[-1]
            self.assertEqual(hit["title"], "Semana 3")
            self.assertIn("[[elasticidad]]", hit["snippet"])
            self.assertEqual([e["title"] for e in palette.entries_for("bibl")], ["Ir a Biblioteca"])
            palette.close()


class TextOnScreenTests(unittest.TestCase):
    def test_markdown_links_only_real_citations(self):
        html = render_markdown_to_html(
            "## Título\n\nTexto **fuerte** con cita [1] y falsa [9].\n\n- uno\n- dos\n\n"
            "| A | B |\n|---|---|\n| 1 | 2 |\n\n```python\nprint('<hola>')\n```\n\n> nota",
            {1, 2},
        )
        for part in (
            'href="cite:1"',
            "[9]",
            "<b>fuerte</b>",
            "<li",
            "<th",
            "print(&#x27;&lt;hola&gt;&#x27;)",
        ):
            self.assertIn(part, html)
        self.assertNotIn('href="cite:9"', html)
        self.assertNotIn("<script", render_markdown_to_html("<script>alert(1)</script>"))
        self.assertEqual(render_markdown_to_html(""), "")
        legacy = render_markdown_to_html("Dato [Curso: Redes | Fuente: Clase 1].")
        self.assertIn("Curso: Redes | Fuente: Clase 1", legacy)

    def test_a_link_says_where_it_goes(self):
        """Su texto lo escribió el modelo, que pudo copiarlo de un PDF ajeno."""
        html = render_markdown_to_html("Mira [tu campus](https://otro.example.invalid/entrar?x=1).")
        self.assertIn('href="https://otro.example.invalid/entrar?x=1"', html)
        self.assertIn(">tu campus (otro.example.invalid)</a>.", html)
        plain = render_markdown_to_html("[docs.example.invalid](https://docs.example.invalid/a)")
        self.assertIn(">docs.example.invalid</a>", plain)
        broken = render_markdown_to_html('[a](https://x.example.invalid/"onclick="y)')
        self.assertNotIn("<a ", broken)

    def test_friendly_titles(self):
        raw = "AprendizDeMaquina755_Semana05_2026-09-22_198c495c"
        self.assertEqual(friendly_title(raw), "Semana 5 · 22/09/2026")
        self.assertEqual(
            friendly_title(raw, with_course=True), "AprendizDeMaquina755 · Semana 5 · 22/09/2026"
        )
        self.assertEqual(friendly_title("Calculo_Clase03"), "Clase 3")
        self.assertEqual(friendly_title("Notas sueltas"), "Notas sueltas")
        for name, shown in (
            ("semana_1.2_v8.pptx_6ce1a2b3", "semana_1.2_v8.pptx"),
            ("Silabo_Arquitectura_Semana01", "Silabo_Arquitectura_Semana01"),
        ):
            self.assertEqual(friendly_title(name, is_class=False), shown)


if __name__ == "__main__":
    unittest.main()
