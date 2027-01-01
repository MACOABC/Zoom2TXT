"""La ventana: navegación, qué revisa antes de empezar, avisos, copias pendientes y cierre."""

import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_hardening as base
from cache_fixtures import saved_class, without_network
from PySide6.QtCore import QEvent, QMimeData, QObject, QPointF, QRect, Qt, QUrl
from PySide6.QtGui import QCloseEvent, QDropEvent, QScreen, QStyleHints
from PySide6.QtWidgets import QDialog, QLabel, QMainWindow, QMenu, QMessageBox, QWidget
from test_blackboard_login import FakeBrowser
from test_study import cards, quiz
from ui_fixtures import class_item, observe, save_inventory, wait_until, window_for

from zoom2txt import config
from zoom2txt.blackboard.registry import Registry
from zoom2txt.core import pipeline
from zoom2txt.gui import main_window, style
from zoom2txt.gui.chat import SourcePeekDialog
from zoom2txt.gui.classes_view import COURSE, NAME
from zoom2txt.gui.gemini_key import KeyGuideDialog
from zoom2txt.gui.health_view import HealthWorker
from zoom2txt.gui.history_dialog import HistoryDialog
from zoom2txt.gui.library_view import LibraryLoader
from zoom2txt.gui.login_webview import BlackboardLoginDialog
from zoom2txt.gui.main_window import (
    COPY_RETRY_MINUTES,
    NAV_ORDER,
    PAGE_ASSISTANT,
    PAGE_CLASSES,
    PAGE_HEALTH,
    PAGE_LIBRARY,
    PAGE_MANUAL,
    PAGES,
)
from zoom2txt.gui.queue_worker import QueueWorker
from zoom2txt.gui.settings_dialog import SettingsDialog
from zoom2txt.gui.setup_wizard import SetupWizard
from zoom2txt.gui.study_dialogs import FlashcardsDialog, QuizDialog
from zoom2txt.gui.workers import AddFilesWorker, MaintenanceWorker, SyncWorker
from zoom2txt.health import HealthResult
from zoom2txt.local_media import media_item
from zoom2txt.storage import StateStore
from zoom2txt.transcription import quota
from zoom2txt.work_items import item_from_job, missing_setup


class LocalCompletionTests(unittest.TestCase):
    """Una clase con todos sus tramos en esta PC se termina sin red, sin clave y sin video."""

    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def assert_completed(self, item, folder):
        job = StateStore(self.s).get("job", item["job_key"])
        self.assertEqual(job["status"], "done", job.get("error"))
        text = Path(job["txt"]).read_text(encoding="utf-8")
        self.assertLess(text.index("Primera parte"), text.index("Segunda parte"))
        self.assertTrue(Registry(self.s).is_processed(item["course_id"], item["meeting_id"]))
        self.assertFalse(folder.exists())

    def test_from_the_list_and_from_history(self):
        for number, from_history in ((1, False), (2, True)):
            with self.subTest(from_history=from_history):
                item, folder = saved_class(self.s, class_item(number))
                if from_history:
                    entry = item_from_job(StateStore(self.s).get("job", item["job_key"]))
                else:
                    entry = item
                worker = QueueWorker([entry], self.s)
                done = observe(worker.all_done)
                with (
                    without_network(),
                    patch.object(pipeline, "load_gemini_api_key", return_value=""),
                    patch(
                        "zoom2txt.auth.credentials.get_zoom_password",
                        side_effect=AssertionError("No hace falta el llavero"),
                    ),
                ):
                    worker.run()
                self.assertEqual(done, [(1, 0)])
                self.assert_completed(item, folder)

    def test_in_a_batch_that_runs_out_of_quota(self):
        local, folder = saved_class(self.s, class_item(2))
        first, last = class_item(1), class_item(3)
        for model in quota.active_ladder():
            StateStore(self.s).put("gemini_quota", model, until=time.time() + 3600)
        worker = QueueWorker([first, local, last], self.s)
        paused, done = observe(worker.quota_paused), observe(worker.all_done)
        with (
            without_network(),
            patch.object(pipeline, "load_gemini_api_key", return_value="clave-ficticia-123"),
        ):
            worker.run()
        self.assertEqual(done, [(1, 0)])
        self.assertEqual([held for held, _ in paused], [[first, last]])
        self.assert_completed(local, folder)


class StrayWindows(QObject):
    """Anota cada pieza que se muestra como ventana sin ser la principal, un diálogo o un menú."""

    def __init__(self):
        super().__init__()
        self.seen = []

    def eventFilter(self, widget, event) -> bool:
        if event.type() == QEvent.Type.Show and isinstance(widget, QWidget) and widget.isWindow():
            if not isinstance(widget, (QMainWindow, QDialog, QMenu)):
                self.seen.append(widget.metaObject().className())
        return False


class NavigationTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_nothing_flashes_as_a_window_of_its_own(self):
        """Lo que se muestra antes de tener su lugar aparece un instante como una ventana suelta."""
        stray = StrayWindows()
        base.APP.installEventFilter(stray)
        self.addCleanup(base.APP.removeEventFilter, stray)
        citation = {
            "source_title": "Clase", "source_type": "transcript", "course_name": "Curso de prueba",
            "locator": "min 3", "snippet": "Una frase.", "quote": "Una frase.",
        }  # fmt: skip
        with window_for(self.s) as window:
            window.show()
            for page in NAV_ORDER:
                window.navigate(page)
            SourcePeekDialog([{"n": 1, **citation}, {"n": 2, **citation}], 1, window)
        self.assertEqual(stray.seen, [])

    def test_a_short_window_leaves_room_to_read(self):
        """Una laptop Full HD de 14 pulgadas, con el texto al 150 %, deja unos 640 de alto."""
        with window_for(self.s) as window:
            window.navigate(PAGE_ASSISTANT)
            window.resize(1240, 632)
            window.show()
            base.APP.processEvents()
            view = window.assistant
            self.assertGreaterEqual(view.chat_view.height(), 250)
            self.assertTrue(view.saved_btn.icon().isNull())  # así caben en una sola fila
            for lines in range(1, 7):
                view.composer.set_text("\n".join("línea" for _ in range(lines)))
                base.APP.processEvents()
                self.assertEqual(view.composer.input.verticalScrollBar().maximum(), 0, lines)
            window.resize(1800, 900)
            base.APP.processEvents()
            self.assertFalse(view.saved_btn.icon().isNull())

    def test_every_page_opens_with_its_title(self):
        with window_for(self.s) as window:
            self.assertEqual(len(NAV_ORDER), len(PAGES))
            for page in NAV_ORDER:
                with self.subTest(page=PAGES[page][1]):
                    window.nav[page].click()
                    self.assertEqual(window.stack.index(), page)
                    self.assertEqual(window.page_title.text(), PAGES[page][2])
                    self.assertTrue(window.nav[page].isChecked())

    def test_it_fits_a_small_laptop(self):
        with window_for(self.s) as window:
            window.resize(1000, 600)
            window.show()
            for page in NAV_ORDER:
                with self.subTest(page=PAGES[page][1]):
                    window.navigate(page)
                    base.APP.processEvents()
                    self.assertLessEqual(window.width(), 1000)
                    self.assertLessEqual(window.stack.page().minimumSizeHint().width(), 768)

    def test_every_window_leaves_its_buttons_on_the_screen(self):
        """Una laptop Full HD de 14 pulgadas, con el texto al 150 %, deja libres 1280 × 672."""
        free, title_bar = QRect(0, 0, 1280, 672), 31
        small = patch.object(QScreen, "availableGeometry", return_value=free)
        with window_for(self.s) as window, small:
            window.open_where_it_was()
            campus = BlackboardLoginDialog("https://campus.example.invalid", window, browser=FakeBrowser())
            for opened in (
                window, campus, SettingsDialog(self.s, window), HistoryDialog(self.s, window),
                SetupWizard(self.s, window), KeyGuideDialog(window), FlashcardsDialog(cards(), window),
                QuizDialog(quiz(), parent=window),
            ):  # fmt: skip
                with self.subTest(window=type(opened).__name__):
                    self.assertLessEqual(opened.height(), free.height() - title_bar)
                    self.assertLessEqual(opened.minimumHeight(), free.height() - title_bar)

    def test_a_narrow_window_keeps_the_course_readable(self):
        save_inventory(self.s, [class_item(1)])
        with window_for(self.s) as window:
            window.navigate(PAGE_CLASSES)
            window.show()
            table = window.classes.table
            for width, hidden in ((1300, False), (900, True), (1300, False)):
                with self.subTest(width=width):
                    window.resize(width, 700)
                    done = wait_until(lambda h=hidden: table.isColumnHidden(NAME) == h, 2)
                    self.assertTrue(done)
                    self.assertGreater(table.columnWidth(COURSE), 150)
            self.assertEqual(window.classes.selected()[0]["name"], "Clase de prueba 1")

    def test_no_text_is_cut(self):
        """Qt calcula mal el alto de un texto de varias líneas si su etiqueta está alineada o si
        algún contenedor no pregunta cuánto necesita con ese ancho."""

        def cut(label):
            need = label.heightForWidth(label.width()) if label.wordWrap() else 0
            return label.isVisible() and label.text() and label.height() < need

        with window_for(self.s) as window:
            window.show()
            for width, height in ((960, 640), (1240, 800)):
                window.resize(width, height)
                for page in NAV_ORDER:
                    window.navigate(page)
                    texts = window.findChildren(QLabel)
                    settled = wait_until(lambda texts=texts: not any(map(cut, texts)), 2)
                    with self.subTest(page=PAGES[page][1], width=width):
                        self.assertTrue(settled, [label.text() for label in texts if cut(label)])

    def test_the_sidebar_counts_pending_classes(self):
        save_inventory(self.s, [class_item(1), class_item(2)])
        with window_for(self.s) as window:
            window.refresh_inventory()
            self.assertIn("2", window.nav[PAGE_CLASSES]._badge[0])

    def test_dropped_recordings_wait_in_manual(self):
        audio, note = self.root / "clase.mp3", self.root / "nota.docx"
        audio.write_bytes(b"audio")
        note.write_bytes(b"nota")
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(path)) for path in (audio, note)])
        with window_for(self.s) as window:
            window.navigate(PAGE_MANUAL)
            window.dropEvent(
                QDropEvent(
                    QPointF(5, 5),
                    Qt.DropAction.CopyAction,
                    data,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            self.assertEqual([file.path for file in window.manual._files], [audio])

    def test_the_search_box_lists_only_what_can_be_done_now(self):
        with window_for(self.s) as window:
            titles = {action["title"] for action in window._palette_actions()}
            self.assertIn("Buscar clases nuevas", titles)
            self.assertNotIn("Pausar la cola", titles)
            window.nav[PAGE_LIBRARY].setEnabled(False)
            window.queue.add([class_item()])
            titles = {action["title"] for action in window._palette_actions()}
            self.assertIn("Pausar la cola", titles)
            self.assertNotIn("Ir a Biblioteca", titles)

    def test_changing_the_theme_is_remembered(self):
        title_bar = patch.object(QStyleHints, "setColorScheme")
        with window_for(self.s) as window, title_bar as follow:
            before = style.current_mode
            try:
                window.toggle_theme()
                self.assertNotEqual(style.current_mode, before)
                self.assertEqual(config.Settings.load().theme, style.current_mode)
                self.assertEqual(follow.call_args.args[0].name.lower(), style.current_mode)
            finally:
                style.apply_theme(base.APP, before)


class QueueStartTests(unittest.TestCase):
    """Lo que la ventana revisa antes de empezar."""

    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_a_class_ready_to_close_asks_for_nothing(self):
        item, _ = saved_class(self.s, class_item())
        with (
            window_for(self.s) as window,
            patch.object(main_window, "missing_setup", side_effect=AssertionError("Cuentas")),
            patch.object(main_window, "pipeline_blockers", side_effect=AssertionError("Estado")),
        ):
            self.assertTrue(window.start_items([item]))
            self.assertTrue(window.queue.running())

    def test_without_a_key_it_opens_settings_and_then_continues(self):
        for typed, started in ("", False), ("clave-ficticia-suficiente-1", True):
            with self.subTest(started=started), window_for(self.s) as window:

                def fill(typed=typed, **options):
                    self.assertIn("tu clave de Gemini", options["notice"])
                    config.save_gemini_api_key(typed)

                self.s.blackboard_url = "https://campus.example.invalid"
                with (
                    patch.object(window, "open_settings", side_effect=fill) as opened,
                    patch.object(main_window, "pipeline_blockers", return_value=[]),
                ):
                    self.assertEqual(window.start_items([class_item()]), started)
                opened.assert_called_once()
                self.assertEqual(window.queue.running(), started)

    def test_own_recordings_only_need_the_key(self):
        """Sin campus, la app pedía una cuenta de Blackboard para transcribir un audio propio."""
        audio = self.root / "Entrevista.m4a"
        audio.write_bytes(b"audio sintetico")
        config.save_gemini_api_key("clave-ficticia-suficiente-1")  # gitleaks:allow
        self.s.blackboard_url = ""
        with (
            window_for(self.s) as window,
            patch.object(window, "open_settings") as asked,
            patch.object(main_window, "pipeline_blockers", return_value=[]),
        ):
            self.assertTrue(window.start_items([media_item(audio)]))
            asked.assert_not_called()
            window.queue.entries[0].state = "done"
        self.assertEqual(missing_setup(self.s, [media_item(audio), class_item()]), ["blackboard"])

    def test_a_blocker_is_explained_and_nothing_starts(self):
        blocker = HealthResult("disk", "Espacio en disco", "error", "Solo quedan 0.5 GB libres", "")
        with (
            window_for(self.s) as window,
            patch.object(main_window, "missing_setup", return_value=[]),
            patch.object(main_window, "pipeline_blockers", return_value=[blocker]),
            patch.object(QMessageBox, "warning") as warning,
        ):
            self.assertFalse(window.start_items([class_item()]))
            self.assertIn("Solo quedan 0.5 GB libres", warning.call_args.args[2])
            self.assertEqual(window.stack.index(), PAGE_HEALTH)
            self.assertFalse(window.queue.running())

    def test_nothing_starts_once_the_app_is_closing(self):
        with (
            window_for(self.s) as window,
            patch.object(main_window, "missing_setup", return_value=[]),
            patch.object(main_window, "pipeline_blockers", return_value=[]),
        ):
            window._begin_closing()
            self.assertFalse(window.start_items([class_item()]))
            self.assertFalse(window.queue.running())

    def test_adding_to_a_running_queue_does_not_ask_again(self):
        with window_for(self.s) as window:
            window.queue.add([class_item(1)])
            with patch.object(main_window, "missing_setup", side_effect=AssertionError):
                self.assertTrue(window.start_items([class_item(2)]))
            self.assertEqual(len(window.queue.entries), 2)


class WorkingTests(unittest.TestCase):
    """Avisos, reconexión y copias mientras la cola avanza."""

    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_an_expired_session_reconnects_once_and_continues(self):
        items = [class_item()]
        with window_for(self.s) as window:
            with (
                patch.object(main_window, "connect_blackboard", return_value=True) as connect,
                patch.object(main_window.time, "monotonic", return_value=5.0),  # recién encendido
            ):
                window._reconnect(items)
                self.assertTrue(window.queue.running())
                window._reconnect(items)  # sigue sin servir: no insiste
            connect.assert_called_once()

    def test_declining_to_sign_in_leaves_the_queue_paused(self):
        with window_for(self.s) as window:
            with patch.object(main_window, "connect_blackboard", return_value=False):
                window._reconnect([class_item()])
            self.assertFalse(window.queue.running())

    def test_pending_copies_are_retried_less_and_less_often(self):
        with window_for(self.s) as window, patch.object(window._copy_timer, "start") as start:
            for minutes in (*COPY_RETRY_MINUTES, COPY_RETRY_MINUTES[-1]):
                window._on_copies_checked()
                self.assertEqual(start.call_args.args[0], minutes * 60_000)

    def test_copies_wait_for_the_queue_and_only_run_if_needed(self):
        with (
            window_for(self.s) as window,
            patch.object(main_window, "MaintenanceWorker") as maintenance,
        ):
            for pending, queue_running, started in (
                (False, False, 0), (True, True, 0), (True, False, 1),
            ):  # fmt: skip
                with (
                    self.subTest(pending=pending, queue_running=queue_running),
                    patch.object(main_window, "copies_pending", return_value=pending),
                    patch.object(window.queue, "running", return_value=queue_running),
                ):
                    window.retry_copies()
                    self.assertEqual(maintenance.call_count, started)
            window._maintenance = None

    def test_a_finished_class_is_announced_even_with_the_window_hidden(self):
        with window_for(self.s) as window:
            window.queue.class_ready.emit("Curso_Semana01_2026-04-01", "D:/TXT/clase.txt")
            window.tray.showMessage.assert_called_once()
            self.assertEqual(window.tray.showMessage.call_args.args[0], "Transcripción lista")

    def test_settings_take_effect_even_if_the_dialog_is_cancelled(self):
        # Restaurar un respaldo cambia el historial sin pulsar «Guardar cambios».
        with (
            window_for(self.s) as window,
            patch.object(main_window, "SettingsDialog") as dialog,
            patch.object(window.library, "settings_changed") as library,
            patch.object(window.queue, "settings_changed") as queue,
        ):
            dialog.return_value.exec.return_value = 0
            window.open_settings("folders")
            self.assertEqual(dialog.call_args.kwargs["section"], "folders")
            self.assertFalse(dialog.call_args.kwargs["account_locked"])
            library.assert_called_once_with()
            queue.assert_called_once_with()

    def test_nothing_starts_by_itself_while_settings_are_open(self):
        """La cola trabajaría para una cuenta que se está cambiando."""
        with (
            window_for(self.s) as window,
            patch.object(main_window, "SettingsDialog") as dialog,
            patch.object(main_window, "MaintenanceWorker") as maintenance,
            patch.object(main_window, "copies_pending", return_value=True),
            patch("zoom2txt.health.pipeline_blockers", return_value=[]),
            patch("zoom2txt.gui.queue_controller.missing_setup", return_value=[]),
        ):
            window.queue.add([class_item()])
            window.queue._worker.finish(0, "pending", "Cuota")
            window.queue._worker.all_done.emit(0, 0)
            window.queue.schedule_resume(1.0)

            def while_open():
                self.assertFalse(window.queue.check_resume(now=2.0))
                window.retry_copies()
                maintenance.assert_not_called()

            dialog.return_value.exec.side_effect = while_open
            window.open_settings()
            dialog.return_value.exec.assert_called_once()
            window.retry_copies()
            maintenance.assert_called_once()
            window._maintenance = None
            self.assertTrue(window.queue.check_resume(now=2.0))

    def test_every_thread_keeps_its_own_settings(self):
        for worker in (
            MaintenanceWorker(self.s),
            SyncWorker(self.s),
            AddFilesWorker(self.s, [], ("", "")),
            LibraryLoader(self.s),
            HealthWorker(self.s),
        ):
            with self.subTest(worker=type(worker).__name__):
                self.assertIsNot(worker._settings, self.s)
                self.assertEqual(worker._settings, self.s)

    def test_a_real_queue_can_be_paused_from_the_window(self):
        with window_for(self.s) as window:
            window.queue._make_worker = QueueWorker

            def wait_for_pause(*args, **kwargs):
                cancel = args[6]
                self.assertTrue(cancel.wait(10))

            with patch("zoom2txt.gui.queue_worker.run_pipeline", side_effect=wait_for_pause):
                window.queue.add([class_item()])
                self.assertTrue(wait_until(lambda: window.queue.current is not None))
                window.queue.pause()
                self.assertTrue(wait_until(lambda: not window.queue.running()))
            self.assertEqual([entry.state for entry in window.queue.entries], ["paused"])


class ClosingTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def close(self, window):
        event = QCloseEvent()
        window.closeEvent(event)
        return event.isAccepted()

    def test_closing_with_nothing_running_saves_the_window_place(self):
        with window_for(self.s) as window:
            closed = observe(window.closed)
            window.resize(880, 666)
            self.assertTrue(self.close(window))
            self.assertEqual(closed, [()])
        self.s = config.Settings.load()
        with window_for(self.s) as window:
            window.open_where_it_was()
            self.assertEqual((window.width(), window.height()), (880, 666))

    def test_a_damaged_geometry_opens_at_a_reasonable_size(self):
        self.s.window_geometry = "no es una geometría"
        with window_for(self.s) as window:
            window.open_where_it_was()
            screen = window.screen().availableGeometry()
            self.assertLessEqual(window.width(), max(window.minimumWidth(), screen.width()))

    def test_closing_while_working_asks_what_to_do(self):
        for choice, accepted, cancelled in (
            ("cancel", False, False),
            ("background", False, False),
            ("close", False, True),
        ):
            with self.subTest(choice=choice), window_for(self.s) as window:
                window.show()
                window.queue.add([class_item()])
                worker = window.queue._worker
                with patch.object(window, "_ask_close", return_value=choice):
                    self.assertEqual(self.close(window), accepted)
                self.assertEqual("cancel" in worker.calls, cancelled)
                self.assertEqual(window.isVisible(), choice == "cancel")
                worker.all_done.emit(0, 0)
                if choice == "close":
                    self.assertTrue(self.close(window))

    def test_waiting_for_the_quota_also_counts_as_work(self):
        with window_for(self.s) as window:
            window.queue.schedule_resume(time.time() + 3600)
            with patch.object(window, "_ask_close", return_value="close") as ask:
                self.assertTrue(self.close(window))
            ask.assert_called_once()
            self.assertEqual(window.queue.resume_at, 0)

    def test_windows_shutting_down_is_not_held_by_a_question(self):
        with window_for(self.s) as window:
            window.queue.add([class_item()])
            with (
                patch.object(base.APP, "isSavingSession", return_value=True, create=True),
                patch.object(
                    main_window.QApplication,
                    "instance",
                    return_value=Mock(isSavingSession=lambda: True),
                ),
                patch.object(window, "_ask_close", side_effect=AssertionError("Pregunta")),
            ):
                self.close(window)
            self.assertIn("cancel", window.queue._worker.calls)

    def test_it_waits_for_threads_but_not_forever(self):
        with window_for(self.s) as window:
            loader = Mock(isRunning=Mock(return_value=True))
            window.library._loader = loader
            self.assertFalse(self.close(window))
            loader.requestInterruption.assert_called()
            window._close_deadline = time.monotonic() - 1
            self.assertTrue(self.close(window))

    def test_quitting_from_the_tray_does_not_ask(self):
        with window_for(self.s) as window:
            window.queue.add([class_item()])
            worker = window.queue._worker
            with patch.object(window, "_ask_close", side_effect=AssertionError("Pregunta")):
                window._quit()
                self.assertIn("cancel", worker.calls)
                worker.all_done.emit(0, 0)
                self.assertTrue(self.close(window))


class ReadingTests(unittest.TestCase):
    """De una clase o una búsqueda al lector y al asistente."""

    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_asking_about_a_class_opens_the_assistant_on_it(self):
        with window_for(self.s) as window, patch.object(window.assistant, "focus_on_path") as focus:
            window.library.ask_requested.emit("D:/TXT/clase.txt")
            focus.assert_called_once_with("D:/TXT/clase.txt")
            self.assertEqual(window.stack.index(), PAGE_ASSISTANT)

    def test_the_reader_opens_where_the_search_found_the_words(self):
        with window_for(self.s) as window, patch.object(main_window, "ReaderDialog") as reader:
            options = {"find": "fotosíntesis", "quote": "La fotosíntesis convierte luz"}
            window.library.read_requested.emit("D:/TXT/clase.txt", options)
            self.assertEqual(reader.call_args.args, (Path("D:/TXT/clase.txt"),))
            self.assertLessEqual(options.items(), reader.call_args.kwargs.items())
            reader.return_value.exec.assert_called_once()

    def test_searching_text_in_the_palette_leads_to_the_reader(self):
        from zoom2txt.knowledge import ingest_file

        txt = self.s.transcripts_dir / "Biología_Para_NotebookLM.txt"
        txt.write_text("La fotosíntesis convierte luz en energía química.", encoding="utf-8")
        ingest_file(self.s, txt, course_id="c", course_name="Biología")
        with window_for(self.s) as window, patch.object(window, "open_reader") as reader:
            (hit, *_) = window._palette_search("fotosintesis")
            hit["run"]()
            self.assertEqual(Path(reader.call_args.args[0]), txt)
            options = reader.call_args.args[1]
            self.assertEqual(options["find"], "fotosintesis")
            self.assertIn("La fotosíntesis convierte luz", options["quote"])


if __name__ == "__main__":
    unittest.main()
