"""Abrir la app: con todo configurado, por primera vez, con un archivo o si ya estaba abierta."""

import json
import os
import sys
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, patch

import test_hardening as base
from cache_fixtures import saved_class, without_network
from PySide6.QtCore import QEvent, QTimer
from PySide6.QtWidgets import QMessageBox
from ui_fixtures import class_item, observe, save_inventory, wait_until, without_tray

import main as entrypoint
from zoom2txt import config, logs
from zoom2txt.blackboard.registry import Registry
from zoom2txt.gui import setup_wizard, single_instance
from zoom2txt.gui.health_view import HealthView
from zoom2txt.gui.main_window import PAGE_CLASSES, MainWindow
from zoom2txt.gui.single_instance import SingleInstance
from zoom2txt.storage import StateStore, digest


class StartupTests(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.s.blackboard_url = "https://campus.example.invalid"
        self.s.wizard_done = True

    tearDown = base.HardeningTests.tearDown

    @contextmanager
    def opened(self, *files, imported=None, wizard=None):
        """Abre la app como lo hace el ejecutable, hasta que la ventana queda lista."""
        windows = []

        class Window(MainWindow):
            def __init__(self, settings):
                super().__init__(settings)
                windows.append(self)

        def use(action):
            def ready():
                window = windows[0]
                self.assertTrue(window.isVisible())
                window._on_open()
                action(window)
                return 0

            with patch.object(base.APP, "exec", side_effect=ready):
                return entrypoint.run(base.APP)

        with (
            patch.object(sys, "argv", ["main.py", *map(str, files)]),
            patch("zoom2txt.edition_import.import_classic_data", return_value=imported),
            patch("zoom2txt.gui.main_window.MainWindow", Window),
            patch.object(setup_wizard, "SetupWizard", wizard or Mock(side_effect=AssertionError)),
            patch.object(MainWindow, "_setup_tray", without_tray),
            patch.object(HealthView, "refresh"),
            patch.object(QTimer, "singleShot"),
            patch.multiple(
                QMessageBox,
                critical=DEFAULT,
                information=DEFAULT,
                question=DEFAULT,
                warning=DEFAULT,
            ) as self.dialogs,
        ):
            try:
                yield use
            finally:
                for window in windows:
                    window.queue._timer.stop()
                    window._copy_timer.stop()
                    window.close()
                    window.deleteLater()
                base.APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_a_class_already_transcribed_ends_without_key_nor_questions(self):
        self.s.save()
        item, folder = saved_class(self.s, class_item())
        save_inventory(self.s, [item])
        private = self.root / "jobs" / StateStore(self.s).namespace / f"{item['job_key']}.json"
        private.parent.mkdir(parents=True, exist_ok=True)
        private.write_text(
            json.dumps({"zoom2txt_encrypted": 1, "payload": "AAAA"}), encoding="utf-8"
        )
        self.assertEqual(config.credentials_status(config.Settings.load()), ["gemini"])

        def use(window):
            window.navigate(PAGE_CLASSES)
            self.assertEqual([i["job_key"] for i in window.classes.selected()], [item["job_key"]])
            window.classes.start_btn.click()
            self.assertTrue(wait_until(lambda: not window.queue.running()))
            self.assertEqual([entry.state for entry in window.queue.entries], ["done"])

        with self.opened() as open_app, without_network():
            self.assertEqual(open_app(use), 0)
        for dialog in self.dialogs.values():
            dialog.assert_not_called()
        job = StateStore(self.s).get("job", item["job_key"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertTrue(Registry(self.s).is_processed(item["course_id"], item["meeting_id"]))
        self.assertFalse(folder.exists())

    def test_the_setup_appears_once_even_if_it_is_closed_halfway(self):
        self.s.wizard_done = False
        self.s.save()
        wizard = Mock()
        for appears in (True, False):
            with self.subTest(appears=appears), self.opened(wizard=wizard) as open_app:
                self.assertEqual(open_app(lambda window: None), 0)
                self.assertEqual(wizard.called, appears)
                wizard.reset_mock()

    def test_a_file_opened_with_the_app_waits_in_manual(self):
        self.s.save()
        audio, note = self.root / "Mi clase.mp3", self.root / "notas.txt"
        audio.write_bytes(b"audio sintetico")
        note.write_text("nota", encoding="utf-8")

        def use(window):
            self.assertIs(window.stack.page(), window.manual)
            self.assertEqual([file.path for file in window.manual._files], [audio])

        with self.opened(audio, note) as open_app:
            self.assertEqual(open_app(use), 0)

    def test_a_file_opened_during_the_setup_is_not_lost(self):
        self.s.wizard_done = False
        self.s.save()
        audio = self.root / "Mi clase.mp3"
        audio.write_bytes(b"audio sintetico")

        def open_another_copy():
            base.APP.findChildren(SingleInstance)[-1].activated.emit([audio])

        wizard = Mock()
        wizard.return_value.exec.side_effect = open_another_copy

        def use(window):
            self.assertEqual([file.path for file in window.manual._files], [audio])

        with self.opened(wizard=wizard) as open_app:
            self.assertEqual(open_app(use), 0)

    def test_only_a_key_that_was_imported_is_announced(self):
        self.s.save()
        for status, mentioned in (("importada", True), ("conservada", False), (None, False)):
            with self.subTest(status=status):
                shown = []

                def use(window, shown=shown):
                    shown.extend(
                        call.args for call in window.toasts.notify.call_args_list
                    )

                with (
                    patch("zoom2txt.gui.widgets.ToastHost", return_value=Mock()),
                    self.opened(imported={"jobs": 4, "gemini_key": status}) as open_app,
                ):
                    self.assertEqual(open_app(use), 0)
                ((_, message, *_),) = shown
                self.assertIn("4 clases en el historial", message)
                self.assertEqual("clave de Gemini" in message, mentioned)

    def test_transcripts_moved_by_the_student_are_found_again(self):
        old = self.s.transcripts_dir / "Clase 1_Para_NotebookLM.txt"
        old.write_text("Texto sintético.", encoding="utf-8")
        StateStore(self.s).put("job", "a" * 24, status="done", txt=str(old), txt_hash=digest(old))
        new = self.s.transcripts_dir / "Semana 1" / old.name
        new.parent.mkdir()
        old.rename(new)
        foreign = self.s.transcripts_dir / ("0" * 20) / old.name  # la carpeta de otra cuenta
        foreign.parent.mkdir()
        foreign.write_bytes(new.read_bytes())
        entrypoint.prepare_data(self.s, None)
        self.assertEqual(StateStore(self.s).get("job", "a" * 24)["txt"], str(new))

    def test_old_youtube_failures_do_not_mark_classes_as_failed(self):
        store = StateStore(self.s)
        store.put("job", "a" * 24, status="downloaded", error="YouTube no permite consultar el video.")
        store.put("job", "b" * 24, status="downloaded", error="No hay espacio en el disco.")
        entrypoint.prepare_data(self.s, None)
        errors = [store.get("job", key * 24)["error"] for key in "ab"]
        self.assertEqual(errors, ["", "No hay espacio en el disco."])

    def test_a_failure_while_opening_is_explained_without_secrets(self):
        with (
            patch.object(config, "DEBUG_DIR", self.root),
            patch.object(QMessageBox, "critical") as critical,
        ):
            try:
                raise RuntimeError("Authorization: Bearer secreto-sintetico-123456")
            except RuntimeError:
                entrypoint.report_startup_error()
        saved = (self.root / "startup-error.txt").read_text(encoding="utf-8")
        for text in (critical.call_args.args[2], saved):
            self.assertNotIn("secreto-sintetico-123456", text)
        self.assertIn("No se borraron tus clases", critical.call_args.args[2])

    def test_an_error_inside_a_button_does_not_close_the_app(self):
        app = SimpleNamespace(activeWindow=lambda: None)
        previous = sys.excepthook
        try:
            with patch.object(config, "DEBUG_DIR", self.root):
                report = entrypoint.install_exception_handler(app)
        finally:
            sys.excepthook = previous
        with (
            patch.object(QMessageBox, "critical") as critical,
            patch.object(config, "DEBUG_DIR", self.root),
        ):
            try:
                raise ValueError("fallo sintético")
            except ValueError as exc:
                report(ValueError, exc, exc.__traceback__)
            self.assertIn("ValueError: fallo sintético", logs.tail(1))
        self.assertIn("fallo sintético", critical.call_args.args[2])
        self.assertTrue((self.root / "interface-error.txt").is_file())

    def test_the_self_test_finds_every_piece(self):
        """Lo mismo que se le pide al ejecutable recién compilado."""
        target = self.root / "resultado.json"
        with (
            patch.object(MainWindow, "_setup_tray", without_tray),
            patch.object(entrypoint, "_login_browser_ready", return_value=True),
        ):
            entrypoint.self_test(target)
        checks = json.loads(target.read_text(encoding="utf-8"))
        depends_on_the_pc = {"passed", "ffmpeg", "encrypted_storage"}
        missing = [name for name, ok in checks.items() if not ok and name not in depends_on_the_pc]
        self.assertEqual(missing, [])
        self.assertGreater(len(checks), 12)

    def test_the_self_test_refuses_to_touch_real_data(self):
        with (
            patch.object(entrypoint.sys, "argv", ["main.py", "--self-test", "salida.json"]),
            patch.dict(os.environ),
            patch("PySide6.QtWidgets.QApplication", return_value=base.APP),
            patch.object(entrypoint, "self_test") as self_test,
        ):
            os.environ.pop("ZOOM2TXT_DATA_DIR", None)
            self.assertEqual(entrypoint.main(), 2)
        self_test.assert_not_called()


class SingleInstanceTests(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.instances = []

    def tearDown(self):
        for instance in self.instances:
            instance.release()
            instance.deleteLater()
        base.HardeningTests.tearDown(self)

    def instance(self):
        self.instances.append(SingleInstance(self.root))
        return self.instances[-1]

    def test_the_second_copy_hands_its_files_to_the_first(self):
        first, second = self.instance(), self.instance()
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        audio, text = self.root / "clase.m4a", self.root / "clase.txt"
        audio.write_bytes(b"audio")
        text.write_text("texto", encoding="utf-8")
        opened = observe(first.activated)

        class Attended(single_instance.QLocalSocket):
            """La primera copia responde desde su propio proceso; aquí comparten uno."""

            def waitForReadyRead(self, _):
                return wait_until(lambda: self.bytesAvailable() > 0)

        with patch.object(single_instance, "QLocalSocket", Attended):
            self.assertTrue(second.call_first([audio, text]))
        self.assertEqual(opened, [([audio],)])

    def test_after_closing_the_first_another_can_open(self):
        first, second = self.instance(), self.instance()
        self.assertTrue(first.acquire())
        first.release()
        self.assertTrue(second.acquire())

    def test_an_unanswered_call_is_reported(self):
        with patch.object(single_instance, "WAIT_MS", 50):
            self.assertFalse(self.instance().call_first([]))


if __name__ == "__main__":
    unittest.main()
