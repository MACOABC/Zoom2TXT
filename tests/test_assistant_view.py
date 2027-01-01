"""La página del asistente, de punta a punta: solo la respuesta de Google es simulada."""

from __future__ import annotations

import os
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_hardening as base
from assistant_fixtures import AssistantTestCase
from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtWidgets import QDialog, QFileDialog, QMenu, QMessageBox
from ui_fixtures import observe, wait_until

from zoom2txt import study
from zoom2txt.gui import assistant_view
from zoom2txt.gui.assistant_view import SUGGESTIONS, AssistantView
from zoom2txt.gui.chat import SourcePeekDialog
from zoom2txt.gui.study_dialogs import StudySetupDialog
from zoom2txt.storage import atomic_write

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


class OpenMenu(QMenu):
    """Un menú que no se queda esperando un clic: la prueba elige la opción."""

    last: OpenMenu

    def exec(self, *_):
        OpenMenu.last = self


CLASS = (
    "[0:12] La derivada mide el cambio instantáneo de una función.\n\n"
    "[0:20] El examen parcial es el martes 5 de octubre."
)


class PageTestCase(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.s.smart_search = False
        self.requests: list[dict] = []
        self.answers("La derivada mide el cambio [1].")

    def tearDown(self):
        self.doCleanups()  # la página y sus hilos terminan antes de borrar la carpeta
        super().tearDown()

    def page(self) -> AssistantView:
        view = AssistantView(self.s)
        self.addCleanup(self.close, view)
        view.resize(1200, 800)
        view.refresh()
        self.assertTrue(wait_until(lambda: not view.busy()))
        return view

    @staticmethod
    def close(view: AssistantView) -> None:
        view.stop()
        wait_until(lambda: not view.busy())
        view.close()
        view.deleteLater()
        base.APP.processEvents()

    def answers(self, *replies) -> None:
        """Lo que contesta Google, en orden: texto partido con «|» o un error."""
        pending = list(replies)

        def stream(**request):
            self.requests.append(request)
            reply = pending.pop(0) if len(pending) > 1 else pending[0]
            if isinstance(reply, Exception):
                raise reply
            for piece in reply.split("|"):
                yield NS(text=piece)

        self.client.models.generate_content_stream.side_effect = stream

    def ask(self, view: AssistantView, question: str) -> None:
        view.composer.set_text(question)
        view.composer.send_btn.click()
        self.finish(view)

    def finish(self, view: AssistantView) -> None:
        self.assertTrue(wait_until(lambda: not view.generating() and view._question is None))
        base.APP.processEvents()

    def sent(self) -> str:
        return self.requests[-1]["contents"][-1]["parts"][0]["text"]

    def menu(self, button) -> dict[str, object]:
        """Las opciones del menú que abre un botón."""
        with patch.object(assistant_view, "QMenu", OpenMenu):
            button.click()
        return {action.text(): action for action in OpenMenu.last.actions() if action.text()}

    @staticmethod
    def marked(view: AssistantView) -> list[str]:
        return sorted(source["title"] for source in view.sources.active())


class ConversationTests(PageTestCase):
    def test_an_answer_is_saved_with_its_citations(self):
        source = self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        view = self.page()
        self.assertEqual(view.course_name(), "Cálculo I")
        self.assertEqual(view.chat_title.fullText(), "Nueva conversación")
        self.assertIn(SUGGESTIONS[0], [b.text() for b in view.chat_view.findChildren(assistant_view.QPushButton)])
        self.answers("La derivada |mide el cambio [1].| El parcial es el 5 de octubre [1].")
        self.ask(view, "¿Qué es una derivada?")
        question, answer = view.messages()
        self.assertEqual(question["content"], "¿Qué es una derivada?")
        self.assertEqual(
            answer["content"], "La derivada mide el cambio [1]. El parcial es el 5 de octubre [2]."
        )
        self.assertEqual([c["locator"] for c in answer["citations"]], ["min 12", "min 20"])
        self.assertEqual({c["source_id"] for c in answer["citations"]}, {source})
        self.assertEqual(answer["meta"]["mode"], "full")
        self.assertEqual(view.chat_title.fullText(), "¿Qué es una derivada?")
        self.assertEqual(view.composer.text(), "")
        shown = view.chat_view.messages()[-1]
        self.assertIn('href="cite:2"', shown.html())
        self.assertEqual(shown.mode_chip.text(), "Fuentes completas")
        (chip,) = shown.sources_host.findChildren(assistant_view.QPushButton)
        self.assertEqual(chip.text(), "[1][2] Semana 1")
        # La siguiente pregunta lleva la conversación.
        self.ask(view, "¿Y su regla?")
        texts = [message["parts"][0]["text"] for message in self.requests[-1]["contents"][:2]]
        self.assertEqual(texts[0], "¿Qué es una derivada?")
        self.assertIn("mide el cambio.", texts[1])

    def test_each_course_keeps_its_own_conversations(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        self.source("Fisica_Semana01", "Leyes de Newton y cinemática.", "fis", "Física I")
        view = self.page()
        view.course_combo.setCurrentIndex(view.course_combo.findData("calc"))
        self.ask(view, "Primera de cálculo")
        first = view._session_id
        view.new_chat_btn.click()
        self.assertEqual((view.messages(), view.chat_view.messages()), ([], []))
        self.ask(view, "Segunda de cálculo")
        view.course_combo.setCurrentIndex(view.course_combo.findData("fis"))
        self.assertEqual(view.messages(), [])
        view.course_combo.setCurrentIndex(view.course_combo.findData("calc"))
        self.assertEqual(view.chat_title.fullText(), "Segunda de cálculo")
        options = self.menu(view.sessions_btn)
        self.assertEqual(len([text for text in options if "de cálculo" in text]), 2)
        next(action for text, action in options.items() if text.startswith("Primera")).trigger()
        self.assertEqual(view._session_id, first)
        self.assertEqual(len(view.chat_view.messages()), 2)
        for answer, left in ((NO, 2), (YES, 1)):
            with patch.object(QMessageBox, "question", return_value=answer):
                view.delete_btn.click()
            self.assertEqual(len(view._saved_sessions()), left)
        self.assertEqual(view.chat_title.fullText(), "Segunda de cálculo")
        again = self.page()  # al volver a abrir la app sigue ahí
        again.course_combo.setCurrentIndex(again.course_combo.findData("calc"))
        self.assertEqual(again.chat_title.fullText(), "Segunda de cálculo")

    def test_stopping_keeps_what_was_written(self):
        self.source("Calculo_Semana01", CLASS)
        hold = threading.Event()
        self.addCleanup(hold.set)

        def stream(**_):
            yield NS(text="La derivada mide el cambio [1]. Ade")
            hold.wait(10)
            yield NS(text="más.")

        self.client.models.generate_content_stream.side_effect = stream
        view = self.page()
        view.composer.set_text("¿Qué es una derivada?")
        view.composer.send_btn.click()
        self.assertTrue(view.composer.send_btn.isHidden())
        self.assertFalse(view.new_chat_btn.isEnabled())
        self.assertTrue(wait_until(lambda: view._question and view._question.text))
        view._paint_stream()
        self.assertIn("mide el cambio.", view.chat_view.messages()[-1].html())  # aún sin números
        view.composer.stop_btn.click()
        self.finish(view)
        self.assertEqual(view.messages()[-1]["content"], "La derivada mide el cambio [1]. Ade")
        self.assertEqual(view.chat_view.messages()[-1].note_chip.text(), "Detenida")
        self.assertFalse(view.composer.send_btn.isHidden())
        self.assertTrue(view.new_chat_btn.isEnabled())

    def test_stopping_before_any_word_gives_the_question_back(self):
        hold = threading.Event()
        self.addCleanup(hold.set)
        started = threading.Event()

        def stream(**_):
            yield NS(text="\n")
            started.set()
            hold.wait(10)
            yield NS(text="tarde")

        self.client.models.generate_content_stream.side_effect = stream
        view = self.page()
        view.composer.set_text("¿Qué es una derivada?")
        view.composer.send_btn.click()
        self.assertTrue(wait_until(started.is_set))
        view.composer.stop_btn.click()
        self.finish(view)
        self.assertEqual(view.composer.text(), "¿Qué es una derivada?")
        self.assertEqual(view.messages(), [])

    def test_a_late_piece_of_a_stopped_answer_is_ignored(self):
        view = self.page()
        self.ask(view, "¿Qué es una derivada?")
        stopped = view.ask_worker
        with patch("sys.excepthook") as error:
            stopped.chunk_received.emit("tarde")
            stopped.reset.emit()
        error.assert_not_called()

        hold = threading.Event()
        self.addCleanup(hold.set)

        def stream(**_):
            yield NS(text="Una integral suma.")
            hold.wait(10)

        self.client.models.generate_content_stream.side_effect = stream
        view.composer.set_text("¿Y una integral?")
        view.composer.send_btn.click()
        self.assertTrue(wait_until(lambda: view._question and view._question.text))
        stopped.chunk_received.emit("tarde")
        self.assertEqual(view._question.text, "Una integral suma.")
        hold.set()
        self.finish(view)

    def test_a_failure_gives_the_question_back(self):
        self.source("Calculo_Semana01", CLASS)
        view = self.page()
        self.answers(ConnectionError("connection refused"))
        self.ask(view, "¿Qué es una derivada?")
        self.assertEqual(view.composer.text(), "¿Qué es una derivada?")
        self.assertEqual((view.messages(), view.chat_view.messages()), ([], []))
        self.assertEqual(view.banner.tone(), "error")
        self.assertIn("Internet", view.banner.text())
        self.answers("La derivada mide el cambio [1].")
        view.composer.send_btn.click()
        self.finish(view)
        self.assertEqual(len(view.messages()), 2)
        self.assertTrue(view.banner.isHidden())

    def test_the_limit_per_minute_counts_down(self):
        self.source("Calculo_Semana01", CLASS)
        view = self.page()
        self.answers(RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 15s"))
        self.ask(view, "¿Qué es una derivada?")
        self.assertEqual(view.composer.text(), "¿Qué es una derivada?")
        self.assertIn("15 s", view.banner.text())
        self.assertFalse(view.composer.send_btn.isEnabled())
        sent = len(self.requests)
        view.composer.input.submitted.emit()  # Enter tampoco pregunta mientras tanto
        self.assertEqual((len(self.requests), view.generating()), (sent, False))
        view._wait_seconds = 1
        view._tick_countdown()
        self.assertTrue(view.composer.send_btn.isEnabled())
        self.assertFalse(view._countdown_timer.isActive())
        self.assertEqual(view.banner.tone(), "success")

    def test_the_daily_limit_says_when_it_comes_back(self):
        self.source("Calculo_Semana01", CLASS)
        view = self.page()
        self.answers(RuntimeError("429 quota GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
        self.ask(view, "¿Qué es una derivada?")
        self.assertIn("3:00 de Lima", view.banner.text())
        self.assertFalse(view._countdown_timer.isActive())
        self.assertTrue(view.composer.send_btn.isEnabled())

    def test_without_a_key_the_page_explains_how_to_get_one(self):
        self.source("Calculo_Semana01", CLASS)
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            view = self.page()
            self.assertFalse(view.connect_btn.isHidden())
            self.assertIn("action:connect", view.chat_view.toHtml())
            asked = observe(view.settings_requested)
            view.composer.set_text("¿Qué vimos?")
            view.composer.send_btn.click()
            self.assertEqual(asked, [("accounts",)])
            self.assertEqual(view.composer.text(), "¿Qué vimos?")  # no se pierde
            view.chat_view.link_clicked.emit("action:connect")
            self.assertEqual(len(asked), 2)
            with patch.object(assistant_view, "KeyGuideDialog") as guide:
                view.chat_view.link_clicked.emit("action:guide")
            guide.return_value.exec.assert_called_once()
        self.assertEqual(self.requests, [])
        view.refresh()
        self.assertTrue(view.connect_btn.isHidden())

    def test_preferences_are_remembered(self):
        self.s.blackboard_url = "https://campus.example.edu"
        self.source("Calculo_Semana01", CLASS)
        view = self.page()
        self.assertTrue(view.composer.grounding_btn.isChecked())
        view.composer.grounding_btn.click()
        combo = view.composer.model_combo
        combo.setCurrentIndex(combo.findData("gemini-3.8-flash"))
        combo.activated.emit(combo.currentIndex())
        self.assertEqual((self.s.ai_grounding, self.s.gemini_model), ("tutor", "gemini-3.8-flash"))
        self.ask(view, "¿Qué es una derivada?")
        self.assertEqual(self.requests[-1]["model"], "gemini-3.8-flash")
        self.assertIn("Más allá de tus apuntes", self.requests[-1]["config"].system_instruction)
        again = self.page()
        self.assertFalse(again.composer.grounding_btn.isChecked())
        self.assertEqual(again.composer.model_combo.currentData(), "gemini-3.8-flash")

    def test_a_citation_opens_its_sentence_and_then_the_reader(self):
        source = self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        view = self.page()
        self.answers("La derivada mide el cambio [1]. El parcial es el 5 de octubre [1].")
        self.ask(view, "¿Qué es una derivada?")
        opened: list[SourcePeekDialog] = []
        with patch.object(SourcePeekDialog, "exec", lambda dialog: opened.append(dialog)):
            view.chat_view.messages()[-1].cite_clicked.emit(1)
        (peek,) = opened
        self.assertEqual((peek.title.text(), peek.counter.text()), ("Semana 1", "Cita 1 de 2"))
        self.assertIn("Cálculo I · min 12", peek.place.text())
        self.assertEqual(len(peek.body.extraSelections()), 1)
        peek.following.click()
        self.assertEqual(peek.counter.text(), "Cita 2 de 2")
        self.assertFalse(peek.following.isEnabled())
        read = observe(view.read_requested)
        peek._open()
        ((path, options),) = read
        self.assertEqual(Path(path).name, "Calculo_Semana01_Para_NotebookLM.txt")
        self.assertEqual(options["source_id"], source)
        self.assertIn("El examen parcial es el martes 5", options["quote"])

    def test_the_conversation_can_be_exported(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        view = self.page()
        with patch.object(QMessageBox, "information") as empty:
            view.export_btn.click()
        empty.assert_called_once()
        self.ask(view, "¿Qué es una derivada?")
        target = self.root / "charla.md"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")):
            view.export_btn.click()
        text = target.read_text(encoding="utf-8")
        for part in ("# Cálculo I", "¿Qué es una derivada?", "- [1] Calculo_Semana01 (Cálculo I, min 12): «"):
            self.assertIn(part, text)


class SourceTests(PageTestCase):
    def test_what_is_marked_is_what_it_reads(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        self.source("Calculo_Semana09", "Series de Taylor y convergencia.", "calc", "Cálculo I")
        view = self.page()
        self.assertEqual(self.marked(view), ["Calculo_Semana01", "Calculo_Semana09"])
        self.assertIn("caben completas", view.sources.meter.text())
        self.assertEqual(view.composer.summary.fullText(), "2 fuentes marcadas")
        view.sources.mark_menu.aboutToShow.emit()
        choices = {action.text(): action for action in view.sources.mark_menu.actions()}
        for text, titles in (
            ("Semanas 1 a 7 (parcial)", ["Calculo_Semana01"]),
            ("Semanas 8 a 16 (final)", ["Calculo_Semana09"]),
            ("Solo materiales", []),
            ("Solo clases", ["Calculo_Semana01", "Calculo_Semana09"]),
            ("Ninguna", []),
        ):
            choices[text].trigger()
            self.assertEqual(self.marked(view), titles, text)
        self.assertIn("conocimiento general", view.composer.summary.fullText())
        self.ask(view, "¿Qué es una derivada?")
        self.assertEqual(self.sent(), "¿Qué es una derivada?")
        self.assertEqual(view.chat_view.messages()[-1].mode_chip.text(), "Conocimiento general")
        item = next(item for item, source in view.sources.items() if "Semana01" in source["title"])
        item.setCheckState(0, assistant_view.Qt.CheckState.Checked)  # con el ratón, una por una
        self.assertTrue(wait_until(lambda: view.composer.summary.fullText() == "1 fuente marcada"))
        self.ask(view, "¿Y ahora?")
        self.assertIn("### Clase: Calculo_Semana01", self.sent())
        self.assertNotIn("Taylor", self.sent())
        self.assertEqual(self.marked(self.page()), ["Calculo_Semana01"])  # se recuerda

    def test_titles_are_friendly_and_the_real_name_can_be_searched(self):
        raw = "AprendizDeMaquina755_Semana05_2026-09-22_198c495c"
        self.source(raw, "Regresión logística y la función sigmoide.", "ml", "Aprendizaje de Máquina")
        self.source("AprendizDeMaquina755_Semana06", "Árboles de decisión.", "ml", "Aprendizaje de Máquina")
        view = self.page()
        (first, _), (second, _) = view.sources.items()
        self.assertEqual(first.text(0), "Semana 5 · 22/09/2026")
        self.assertIn(raw, first.toolTip(0))
        for query, hidden in (("198c495c", (False, True)), ("semana 6", (True, False)), ("", (False, False))):
            view.sources.search.setText(query)
            self.assertEqual((first.isHidden(), second.isHidden()), hidden, query)
        view.sources.search.setText("semana 6")
        view.sources.mark_menu.aboutToShow.emit()
        view.sources.mark_menu.actions()[0].trigger()  # «Solo las que se ven (1)»
        self.assertEqual(self.marked(view), ["AprendizDeMaquina755_Semana06"])

    def test_one_course_or_all_of_them(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        self.source("Fisica_Semana01", "Leyes de Newton y cinemática.", "fis", "Física I")
        view = self.page()
        self.assertEqual(len(view.sources.active()), 1)
        view.all_courses_btn.setChecked(True)
        self.assertEqual(view.scope(), (None, True))
        self.assertFalse(view.course_combo.isEnabled())
        self.assertEqual(len(view.sources.active()), 2)
        self.assertEqual(view.sources.tree.topLevelItemCount(), 2)
        physics = view.sources.tree.topLevelItem(1)
        physics.setCheckState(0, assistant_view.Qt.CheckState.Unchecked)  # el curso entero
        self.assertEqual(self.marked(view), ["Calculo_Semana01"])
        self.ask(view, "¿Qué es una derivada?")
        self.assertEqual(view.store.list_chat_sessions(None, True)[0]["messages"], 2)
        view.all_courses_btn.setChecked(False)
        self.assertEqual(view.messages(), [])

    def test_asking_about_one_class_leaves_only_that_one(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        self.source("Calculo_Semana02", "Series de Taylor.", "calc", "Cálculo I")
        self.source("Fisica_Semana01", "Leyes de Newton.", "fis", "Física I")
        view = self.page()
        view.focus_on_path(str(self.s.transcripts_dir / "Calculo_Semana01_Para_NotebookLM.txt"))
        self.assertEqual((view.course_name(), self.marked(view)), ("Cálculo I", ["Calculo_Semana01"]))
        self.assertIn("solo con «Semana 1»", view.status.text())
        fresh = self.s.transcripts_dir / "Fisica_Semana02_Para_NotebookLM.txt"  # aún sin incorporar
        atomic_write(fresh, "Energía cinética y potencial.")
        view.focus_on_path(str(fresh))
        self.assertEqual(self.marked(view), ["Fisica_Semana02"])
        view.focus_on_path(str(self.root / "no existe.txt"))
        self.assertIn("vacío o no tiene texto", view.status.text())

    def test_files_can_be_added_removed_and_brought_back(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        view = self.page()
        notes, empty = self.root / "formulario.txt", self.root / "vacio.txt"
        atomic_write(notes, "Fórmulas del curso.")
        atomic_write(empty, " ")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in (notes, empty, self.root / "clase.mp4")])
        view.dropEvent(NS(mimeData=lambda: mime, acceptProposedAction=lambda: None))
        self.assertTrue(wait_until(lambda: not view.busy() and "sumó 1 archivo" in view.status.text()))
        self.assertIn("No se encontró texto en: vacio.txt.", view.status.text())
        added = next(s for s in view.sources.sources() if "formulario" in s["title"])
        self.assertEqual(added["course_id"], "calc")
        view.sources.remove_requested.emit(added)
        self.assertEqual(self.marked(view), ["Calculo_Semana01"])
        self.assertTrue(notes.is_file())
        view.add_menu.aboutToShow.emit()
        restore = next(a for a in view.add_menu.actions() if a.text() == "Recuperar lo que quitaste (1)")
        restore.trigger()
        self.assertTrue(wait_until(lambda: not view.busy()))
        self.assertEqual(len(view.store.list_knowledge_sources(all_courses=True)), 2)

    def test_files_added_while_it_reads_wait_their_turn(self):
        view = self.page()
        note = self.root / "apuntes.txt"
        note.write_text("La integral es el área bajo la curva.", encoding="utf-8")
        hold = threading.Event()
        self.addCleanup(hold.set)
        with patch("zoom2txt.knowledge.sync_transcripts", side_effect=lambda *_: hold.wait(10) * 0):
            view.sync()
            view.add_files([note])
            self.assertIn("en cuanto termine", view.status.text())
            hold.set()
            self.assertTrue(wait_until(lambda: "sumó 1 archivo" in view.status.text()))
        self.assertTrue(wait_until(lambda: not view.busy()))

    def test_new_classes_appear_by_themselves(self):
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")
        view = self.page()
        atomic_write(self.s.transcripts_dir / "Calculo_Semana02_Para_NotebookLM.txt", "Series de Taylor.")
        view.refresh()
        self.assertTrue(wait_until(lambda: not view.busy() and "1 fuente nueva" in view.status.text()))
        self.assertEqual(len(view.store.list_knowledge_sources(all_courses=True)), 2)

    def test_the_panel_hides_when_there_is_no_room(self):
        self.source("Calculo_Semana01", CLASS)
        view = self.page()
        view.setMinimumSize(400, 400)  # como dentro de la ventana, que puede ser más angosta
        view.show()
        view.resize(640, 700)
        base.APP.processEvents()
        self.assertTrue(view.sources.isHidden())
        self.assertEqual(view.composer.grounding_btn.text(), "Solo fuentes")
        view.resize(1200, 700)
        base.APP.processEvents()
        self.assertFalse(view.sources.isHidden())


class StudyTests(PageTestCase):
    def setUp(self):
        super().setUp()
        self.source("Calculo_Semana01", CLASS, "calc", "Cálculo I")

    def test_a_tool_writes_in_the_conversation_and_can_focus_on_a_topic(self):
        view = self.page()
        view.composer.set_text("la derivada")
        view.tool_btns["resumen"].click()
        self.finish(view)
        self.assertEqual(view.messages()[0]["content"], "Resumen · la derivada")
        self.assertIn("Céntrate en: la derivada.", self.sent())
        view.sources.mark(lambda _: False)
        with patch.object(QMessageBox, "information") as warning:
            view.tool_btns["resumen"].click()
        warning.assert_called_once()
        self.assertEqual(len(self.requests), 1)

    def test_a_deck_is_saved_to_repeat_it_for_free(self):
        view = self.page()
        reply = '{"cards": [{"front": "Derivada", "back": "Mide el cambio instantáneo.", "source": 1}]}'
        self.client.models.generate_content.return_value = NS(text=reply)
        opened: list[study.StudyResult] = []

        def show(dialog):
            opened.append(dialog.result)

        with (
            patch.object(StudySetupDialog, "exec", return_value=QDialog.DialogCode.Accepted),
            patch.object(assistant_view.FlashcardsDialog, "exec", show),
        ):
            view.tool_btns["flashcards"].click()
            self.finish(view)
            self.assertEqual(opened[0].items[0]["front"], "Derivada")
            self.assertEqual(opened[0].citations[0]["locator"], "min 12")
            self.assertEqual(self.client.models.generate_content.call_count, 1)
            saved = next(a for t, a in self.menu(view.saved_btn).items() if t.startswith("Tarjetas"))
            self.assertIn("Cálculo I (1)", saved.text())
            saved.trigger()
        self.assertEqual(opened[1].items, opened[0].items)
        self.assertEqual(self.client.models.generate_content.call_count, 1)
        for answer, left in ((NO, 1), (YES, 0)):
            with patch.object(QMessageBox, "question", return_value=answer):
                self.menu(view.saved_btn)
                (delete,) = OpenMenu.last.findChildren(QMenu)
                delete.actions()[0].trigger()
            self.assertEqual(len(study.list_decks(view.store)), left)

    def test_cancelling_the_setup_spends_nothing(self):
        view = self.page()
        with patch.object(StudySetupDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            view.tool_btns["quiz"].click()
        self.assertFalse(view.generating())
        self.client.models.generate_content.assert_not_called()


if __name__ == "__main__":
    unittest.main()
