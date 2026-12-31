"""Leer una clase dentro de la app: buscar, llegar a la frase citada y lo que se ve en pantalla."""

from __future__ import annotations

import unittest
from pathlib import Path

from assistant_fixtures import AssistantTestCase
from ui_fixtures import observe, window_for

from zoom2txt.gui.command_palette import CommandPalette, match_score
from zoom2txt.gui.highlight import ScreenText
from zoom2txt.gui.markdown import render_markdown_to_html
from zoom2txt.gui.reader_dialog import ReaderDialog
from zoom2txt.library import friendly_title
from zoom2txt.storage import StateStore, atomic_write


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
        self.assertEqual(reader.title_label.fullText(), "Lectura_Semana01")
        asked = observe(reader.ask_requested)
        reader.ask_button.click()
        self.assertEqual(asked, [(str(path),)])

    def test_a_cited_sentence_is_highlighted_and_searches_start_there(self):
        filler = "\n\n".join(f"Párrafo {i} sobre la varianza." for i in range(60))
        path = self.write("Datos_Semana02", f"{filler}\n\nLa mediana resiste\nvalores extremos.\n\n{filler}")
        reader = self.reader(path, title="Semana 2", quote="La MEDIANA resiste valores extremos.")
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
            self.assertEqual(hit["title"], "Economia_Semana03")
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
