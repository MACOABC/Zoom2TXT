"""Las páginas: qué muestran con los datos guardados y qué piden al pulsar cada botón."""

import json
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import test_hardening as base
from cache_fixtures import write_cache
from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from ui_fixtures import FakeQueueWorker, class_item, observe, save_inventory, wait_until

from zoom2txt import class_cards
from zoom2txt.ai_gateway import AIAuthError
from zoom2txt.blackboard.registry import Registry
from zoom2txt.core import pipeline
from zoom2txt.gui import (
    activity_dock,
    backlog_view,
    class_card,
    classes_view,
    files,
    material_view,
)
from zoom2txt.gui.activity_dock import ActivityDock
from zoom2txt.gui.backlog_view import BacklogView
from zoom2txt.gui.class_card import AgendaRow
from zoom2txt.gui.classes_view import CHECK, COURSE, DATE, NAME, STATUS, ClassesView
from zoom2txt.gui.history_dialog import HistoryDialog
from zoom2txt.gui.home_view import PAGE_CLASSES, HomeView
from zoom2txt.gui.library_view import LibraryView
from zoom2txt.gui.manual_view import ManualView
from zoom2txt.gui.material_view import MaterialView
from zoom2txt.gui.page_stack import PageStack
from zoom2txt.gui.queue_controller import QueueController
from zoom2txt.knowledge import ingest_file
from zoom2txt.storage import StateStore, digest
from zoom2txt.work_items import job_status
from zoom2txt.workflow import WorkLedger, local_now

CHECKED, UNCHECKED = Qt.CheckState.Checked, Qt.CheckState.Unchecked


class FakeScan(QObject):
    """El hilo de búsqueda visto desde fuera."""

    log = Signal(str)
    needs_login = Signal()
    courses_loaded = Signal(object)
    done = Signal(list)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, settings, parent=None, *, course_id=None):
        super().__init__(parent)
        self.course_id = course_id
        self.running = False
        self.cancel_event = Mock(is_set=Mock(return_value=False))

    def start(self):
        self.running = True

    def isRunning(self):
        return self.running

    def cancel(self):
        self.cancel_event.is_set.return_value = True

    def end(self):
        self.running = False
        self.finished.emit()


class ViewTestCase(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.views = []

    def tearDown(self):
        for view in self.views:  # antes de borrar la carpeta: puede tener algo en marcha
            if hasattr(view, "stop"):
                view.stop()
            for thread in view.findChildren(QThread):
                thread.wait(5_000)
            view.deleteLater()
        base.HardeningTests.tearDown(self)

    def keep(self, view):
        self.views.append(view)
        return view

    def queue(self):
        return self.keep(QueueController(self.s, make_worker=FakeQueueWorker))

    def cells(self, table, column):
        return [table.item(row, column).text() for row in range(table.rowCount())]

    def finished_class(self, number, text="Hola a todos.", **fields):
        """Una clase transcrita y registrada, como la deja el flujo real."""
        item = class_item(number)
        txt = self.s.transcripts_dir / f"Curso_Semana{number:02d}_2026-04-0{number}_Para_NotebookLM.txt"
        txt.write_text(text, encoding="utf-8")
        StateStore(self.s).put(
            "job", item["job_key"], display_name=txt.name.removesuffix("_Para_NotebookLM.txt"),
            course_id=item["course_id"], course_name=item["course_name"], status="done",
            txt=str(txt), txt_hash=digest(txt), **fields,
        )  # fmt: skip
        Registry(self.s).mark_done(item["course_id"], item["meeting_id"], item["name"], txt)
        return item, txt


class PageStackTests(unittest.TestCase):
    def page(self, *children):
        page = QWidget()
        layout = QVBoxLayout(page)
        for child in children:
            layout.addWidget(child)
        return page

    def test_only_the_visible_page_counts(self):
        tall = QWidget()
        tall.setMinimumHeight(800)
        text = QLabel("palabra " * 60)
        text.setWordWrap(True)
        stack = PageStack()
        self.addCleanup(stack.deleteLater)
        stack.add(self.page(text))
        stack.add(self.page(tall))
        self.assertLess(stack.minimumSizeHint().height(), 300)
        stack.show_page(1)
        self.assertGreaterEqual(stack.minimumSizeHint().height(), 800)
        self.assertEqual((stack.index(), stack.page().isHidden()), (1, False))
        stack.show_page(0)
        self.assertGreater(stack.heightForWidth(200), stack.heightForWidth(900))

    def test_a_long_text_is_never_cut(self):
        text = QLabel("palabra " * 60)
        text.setWordWrap(True)
        stack = PageStack()
        stack.add(self.page(text))
        host = QWidget()
        QVBoxLayout(host).addWidget(stack)
        area = QScrollArea()
        self.addCleanup(area.deleteLater)
        area.setWidgetResizable(True)
        area.setWidget(host)
        area.resize(260, 120)
        area.show()

        def whole():
            return text.height() >= text.heightForWidth(text.width())

        self.assertTrue(wait_until(whole))
        text.setText("palabra " * 120)
        self.assertFalse(whole())
        self.assertTrue(wait_until(whole))  # el alto se ajusta si el texto cambia


class HomeTests(ViewTestCase):
    def home(self, queue=None):
        view = self.keep(HomeView(self.s, queue or self.queue()))
        view.refresh()
        return view

    def test_the_agenda_shows_what_the_teachers_asked(self):
        store = StateStore(self.s)
        today = local_now().date()
        path = self.s.transcripts_dir / f"Curso_Semana04_{today}_Para_NotebookLM.txt"
        path.write_text("Lo que se dijo.", encoding="utf-8")
        number = ingest_file(self.s, path, "c1", "Curso Uno", store=store)
        source = next(s for s in store.list_knowledge_sources(all_courses=True) if s["id"] == number)
        days = [(today + timedelta(days=n)).isoformat() for n in range(6)]
        home = self.home()
        self.assertFalse(home.agenda_empty.isHidden())
        save_card(store, source, [("tarea", f"Tarea {n}", day, False) for n, day in enumerate(days)])
        home.refresh()

        rows = home.agenda_card.findChildren(AgendaRow)
        shown = [row for row in rows if not row.isHidden()]
        self.assertEqual(len(shown), 4)
        self.assertEqual(home.agenda_btn.text(), "Ver los 6")
        chips = [row.findChildren(QLabel)[-1].text() for row in shown]
        self.assertEqual(chips, ["hoy", "mañana", "en 2 días", "en 3 días"])
        read = observe(home.read_requested)
        shown[1].clicked.emit()
        expected = {"quote": "Lo que se dijo.", "source_id": number}
        self.assertEqual(read, [(str(path.resolve()), expected)])
        with patch.object(class_card.QDesktopServices, "openUrl") as opened:
            next(b for b in shown[0].findChildren(QPushButton) if "Calendar" in b.toolTip()).click()
        self.assertIn("calendar.google.com", opened.call_args.args[0].toString())
        shown[0].done.emit()
        home.agenda_btn.click()
        rows = [row for row in home.agenda_card.findChildren(AgendaRow) if not row.isHidden()]
        self.assertEqual(len(rows), 5)

    def test_the_main_button_always_offers_the_next_step(self):
        queue = self.queue()
        home = self.home(queue)
        scans, pages = observe(home.scan_requested), observe(home.navigate_requested)
        continued = observe(home.continue_requested)
        self.assertEqual(home.headline.text(), "Empieza buscando tus clases")
        home.main_btn.click()
        self.assertEqual(len(scans), 1)

        items = [class_item(1), class_item(2)]
        save_inventory(self.s, items)
        home.refresh()
        self.assertEqual(home.headline.text(), "Tienes 2 clases por transcribir")
        home.main_btn.click()
        self.assertEqual(pages, [(PAGE_CLASSES,)])

        queue.add(items)
        self.assertEqual(home.main_btn.text(), "Ver el avance")
        queue._worker.finish(0)
        queue._worker.finish(1, "failed", "Sin espacio")
        queue._worker.all_done.emit(1, 1)
        self.assertEqual(home.main_btn.text(), "Continuar")
        home.main_btn.click()
        self.assertEqual([[item["job_key"] for item in items_] for (items_,) in continued],
                         [[items[1]["job_key"]]])  # fmt: skip

        for item in items:
            Registry(self.s).mark_skipped(item["course_id"], item["meeting_id"], "Omitida", "Clase")
        queue.discard(items[1]["job_key"])
        home.refresh()
        self.assertEqual(home.headline.text(), "Estás al día")

    def test_a_half_done_class_shows_how_far_it_got(self):
        item = class_item()
        save_inventory(self.s, [item])
        StateStore(self.s).put("job", item["job_key"], status="transcribing")
        home = self.home()
        texts = [label.text() for label in home.next_card.findChildren(QLabel)]
        self.assertIn("Transcripción a medias", texts)

    def test_missing_accounts_are_asked_once_and_the_button_opens_settings(self):
        home = self.home()
        asked = observe(home.setup_requested)
        self.assertFalse(home.setup_banner.isHidden())
        home.setup_banner.action.click()
        self.assertEqual(len(asked), 1)
        with patch("zoom2txt.gui.home_view.credentials_status", return_value=[]):
            home.refresh()
        self.assertTrue(home.setup_banner.isHidden())

    def test_a_course_with_a_very_long_name_does_not_widen_the_page(self):
        widths = []
        for name in ("Curso", "CURSO " + "MUY LARGO " * 30):
            save_inventory(self.s, [class_item(1, name=name)])
            home = self.home()
            home.resize(1000, 700)
            home.show()
            widths.append(home.minimumSizeHint().width())
        self.assertEqual(*widths)


class WeeksTests(ViewTestCase):
    def test_a_missing_recording_is_reported_only_when_it_can_be_known(self):
        row = {"error": "", "expected": 2, "closed": True, "fresh": True, "missing": 0}
        for change, text in (
            ({}, "Completas"),
            ({"missing": 1}, "Falta 1"),
            ({"missing": 2}, "Faltan 2"),
            ({"missing": 2, "fresh": False}, "Busca para comprobar"),
            ({"missing": 2, "closed": False}, "Semana en curso"),
            ({"expected": 0}, "Sin comparar"),
            ({"expected": None}, "Indica tu horario"),
            ({"error": "403"}, "No se pudo revisar"),
        ):
            with self.subTest(text=text):
                self.assertEqual(backlog_view.week_status({**row, **change})[0], text)

    def test_the_schedule_makes_the_missing_session_visible(self):
        monday = local_now().date() - timedelta(days=local_now().weekday(), weeks=2)
        self.s.term_start = monday.isoformat()
        item = {**class_item(), "start_time": f"{monday} 17:00:00"}
        save_inventory(self.s, [item])
        view = self.keep(BacklogView(self.s))
        view.refresh()
        self.assertIn("Indica cuántas sesiones", view.summary.text())
        WorkLedger(self.s).set_expected(item["course_id"], 2)
        view.refresh()
        self.assertIn("sin grabación publicada", view.summary.text())
        self.assertIn("Falta 1", self.cells(view.table, 5))

    def test_the_schedule_dialog_saves_every_course(self):
        save_inventory(self.s, [class_item(1), class_item(1, "otro", "Otro curso")])
        view = self.keep(BacklogView(self.s))
        changed = observe(view.changed)
        with patch.object(backlog_view.QDialog, "exec", return_value=1):
            view.configure_plan()
        store = StateStore(self.s)
        self.assertEqual(
            [store.get("weekly_plan", course)["count"] for course in ("curso-prueba", "otro")], [2, 2]
        )
        self.assertEqual(len(changed), 1)


class HistoryTests(ViewTestCase):
    def test_every_stored_state_has_a_plain_name(self):
        txt = str(self.finished_class(1)[1])
        for job, text, tone in (
            ({}, "Por transcribir", "neutral"),
            ({"status": "downloaded"}, "Video en esta PC", "info"),
            ({"status": "transcribing"}, "Transcripción a medias", "info"),
            ({"status": "transcribing", "paused": True}, "En pausa", "warning"),
            ({"status": "downloading", "error": "403"}, "Por resolver", "error"),
            ({"status": "sync_pending", "error": "x", "txt": txt}, "Copia pendiente", "warning"),
            ({"status": "done", "paused": True, "txt": txt}, "TXT listo", "success"),
            ({"status": "done", "txt": "borrado.txt"}, "Falta su TXT", "warning"),
            ({"status": "done", "txt": "borrado.txt", "error": "x"}, "Por resolver", "error"),
            ({"status": "waiting_captions"}, "Por transcribir", "neutral"),  # de otra edición
        ):
            with self.subTest(job=job):
                self.assertEqual(job_status(job), (text, tone))

    def test_it_explains_problems_and_offers_only_what_applies(self):
        warnings = [f"tramo {n}: salida escasa" for n in range(5)]
        _, txt = self.finished_class(1, gemini_warnings=warnings)
        _, lost = self.finished_class(2)
        lost.unlink()
        StateStore(self.s).put("job", "a" * 24, display_name="Clase 3", error="Sin espacio")
        dialog = self.keep(HistoryDialog(self.s))
        rows = {dialog._jobs[row]["id"]: row for row in range(dialog.jobs.rowCount())}
        done, missing, failed = (
            rows[key] for key in (class_item(1)["job_key"], class_item(2)["job_key"], "a" * 24)
        )
        self.assertEqual(dialog.jobs.item(done, 1).text(), "TXT listo")
        self.assertIn("tramo 2: salida escasa…", dialog.jobs.item(done, 3).text())
        self.assertEqual(dialog.jobs.item(missing, 1).text(), "Falta su TXT")
        self.assertEqual(dialog.jobs.item(failed, 3).text(), "Sin espacio")
        self.assertTrue(dialog.copies_btn.isHidden())

        read, resumed = observe(dialog.read_requested), observe(dialog.resume)
        dialog.jobs.selectRow(done)
        self.assertTrue(dialog.read_btn.isEnabled())
        self.assertFalse(dialog.resume_btn.isEnabled())
        dialog.read_btn.click()
        self.assertEqual(read[0][0], str(txt))
        dialog.jobs.selectRow(failed)
        self.assertFalse(dialog.read_btn.isEnabled())
        dialog.resume_btn.click()
        self.assertEqual([item["job_key"] for item in resumed[0][0]], ["a" * 24])

    def test_skipped_classes_can_be_restored(self):
        item = class_item()
        save_inventory(self.s, [item])
        Registry(self.s).mark_skipped(item["course_id"], item["meeting_id"], "Omitida", item["name"])
        dialog = self.keep(HistoryDialog(self.s))
        self.assertEqual(dialog.tabs.tabText(1), "Omitidas (1)")
        self.assertEqual(dialog.omitted.item(0, 1).text(), "Omitida por ti")
        dialog.omitted.selectRow(0)
        dialog.restore_btn.click()
        self.assertEqual(dialog.omitted.rowCount(), 0)
        self.assertEqual(len(WorkLedger(self.s).pending()), 1)

    def test_pending_copies_have_their_own_button(self):
        StateStore(self.s).put("job", "a" * 24, display_name="Clase", status="sync_pending")
        dialog = self.keep(HistoryDialog(self.s))
        asked = observe(dialog.copies_requested)
        self.assertFalse(dialog.copies_btn.isHidden())
        dialog.copies_btn.click()
        self.assertEqual(len(asked), 1)

    def test_the_first_half_of_a_split_piece_counts_as_progress_after_restarting(self):
        key = class_item()["job_key"]
        StateStore(self.s).put("job", key, status="transcribing")
        folder, manifest = write_cache(self.s, key, ["Texto de la primera mitad."])
        half = manifest["done"].pop("0")
        (folder / half["file"]).rename(folder / "tramo_01a.txt")
        half.update(file="tramo_01a.txt", start=0.0, end=600.0)
        manifest.update(
            duration=1200.0,
            chunk_seconds=1200,
            pieces=[[0, 1200, 1200, 1200]],
            splits={"0.000+1200.000": {"halves": [[0, 600], [600, 600]], "reason": "respaldo"}},
            spans={"0.000+600.000": half},
        )
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(pipeline.has_partial_transcription(self.s, key))
        (folder / half["file"]).write_text("La mitad fue alterada.", encoding="utf-8")
        self.assertFalse(pipeline.has_partial_transcription(self.s, key))


class ClassesTests(ViewTestCase):
    def classes(self, items=(), queue=None):
        if items:
            save_inventory(self.s, items)
        self.scans = []

        def make_scan(*args, **options):
            self.scans.append(FakeScan(*args, **options))
            return self.scans[-1]

        return self.keep(ClassesView(self.s, queue or self.queue(), make_scan))

    def row(self, view, item):
        return view._rows[item["job_key"]].row()

    def test_it_marks_the_oldest_ones_and_sends_them_in_order(self):
        self.s.batch_size = 2
        items = [class_item(n) for n in (3, 1, 2)]
        view = self.classes(items)
        started = observe(view.start_requested)
        self.assertEqual(self.cells(view.table, NAME), [f"Clase de prueba {n}" for n in (1, 2, 3)])
        self.assertEqual(view.start_btn.text(), "Transcribir 2 clases")
        view.start_btn.click()
        self.assertEqual([item["meeting_id"] for item in started[0][0]], ["reunion-1", "reunion-2"])

    def test_an_edited_name_is_cleaned_and_survives_a_reload(self):
        view = self.classes([class_item()])
        view.table.item(0, NAME).setText('Repaso: "final" / parte 1?')
        view.reload()
        self.assertEqual(view.table.item(0, NAME).text(), "Repaso_ _final_ _ parte 1_")
        self.assertEqual(view.selected()[0]["name"], "Repaso_ _final_ _ parte 1_")
        view.table.item(0, NAME).setText("   ")  # vacío: vale el nombre original
        self.assertEqual(view.selected()[0]["name"], "Clase de prueba 1")

    def test_queue_progress_is_shown_in_each_row(self):
        items = [class_item(n) for n in (1, 2, 3)]
        queue = self.queue()
        view = self.classes(items, queue)
        queue.add(items)
        self.assertEqual(self.cells(view.table, STATUS), ["En cola"] * 3)
        self.assertEqual(view.selected(), [])
        self.assertFalse(view.start_btn.isEnabled())
        queue._worker.finish(0)
        queue._worker.finish(1, "failed", "Zoom no respondió")
        queue._worker.item_started.emit(2)
        queue._worker.stage.emit(2)
        self.assertEqual(self.cells(view.table, STATUS)[:2], ["TXT listo", "Por resolver"])
        self.assertIn("2 clases por transcribir", view.status.text())
        self.assertNotEqual(view.table.item(2, STATUS).text(), "En cola")
        failed = self.row(view, items[1])
        view._show_detail(failed, NAME)
        self.assertIn("Zoom no respondió", view.detail.text())
        view.table.item(failed, CHECK).setCheckState(CHECKED)  # lo que falló se puede repetir
        self.assertEqual([item["job_key"] for item in view.selected()], [items[1]["job_key"]])
        self.assertEqual(view.start_btn.text(), "Agregar 1 clase a la cola")
        view.refresh()  # al volver a la página sale lo terminado y se conservan las marcas
        self.assertEqual(view.table.rowCount(), 2)
        self.assertEqual(view.start_btn.text(), "Agregar 1 clase a la cola")

    def test_weeks_and_course_filter_what_is_shown(self):
        monday = date(2026, 3, 30)
        self.s.term_start = monday.isoformat()
        first = {**class_item(1), "start_time": f"{monday} 17:00:00"}
        second = {**class_item(2), "start_time": f"{monday + timedelta(weeks=1)} 17:00:00"}
        other = {**class_item(3, "otro", "Otro curso"), "start_time": f"{monday} 19:00:00"}
        view = self.classes([first, second, other])
        view.week_buttons[0].click()
        self.assertEqual(set(self.cells(view.table, NAME)), {"Clase de prueba 1", "Clase de prueba 3"})
        view.course_combo.setCurrentIndex(view.course_combo.findData("otro"))
        self.assertEqual(self.cells(view.table, COURSE), ["Otro curso"])
        view.week_buttons[0].click()
        view.week_buttons[5].click()
        self.assertTrue(view.table.isHidden())
        self.assertIn("filtro", view.empty.title.text())
        view.clear_weeks_btn.click()
        self.assertEqual(view.table.rowCount(), 1)

    def test_another_account_starts_from_all_its_courses(self):
        view = self.classes([class_item(1), class_item(2, "otro", "Otro curso")])
        view.course_combo.setCurrentIndex(view.course_combo.findData("otro"))
        view.table.item(0, NAME).setText("Nombre de la otra cuenta")
        view._on_scanned(["Otro curso: no se pudo revisar."])
        self.s.zoom_user = "otra@example.com"
        save_inventory(self.s, [class_item(2, "otro", "Otro curso"), class_item(3)])
        view.settings_changed()
        self.assertEqual(view.course_combo.currentText(), "Todos los cursos")
        self.assertEqual(self.cells(view.table, NAME), ["Clase de prueba 2", "Clase de prueba 3"])
        self.assertTrue(view.banner.isHidden())

    def test_a_course_that_disappears_is_kept_with_its_warning(self):
        view = self.classes([class_item(1), class_item(2, "otro", "Otro curso")])
        view.course_combo.setCurrentIndex(view.course_combo.findData("otro"))
        view._set_courses([{"id": "curso-prueba", "name": "Curso de prueba"}])
        self.assertEqual(view.course_combo.currentText(), "Otro curso (no disponible)")
        self.assertEqual(view.course_combo.currentData(), "otro")

    def test_skipping_asks_and_can_be_undone_from_history(self):
        view = self.classes([class_item(1), class_item(2)])
        changed = observe(view.inventory_changed)
        buttons = QMessageBox.StandardButton
        for answer, left in ((buttons.No, 2), (buttons.Yes, 0)):
            with patch.object(QMessageBox, "question", return_value=answer):
                view.skip_btn.click()
            self.assertEqual(view.table.rowCount(), left)
        self.assertEqual(len(changed), 1)
        self.assertIn("al día", view.empty.title.text())

    def test_sorting_by_week_uses_the_date(self):
        items = [class_item(n) for n in (1, 2, 3)]
        view = self.classes(items)
        view._header_clicked(DATE)  # ya estaba por fecha: la invierte
        self.assertEqual(self.cells(view.table, NAME)[0], "Clase de prueba 3")
        view._header_clicked(NAME)
        self.assertEqual(self.cells(view.table, NAME)[0], "Clase de prueba 1")

    def scan(self, view, **options):
        with patch.object(classes_view, "credentials_status", return_value=[]):
            view.scan(**options)
        return self.scans[-1]

    def test_a_partial_search_shows_what_it_found_and_what_it_could_not_check(self):
        view = self.classes()
        busy = observe(view.busy_changed)
        scan = self.scan(view)
        self.assertEqual(view.scan_btn.text(), "Cancelar búsqueda")
        scan.courses_loaded.emit([{"id": "curso-prueba", "name": "Curso de prueba"}])
        save_inventory(self.s, [class_item()])
        scan.done.emit(["Otro curso: sin permiso"])
        scan.end()
        self.assertIn("Otro curso: sin permiso", view.banner.label.text())
        self.assertFalse(view.banner.isHidden())
        self.assertEqual(view.table.rowCount(), 1)
        self.assertEqual(view.scan_btn.text(), "Buscar clases nuevas")
        self.assertEqual(busy, [("Buscando clases…",), ("",)])

    def test_searching_only_the_chosen_course(self):
        view = self.classes([class_item(1), class_item(2, "otro", "Otro curso")])
        view.course_combo.setCurrentIndex(view.course_combo.findData("otro"))
        self.assertEqual(self.scan(view).course_id, "otro")

    def test_without_an_account_it_asks_for_it_instead_of_failing(self):
        view = self.classes()
        asked = observe(view.account_needed)
        view.scan_btn.click()
        self.assertEqual((len(asked), self.scans), (1, []))

    def test_an_expired_session_signs_in_and_repeats_the_search(self):
        view = self.classes()
        scan = self.scan(view)
        scan.needs_login.emit()
        with (
            patch.object(classes_view, "connect_blackboard", return_value=True),
            patch.object(classes_view, "credentials_status", return_value=[]),
        ):
            scan.end()
        self.assertEqual(len(self.scans), 2)

    def test_search_and_transcribe_starts_what_was_found(self):
        view = self.classes()
        started = observe(view.start_requested)
        scan = self.scan(view, transcribe=True)
        save_inventory(self.s, [class_item(1), class_item(2)])
        scan.done.emit([])
        scan.end()
        self.assertEqual([len(items) for (items,) in started], [2])

    def test_a_failed_search_keeps_the_classes_already_known(self):
        view = self.classes([class_item()])
        scan = self.scan(view)
        scan.failed.emit("sin conexión")
        scan.end()
        self.assertIn("sin conexión", view.banner.label.text())
        self.assertEqual(view.table.rowCount(), 1)

    def test_cancelling_a_search(self):
        view = self.classes()
        scan = self.scan(view)
        view.scan_btn.click()
        self.assertTrue(scan.cancel_event.is_set())
        self.assertFalse(view.scan_btn.isEnabled())
        scan.end()
        self.assertTrue(view.scan_btn.isEnabled())

    def test_a_cancelled_search_does_not_start_transcribing(self):
        view = self.classes([class_item()])
        started = observe(view.start_requested)
        scan = self.scan(view, transcribe=True)
        view.scan_btn.click()
        scan.end()
        self.assertEqual(started, [])


class ManualTests(ViewTestCase):
    def manual(self, accept=True):
        self.started = []

        def start(items):
            self.started.append(items)
            return accept

        return self.keep(ManualView(self.s, start))

    def audio(self, name="Clase del martes.mp3"):
        path = self.root / name
        path.write_bytes(b"audio de prueba: " + name.encode())
        return path

    def test_own_files_go_to_the_queue_with_their_course(self):
        save_inventory(self.s, [class_item()])
        view = self.manual()
        view.add_files([self.audio(), self.audio(), self.audio("otra.wav")])
        self.assertEqual(view.table.rowCount(), 2)  # el mismo archivo no se repite
        view.table.item(0, 0).setText("Repaso: final")
        view.course_combo.setCurrentIndex(1)
        view.files_btn.click()
        first, second = self.started[0]
        self.assertEqual((first["name"], second["name"]), ("Repaso_ final", "otra"))
        self.assertEqual(first["course_id"], "curso-prueba")
        self.assertEqual(first["source"], "local")
        self.assertNotEqual(first["job_key"], second["job_key"])
        self.assertEqual(view.table.rowCount(), 0)

    def test_files_stay_listed_if_the_queue_did_not_accept_them(self):
        view = self.manual(accept=False)
        gone = self.audio("borrado.mp3")
        view.add_files([self.audio(), gone])
        gone.unlink()  # dejó de existir antes de empezar
        view.files_btn.click()
        self.assertEqual([len(items) for items in self.started], [1])
        self.assertEqual(view.table.rowCount(), 1)

    def test_a_link_is_checked_before_asking_for_anything_else(self):
        view = self.manual()
        for url, name, message in (
            ("https://zoom.us.example.com/rec/share/x", "Clase", "enlace completo"),
            ("https://us02web.zoom.us/rec/share/abc", "  ", "nombre"),
        ):
            with self.subTest(message=message):
                view.url_edit.setText(url)
                view.name_edit.setText(name)
                view.link_btn.click()
                self.assertIn(message, view.link_error.label.text())
        self.assertEqual(self.started, [])
        view.name_edit.setText("Clase 1")
        view.password_edit.setText("clave")
        view.link_btn.click()
        ((item,),) = self.started
        self.assertEqual((item["play_url"], item["password"]),
                         ("https://us02web.zoom.us/rec/share/abc", "clave"))  # fmt: skip
        self.assertEqual(view.password_edit.text(), "")


class MaterialTests(ViewTestCase):
    def test_it_says_what_is_missing_and_what_could_not_be_checked(self):
        view = self.keep(MaterialView(self.s))
        rows = [
            {"course": "Uno", "total": 5, "missing": 1, "note": "", "error": False},
            {"course": "Dos", "total": 0, "missing": 0, "note": "sin permiso", "error": True},
        ]
        view._on_found(rows, [{"key": "a"}])
        self.assertEqual(self.cells(view.table, 2), ["4", "0"])
        self.assertEqual(self.cells(view.table, 4), ["Revisado", "Incompleta"])
        self.assertIn("Falta 1 archivo.", view.status.text())
        self.assertIn("1 curso", view.status.text())
        self.assertFalse(view.download_btn.isHidden())
        view._on_found(rows[:1], [])
        self.assertEqual(view.status.text(), "Tienes todo el material publicado.")
        self.assertTrue(view.download_btn.isHidden())

    def test_another_account_forgets_what_was_checked(self):
        view = self.keep(MaterialView(self.s))
        view._on_found([{"course": "Uno", "total": 5, "missing": 1, "note": "", "error": False}],
                       [{"key": "a"}])  # fmt: skip
        view.settings_changed()
        self.assertFalse(view.table.isHidden())
        self.s.zoom_user = "otra-persona"
        view.settings_changed()
        self.assertTrue(view.table.isHidden())
        self.assertEqual(view.status.text(), material_view.INTRO)

    def test_without_an_account_it_asks_for_it(self):
        view = self.keep(MaterialView(self.s))
        asked = observe(view.account_needed)
        view.scan_btn.click()
        self.assertEqual(len(asked), 1)
        self.assertFalse(view.busy())


def save_card(store, source, notices=()):
    placed = {"locator": "min 5", "quote": "Lo que se dijo.", "snippet": "Lo que se dijo."}
    topics = [{"title": "Tema", "idea": "Una idea.", **placed}]
    notices = [
        {"kind": kind, "text": text, "date": day, "whole_week": week, **placed}
        for kind, text, day, week in notices
    ]
    card = {"summary": "De qué trató la clase.", "topics": topics, "notices": notices}
    return class_cards.save(store, source, card, "gemini-3.5-flash-lite")


class LibraryTests(ViewTestCase):
    def library(self):
        view = self.keep(LibraryView(self.s))
        view.refresh()
        self.assertTrue(wait_until(lambda: not view.busy()))
        base.APP.processEvents()
        return view

    def visible(self, view):
        return [
            view.table.item(row, 0).text()
            for row in range(view.table.rowCount())
            if not view.table.isRowHidden(row)
        ]

    def test_it_lists_the_classes_with_readable_titles_and_totals(self):
        self.finished_class(1, "uno dos tres")
        self.finished_class(2, "[0:00] cuatro cinco")
        view = self.library()
        self.assertEqual(set(self.visible(view)), {"Semana 1 · 01/04/2026", "Semana 2 · 02/04/2026"})
        self.assertEqual(view.card_txt.value_label.text(), "2")
        self.assertEqual(view.card_words.value_label.text(), "5")  # las marcas no son palabras
        self.assertTrue(view.empty.isHidden())

    def test_an_empty_library_explains_itself(self):
        view = self.library()
        self.assertFalse(view.empty.isHidden())
        self.assertTrue(view.table.isHidden())

    def test_it_searches_by_name_and_by_what_was_said(self):
        _, txt = self.finished_class(1, "La fotosíntesis convierte la luz en energía química.")
        self.finished_class(2, "Hoy no se habla de plantas.")
        ingest_file(self.s, txt, course_id="curso-prueba", course_name="Curso de prueba")
        view = self.library()
        view.search.setText("semana 2")
        view._apply_filter()
        self.assertEqual(self.visible(view), ["Semana 2 · 02/04/2026"])
        view.search.setText("fotosintesis")  # sin tilde también se encuentra
        view._apply_filter()
        self.assertEqual(self.visible(view), [])
        read = observe(view.read_requested)
        view._open_hit(view.hits_list.item(0))
        path, options = read[0]
        self.assertEqual((Path(path), options["find"]), (txt, "fotosintesis"))
        self.assertIn("La fotosíntesis convierte", options["quote"])

    def test_the_chosen_class_can_be_read_asked_and_copied(self):
        _, txt = self.finished_class(1, "uno dos tres")
        view = self.library()
        read, asked = observe(view.read_requested), observe(view.ask_requested)
        self.assertTrue(all(button.isHidden() for button in view.action_buttons))
        view.table.selectRow(0)
        for button in view.action_buttons:
            button.click()
        self.assertEqual(read, [(str(txt), {"find": ""})])
        self.assertEqual(asked, [(str(txt),)])
        view._copy()
        self.assertEqual(base.APP.clipboard().text(), "uno dos tres")
        txt.unlink()
        view._copy()
        self.assertIn("No se pudo copiar", view.hint.text())

    def test_each_account_only_sees_its_own_classes(self):
        for account in ("ana@example.com", "luis@example.com"):
            self.s.zoom_user = account
            folder = StateStore(self.s).namespace
            for parent, name in (
                (self.s.transcripts_dir, f"{account[:3]}_Semana01_Para_NotebookLM.txt"),
                (self.s.videos_dir, "clase.mp4"),
            ):
                (parent / folder).mkdir(parents=True)
                (parent / folder / name).write_text("uno dos tres " * 100, encoding="utf-8")
        view = self.library()
        self.assertEqual(self.cells(view.table, 1), ["lui"])
        self.assertEqual(view.card_videos.value_label.text(), "1")
        view._show_without_card(class_cards.missing(StateStore(self.s)))
        self.assertFalse(view.cards_banner.isHidden())

        self.s.zoom_user = "ana@example.com"
        view.settings_changed()
        self.assertEqual(view.table.rowCount(), 0)  # desde ya, sin esperar a que se lea la carpeta
        self.assertTrue(view.cards_banner.isHidden())
        view.refresh()
        self.assertTrue(wait_until(lambda: view.table.rowCount()))
        self.assertEqual(self.cells(view.table, 1), ["ana"])

    def test_a_folder_that_cannot_be_opened_is_explained(self):
        with (
            patch.object(Path, "mkdir", side_effect=OSError("disco desconectado")),
            patch.object(files.QMessageBox, "warning") as warned,
            patch.object(files.QDesktopServices, "openUrl") as opened,
        ):
            files.open_folder(self.s.transcripts_dir)
        self.assertIn(str(self.s.transcripts_dir), warned.call_args.args[2])
        opened.assert_not_called()

    def test_it_prepares_the_cards_that_are_missing(self):
        for number in (1, 2):
            self.finished_class(number, f"clase {number} " + "palabra " * 200)
        go_on = threading.Event()

        def make_card(source, *, cancel):
            while not go_on.wait(0.01):
                if cancel.is_set():
                    raise InterruptedError
            return save_card(StateStore(self.s), source)

        view = self.keep(LibraryView(self.s, lambda *_: NS(make_card=make_card)))
        view.refresh()
        self.assertTrue(wait_until(lambda: not view.cards_banner.isHidden()))
        self.assertIn("2 clases todavía no tienen ficha", view.cards_banner.text())

        view.cards_banner.action.click()
        self.assertTrue(wait_until(lambda: "ficha 1 de 2: Clase" in view.cards_banner.text()))
        view.cards_banner.action.click()  # «Detener»
        self.assertTrue(wait_until(lambda: not view.busy()))
        base.APP.processEvents()
        self.assertIn("2 clases", view.cards_banner.text())

        go_on.set()
        view.cards_banner.action.click()
        self.assertTrue(wait_until(view.cards_banner.isHidden))
        self.assertFalse(view.busy())
        view.table.selectRow(0)
        self.assertEqual(view.hint.text(), "De qué trató la clase.")

    def test_it_does_not_offer_cards_if_you_turned_them_off(self):
        self.finished_class(1, "palabra " * 200)
        self.s.class_cards = False
        view = self.library()
        self.assertTrue(view.cards_banner.isHidden())

    def test_a_problem_with_the_cards_is_explained(self):
        self.finished_class(1, "palabra " * 200)

        def make_card(source, *, cancel):
            raise AIAuthError("Falta tu clave de Gemini.")

        view = self.keep(LibraryView(self.s, lambda *_: NS(make_card=make_card)))
        view.refresh()
        self.assertTrue(wait_until(lambda: not view.cards_banner.isHidden()))
        view.cards_banner.action.click()
        self.assertTrue(wait_until(lambda: view.cards_banner.tone() == "warning"))
        self.assertIn("0 fichas listas", view.cards_banner.text())
        self.assertIn("Falta tu clave", view.cards_banner.text())


class DockTests(ViewTestCase):
    def dock(self, queue):
        return self.keep(ActivityDock(queue))

    def test_it_tells_the_whole_story_of_a_batch(self):
        queue = self.queue()
        dock = self.dock(queue)
        self.assertEqual(dock.title.text(), "Sin clases en cola")
        queue.add([class_item(1), class_item(2)])
        worker = queue._worker
        worker.item_started.emit(0)
        worker.stage.emit(2)
        worker.progress.emit(2, 0.5, "Tramo 1 de 2")
        self.assertEqual(dock.title.text(), "Clase 1 de 2")
        self.assertIn("50 %", dock.text.fullText())
        self.assertFalse(dock.pause_btn.isHidden())
        self.assertGreater(dock.bar.value(), 0)
        worker.waiting.emit(95, "Google está ocupado")
        self.assertEqual(dock.title.text(), "Google está ocupado")
        self.assertIn("1:35", dock.text.fullText())
        dock.retry_btn.click()
        self.assertIn("retry_now", worker.calls)
        worker.waiting.emit(0, "")
        dock.pause_btn.click()
        self.assertEqual(dock.title.text(), "Pausando…")
        self.assertFalse(dock.pause_btn.isEnabled())
        worker.item_finished.emit(0, "paused", "")
        worker.all_done.emit(0, 0)
        self.assertEqual(dock.title.text(), "Cola en pausa")
        continued = observe(dock.continue_requested)
        self.assertEqual(dock.continue_btn.text(), "Continuar (2)")
        dock.continue_btn.click()
        self.assertEqual(len(continued[0][0]), 2)

    def test_waiting_for_the_quota_says_until_when_and_can_be_stopped(self):
        queue = self.queue()
        dock = self.dock(queue)
        queue.add([class_item()])
        queue._worker.quota_paused.emit([class_item()], local_now().timestamp() + 3600)
        queue._worker.all_done.emit(0, 0)
        self.assertEqual(dock.title.text(), "Esperando la cuota de Google")
        self.assertIn(queue.resume_time(), dock.text.fullText())
        dock.stay_btn.click()
        self.assertEqual(dock.title.text(), "Cola en pausa")

    def test_details_show_each_class_and_the_log_without_secrets(self):
        queue = self.queue()
        dock = self.dock(queue)
        dock.set_pinned(False)
        self.assertTrue(dock.isHidden())
        queue.add([class_item(1), class_item(2)])
        self.assertFalse(dock.isHidden())
        toggled = observe(dock.details_toggled)
        dock.toggle_btn.click()
        self.assertEqual(toggled, [(True,)])
        self.assertEqual(dock.list.count(), 2)
        with patch.object(activity_dock.logs, "write") as write:
            dock.log("[!] falló https://zoom.us/rec/play/SECRETO123?pwd=99887")
        self.assertNotIn("SECRETO123", dock.console.toPlainText() + write.call_args.args[0])
        queue._worker.finish(0, text="D:/TXT/clase.txt")
        read = observe(dock.read_requested)
        row = dock.list.itemWidget(dock.list.item(0))
        row.read.emit("D:/TXT/clase.txt")
        self.assertEqual(read, [("D:/TXT/clase.txt",)])


if __name__ == "__main__":
    unittest.main()
