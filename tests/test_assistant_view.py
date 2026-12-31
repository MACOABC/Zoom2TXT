"""La página del asistente, el lector, la paleta y las ventanas de estudio."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from assistant_fixtures import AssistantTestCase
from ui_fixtures import window_for

from zoom2txt import study
from zoom2txt.gui.gemini_key import KeyGuideDialog
from zoom2txt.gui.main_window import PAGE_ASSISTANT
from zoom2txt.rag_engine import RAGResponse
from zoom2txt.storage import StateStore, atomic_write


class InterfaceTests(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self._kept = []

    def tearDown(self):
        self.doCleanups()  # la ventana y sus hilos se cierran antes de borrar la carpeta
        for widget in self._kept:
            widget.close()
            widget.deleteLater()
        super().tearDown()

    def keep(self, widget):
        self._kept.append(widget)
        return widget

    def window(self):
        return self.enterContext(window_for(self.s))

    def test_markdown_renderer_links_only_real_citations(self):
        from zoom2txt.gui.markdown import render_markdown_to_html

        html = render_markdown_to_html(
            "## Título\n\nTexto **fuerte** con cita [1] y falsa [9].\n\n- uno\n- dos\n\n"
            "| A | B |\n|---|---|\n| 1 | 2 |\n\n```python\nprint('<hola>')\n```\n\n> nota",
            {1, 2},
        )
        self.assertIn('href="cite:1"', html)
        self.assertNotIn('href="cite:9"', html)
        self.assertIn("[9]", html)
        self.assertIn("<b>fuerte</b>", html)
        self.assertIn("<li", html)
        self.assertIn("<th", html)
        self.assertIn("print(&#x27;&lt;hola&gt;&#x27;)", html)
        self.assertNotIn("<script", render_markdown_to_html("<script>alert(1)</script>"))
        self.assertEqual(render_markdown_to_html(""), "")
        legacy = render_markdown_to_html("Dato [Curso: Redes | Fuente: Clase 1].")
        self.assertIn("Curso: Redes | Fuente: Clase 1", legacy)

    def test_command_palette_ranks_actions_and_searches_content(self):
        from zoom2txt.gui.command_palette import CommandPalette, match_score

        self.assertGreater(match_score("bib", "Ir a Biblioteca"), 0)
        self.assertGreater(match_score("Ir a", "Ir a Biblioteca"), match_score("bib", "Ir a Biblioteca"))
        self.assertGreater(match_score("configuracion", "Abrir configuración"), 0)  # sin tilde
        self.assertEqual(match_score("zzz", "Ir a Biblioteca"), 0)
        self.source("Economia_Semana03", "La elasticidad precio de la demanda mide sensibilidad.")
        window = self.window()
        ran = []
        actions = window._palette_actions()
        self.assertTrue(any(a["title"] == "Buscar clases nuevas" for a in actions))
        palette = CommandPalette(
            window,
            [dict(icon="search", title="Ir a Biblioteca", hint="", run=lambda: ran.append("lib"))],
            window._palette_search,
        )
        entries = palette.entries_for("elasticidad")
        self.assertEqual(entries[-1]["title"], "Economia_Semana03")
        self.assertIn("[[elasticidad]]", entries[-1]["snippet"])
        self.assertEqual([e["title"] for e in palette.entries_for("bibl")], ["Ir a Biblioteca"])
        palette.close()

    def test_reader_finds_and_counts_matches(self):
        from zoom2txt.gui.reader_dialog import ReaderDialog

        path = self.s.transcripts_dir / "Lectura_Semana01_Para_NotebookLM.txt"
        atomic_write(path, "La derivada mide el cambio.\n\nOtra derivada parcial.\n\nFin.")
        reader = ReaderDialog(self.s, path, query="¿qué es la derivada?")
        self.keep(reader)
        self.assertEqual(reader.search.text(), "derivada")
        self.assertEqual(reader.match_count(), 2)
        self.assertEqual(reader.count_label.text(), "1/2")
        reader.find_next()
        self.assertEqual(reader.count_label.text(), "2/2")
        reader.find_next()
        self.assertEqual(reader.count_label.text(), "1/2")
        self.assertIn("palabras", reader.meta_label.text())
        self.assertEqual(reader.title_label.fullText(), "Lectura_Semana01")

    def test_assistant_focus_sessions_and_streamed_answer(self):
        first = self.source("Calculo_Semana01", "Derivadas e integrales definidas.", "calc", "Cálculo I")
        self.source("Calculo_Semana02", "Series de Taylor y convergencia.", "calc", "Cálculo I")
        window = self.window()
        window.navigate(PAGE_ASSISTANT)
        view = window.assistant
        self.assertEqual(len(view.get_active_source_ids()), 2)
        window.ask_about(str(self.s.transcripts_dir / "Calculo_Semana01_Para_NotebookLM.txt"))
        self.assertEqual(view.get_active_source_ids(), [first])
        self.assertIn("caben completas", view.context_meter.text())

        # Respuesta en streaming: burbujas provisionales y persistencia al terminar.
        view._pending_question = "¿Qué es una derivada?"
        view._pending_user = view.chat_view.add_message("user")
        view._pending_user.set_user_text("¿Qué es una derivada?")
        view._pending_reply = view.chat_view.add_message("assistant")
        view._on_chunk("La derivada ")
        view._on_chunk("mide el cambio [1].")
        view._paint_stream()
        self.assertIn("mide el cambio", view.chat_view.toHtml())
        citation = {"n": 1, "source_id": first, "source_title": "Calculo_Semana01", "course_name": "Cálculo I",
                    "source_type": "transcript", "locator": "clase completa", "path": "", "snippet": "Derivadas"}
        view._asked_in = ("calc", False, "Cálculo I", None)
        view._on_query_done(
            "¿Qué es una derivada?",
            RAGResponse(
                answer="La derivada mide el cambio [1].", citations=[citation], chunks=[],
                model_used="gemini-3.5-flash-lite", mode="full", input_tokens=30, output_tokens=9,
            ),
        )  # fmt: skip
        messages = view.store.get_chat_messages(view._session_id)
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[1]["meta"]["mode"], "full")
        self.assertEqual(messages[1]["citations"][0]["n"], 1)
        self.assertIn('href="cite:1"', view.chat_view.toHtml())
        reply = view.chat_view.messages()[-1]
        self.assertEqual(reply.citation(1)["source_title"], "Calculo_Semana01")
        self.assertFalse(reply.sources_host.isHidden())

        # Nueva conversación en el mismo curso; la anterior sigue disponible.
        previous = view._session_id
        view._new_chat()
        self.assertIsNone(view._session_id)
        self.assertEqual(view.chat_view.messages(), [])
        view._select_session(previous)
        self.assertEqual(len(view.chat_view.messages()), 2)

        # Un fallo devuelve la pregunta al cuadro de texto y quita lo provisional.
        view._pending_question = "pregunta pendiente"
        view._pending_user = view.chat_view.add_message("user")
        view._pending_reply = view.chat_view.add_message("assistant")
        view._on_query_failed("sin conexión")
        self.assertEqual(view.input_edit.toPlainText(), "pregunta pendiente")
        self.assertEqual(len(view.chat_view.messages()), 2)
        self.assertEqual(view.rate_limit_banner.tone(), "error")
        view._on_rate_limited(3600, "cuota diaria")
        self.assertIn("cuota gratuita de hoy", view.rate_limit_banner.text())
        self.assertFalse(view._countdown_timer.isActive())

    def test_flashcards_and_quiz_dialogs(self):
        from zoom2txt.gui.study_dialogs import FlashcardsDialog, QuizDialog

        cards = study.StudyResult(
            kind="flashcards", tool="flashcards", title="Mazo",
            items=[{"front": f"P{i}", "back": f"R{i}", "source": 0} for i in range(3)],
        )  # fmt: skip
        deck = FlashcardsDialog(cards)
        self.keep(deck)
        self.assertEqual(deck.text.text(), "P0")
        deck.flip()
        self.assertEqual(deck.text.text(), "R0")
        deck._mark(True)
        self.assertEqual((deck.text.text(), deck.counter.text()), ("P1", "2 / 3"))
        deck._mark(False)
        self.assertIn("1 sabidas · 1 por repasar", deck.summary.text())

        store = StateStore(self.s)
        quiz = study.StudyResult(
            kind="quiz", tool="quiz", title="Examen",
            items=[
                {"question": "2+2", "options": ["3", "4", "5", "6"], "answer": 1, "explanation": "Suma.", "source": 0},
                {"question": "3+3", "options": ["6", "7", "8", "9"], "answer": 0, "explanation": "", "source": 0},
            ],
        )  # fmt: skip
        study.save_deck(store, quiz, "c1")
        dialog = QuizDialog(quiz, store)
        self.keep(dialog)
        self.assertFalse(dialog.next_btn.isEnabled())
        dialog.choose(1)
        dialog.choose(2)  # ya respondida: se ignora
        self.assertEqual(dialog.feedback.tone(), "success")
        dialog._next()
        dialog.choose(3)
        self.assertEqual(dialog.feedback.tone(), "error")
        self.assertIn("La respuesta es A", dialog.feedback.text())
        dialog._next()
        self.assertEqual(dialog.score(), (1, 2))
        self.assertEqual(dialog.pages.currentIndex(), 1)
        self.assertEqual(study.list_decks(store, "quiz")[0]["attempts"][0]["score"], 1)
        dialog.restart()
        self.assertEqual(dialog.pages.currentIndex(), 0)

    def test_friendly_titles_keep_real_names_available(self):
        from zoom2txt.library import friendly_title

        raw = "AprendizDeMaquina755_Semana05_2026-09-22_198c495c"
        self.assertEqual(friendly_title(raw), "Semana 5 · 22/09/2026")
        self.assertEqual(
            friendly_title(raw, with_course=True), "AprendizDeMaquina755 · Semana 5 · 22/09/2026"
        )
        self.assertEqual(friendly_title("Calculo_Clase03"), "Clase 3")
        self.assertEqual(friendly_title("semana_1.2_v8.pptx_6ce1a2b3", is_class=False), "semana_1.2_v8.pptx")
        self.assertEqual(
            friendly_title("Silabo_Arquitectura_Semana01", is_class=False), "Silabo_Arquitectura_Semana01"
        )
        self.assertEqual(friendly_title("Notas sueltas"), "Notas sueltas")
        self.source(raw, "Regresión logística y la función sigmoide.", "ml", "Aprendizaje de Máquina")
        window = self.window()
        window.navigate(PAGE_ASSISTANT)
        view = window.assistant
        item = view._iter_source_items()[0]
        self.assertEqual(item.text(0), "Semana 5 · 22/09/2026")
        self.assertIn(raw, item.toolTip(0))
        view.sources_search.setText("198c495c")  # el filtro también busca en el nombre real
        self.assertFalse(item.isHidden())
        view.sources_search.setText("no existe")
        self.assertTrue(item.isHidden())
        view.sources_search.setText("")
        view.week_filter_combo.setCurrentIndex(view.week_filter_combo.findData("final"))
        self.assertEqual(view.get_active_source_ids(), [])  # semana 5 no entra en el final
        view.week_filter_combo.setCurrentIndex(view.week_filter_combo.findData("parcial"))
        self.assertEqual(len(view.get_active_source_ids()), 1)

    def test_one_course_or_all_of_them(self):
        self.source("Calculo_Semana01", "Derivadas e integrales definidas.", "calc", "Cálculo I")
        self.source("Fisica_Semana01", "Leyes de Newton y cinemática.", "fis", "Física I")
        window = self.window()
        window.navigate(PAGE_ASSISTANT)
        view = window.assistant
        self.assertIs(window.stack.currentWidget(), view)
        self.assertFalse(view.is_all_courses_mode())
        self.assertEqual(len(view.get_active_source_ids()), 1)

        view.all_courses_btn.setChecked(True)
        self.assertTrue(view.is_all_courses_mode())
        self.assertFalse(view.course_combo.isEnabled())
        self.assertEqual(len(view.get_active_source_ids()), 2)
        view.week_filter_combo.setCurrentIndex(view.week_filter_combo.findData("parcial"))
        self.assertEqual(len(view.get_active_source_ids()), 2)
        view.week_filter_combo.setCurrentIndex(view.week_filter_combo.findData("final"))
        self.assertEqual(view.get_active_source_ids(), [])

    def test_a_minute_limit_keeps_the_question_written(self):
        view = self.window().assistant
        view.input_edit.setPlainText("¿Cuál es la relación entre derivada y velocidad?")
        view._on_rate_limited(15, "Límite alcanzado")
        self.assertEqual(
            view.input_edit.toPlainText(), "¿Cuál es la relación entre derivada y velocidad?"
        )
        self.assertIn("15 s", view.rate_limit_banner.text())
        self.assertFalse(view.send_btn.isEnabled())
        view._countdown_remaining = 1
        view._tick_countdown()
        self.assertTrue(view.send_btn.isEnabled())
        self.assertFalse(view._countdown_timer.isActive())
        self.assertEqual(view.rate_limit_banner.tone(), "success")

    def test_without_a_key_the_page_explains_how_to_get_one(self):
        self.source("Calculo_Semana01", "Derivadas e integrales definidas.")
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            window = self.window()
            window.navigate(PAGE_ASSISTANT)
            view = window.assistant
            self.assertFalse(view.connect_btn.isHidden())
            self.assertIn("action:connect", view.chat_view.toHtml())
            asked = []
            view.settings_requested.disconnect()
            view.settings_requested.connect(asked.append)
            view._trigger_quick_prompt("¿Qué vimos?")
            self.assertEqual(asked, ["accounts"])
            self.assertEqual(view.input_edit.toPlainText(), "¿Qué vimos?")  # no se pierde
        guide = self.keep(KeyGuideDialog())
        self.assertIn("clave de Gemini", guide.windowTitle())


if __name__ == "__main__":
    unittest.main()
