"""T17 · Textos de Gemini y ciclo de vida de las tareas de la ventana."""

import unittest
from unittest.mock import Mock, patch

import test_hardening as base
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QDialog
from v33_ui_fixtures import class_item, window_for

from zoom2txt.gui import main_window
from zoom2txt.storage import StateStore
from zoom2txt.workflow import DAILY_LIMIT


class MainWindowTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_batch_cap_and_completion_log_match_the_gemini_workflow(self):
        with window_for(self.s) as window:
            self.assertFalse(hasattr(window, "_cleanup_timer"))
            with patch.object(window, "_log") as log:
                window._on_scan_capped(6, 10)
                text = "\n".join(args[0] for args, _ in log.call_args_list)
                self.assertIn(f"{DAILY_LIMIT} clases", text)
                self.assertNotIn("6 clases nuevas", text)
                log.reset_mock()
                txt = self.s.transcripts_dir / "clase.txt"
                txt.write_text("Transcripción sintética.", encoding="utf-8")
                window._on_done(str(txt), "")
                text = "\n".join(args[0] for args, _ in log.call_args_list)
                self.assertIn(txt.name, text)
                self.assertIn("NotebookLM", text)
                self.assertNotIn("eliminación remota", text)

    def test_paused_job_is_shown_as_resumable(self):
        item = class_item()
        StateStore(self.s).put("job", item["job_key"], status="transcribing", paused=True)
        with window_for(self.s) as window:
            window._on_scan_found([item])
            window._queue_items = [item]
            window._on_queue_item_finished(0, "")
            cell = window.table.item(0, 5)
            self.assertEqual(cell.text(), "En pausa")
            self.assertIn("Continuar pendientes", cell.toolTip())

    def test_accepting_settings_rebuilds_once_after_the_library_thread_finishes(self):
        # LibraryLoader ofrece requestInterruption() y carece de cancel().
        loader = Mock(spec=["isRunning", "requestInterruption"])
        loader.isRunning.return_value = True
        with window_for(self.s) as window:
            window.library._loader = loader
            with (
                patch.object(
                    main_window.SettingsDialog, "exec", return_value=QDialog.DialogCode.Accepted
                ),
                patch.object(window, "_build_ui") as build,
            ):
                window._open_settings()
                build.assert_not_called()
                loader.requestInterruption.assert_called()
                loader.isRunning.return_value = False
                window._rebuild_after_settings()
                build.assert_called_once_with()

    def test_close_is_deferred_for_a_library_thread_even_when_other_work_is_idle(self):
        loader = Mock(spec=["isRunning", "requestInterruption"])
        loader.isRunning.return_value = True
        with window_for(self.s) as window, patch.object(window, "_busy", return_value=False):
            window.library._loader = loader
            event = QCloseEvent()
            window.closeEvent(event)
            self.assertFalse(event.isAccepted())
            loader.requestInterruption.assert_called()
            loader.isRunning.return_value = False
            event = QCloseEvent()
            window.closeEvent(event)
            self.assertTrue(event.isAccepted())

    def test_finishing_a_material_download_rescans_only_while_active(self):
        with window_for(self.s) as window:
            for cancel, closing in ((False, False), (True, False), (False, True)):
                with (
                    self.subTest(cancel=cancel, closing=closing),
                    patch.object(main_window.MaterialDownloadWorker, "start"),
                    patch.object(window, "_scan_material") as scan,
                ):
                    window._closing = False
                    window._material_missing = [object()]
                    window._download_material()
                    worker = window.mat_dl_worker
                    if cancel:
                        worker.cancel()
                    window._closing = closing
                    worker.finished.emit()
                    self.assertEqual(scan.call_count, int(not (closing or cancel)))
