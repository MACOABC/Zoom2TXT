"""T16 · Espera por cuota, reanudación única y ampliación de una tanda."""

import time
import unittest
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import Mock, patch

import test_hardening as base
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QDialog, QMessageBox
from v33_ui_fixtures import class_item, window_for

from zoom2txt import health
from zoom2txt.gui import main_window
from zoom2txt.storage import StateStore, digest
from zoom2txt.transcription import gemini_engine as ge
from zoom2txt.workflow import LOCAL_ZONE


class AutoResumeTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    @contextmanager
    def ready_window(self):
        with (
            window_for(self.s) as window,
            patch.object(window, "_launch_queue") as launch,
            patch.object(main_window, "credentials_status", return_value=[]) as credentials,
            patch.object(health, "pipeline_blockers", return_value=[]) as blockers,
            patch.object(main_window, "get_zoom_password", return_value=""),
        ):
            yield window, launch, credentials, blockers

    def assert_wait_cleared(self, window):
        self.assertIsNone(window._quota_wait)
        self.assertFalse(window._quota_timer.isActive())
        self.assertTrue(window.cancel_wait_btn.isHidden())

    def test_timer_button_and_single_launch_after_renewal(self):
        items = [class_item(1), class_item(2)]
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused(items, 1000.0)
            self.assertFalse(window.cancel_wait_btn.isHidden())
            self.assertTrue(window._quota_timer.isActive())
            self.assertEqual(window._quota_timer.interval(), 30_000)
            self.assertEqual(window._quota_wait["items"], items)
            self.assertEqual(window._quota_wait["resume_at"], 1000.0)
            self.assertFalse(window._check_quota_resume(now=999))
            launch.assert_not_called()
            self.assertTrue(window._check_quota_resume(now=2000))
            self.assertFalse(window._check_quota_resume(now=2000))
            launch.assert_called_once_with(items, "")
            self.assert_wait_cleared(window)

    def test_worker_signals_leave_the_renewal_visible_after_all_done(self):
        items = [class_item()]
        until = 1_800_123_456.0
        with window_for(self.s) as window, patch.object(main_window.QueueWorker, "start"):
            window._on_scan_found(items)
            window._launch_queue(items, "")
            window.queue_worker.quota_paused.emit(items, until)
            window.queue_worker.all_done.emit(0, 0)
            self.assertTrue(window._quota_timer.isActive())
            message = window.dock_badge.text() + " " + window.dock_text.fullText()
            self.assertIn("pausa", message.lower())
            self.assertIn(datetime.fromtimestamp(until, LOCAL_ZONE).strftime("%H:%M"), message)
            self.assertIn("Lima", message)

    def test_disabled_preference_never_schedules(self):
        self.s.auto_resume_quota = False
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused([class_item()], 1000.0)
            self.assert_wait_cleared(window)
            self.assertFalse(window._check_quota_resume(now=2000))
            launch.assert_not_called()

    def test_still_exhausted_reprograms_for_recorded_renewal(self):
        with self.ready_window() as (window, launch, _, _):
            now = time.time()
            until = now + 3600
            store = StateStore(self.s)
            for model in ge.active_ladder():
                store.put("gemini_quota", model, until=until)
            window._on_quota_paused([class_item()], now - 1)
            self.assertFalse(window._check_quota_resume(now=now))
            launch.assert_not_called()
            self.assertAlmostEqual(window._quota_wait["resume_at"], until, delta=1)
            self.assertTrue(window._quota_timer.isActive())

    def test_busy_window_preserves_the_wait_until_idle(self):
        with self.ready_window() as (window, launch, _, _):
            items = [class_item()]
            window._on_quota_paused(items, 1000.0)
            with patch.object(window, "_busy", return_value=True):
                self.assertFalse(window._check_quota_resume(now=2000))
            launch.assert_not_called()
            self.assertTrue(window._check_quota_resume(now=2000))
            launch.assert_called_once_with(items, "")

    def test_credential_and_pipeline_blockers_clear_the_wait(self):
        with self.ready_window() as (window, launch, credentials, blockers):
            for name, mock in (("credencial", credentials), ("estado", blockers)):
                with self.subTest(cause=name):
                    window._on_quota_paused([class_item()], 1000.0)
                    mock.return_value = ["Bloqueo de prueba"]
                    self.assertFalse(window._check_quota_resume(now=2000))
                    launch.assert_not_called()
                    self.assert_wait_cleared(window)
                    mock.return_value = []

    def test_clicking_cancel_and_switching_profiles_each_prevent_launch(self):
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused([class_item()], 1000.0)
            window.cancel_wait_btn.click()
            self.assert_wait_cleared(window)
            self.assertFalse(window._check_quota_resume(now=2000))
            window._on_quota_paused([class_item()], 1000.0)
            self.s.zoom_user = "otro-perfil"
            self.assertFalse(window._check_quota_resume(now=2000))
            self.assert_wait_cleared(window)
            launch.assert_not_called()

    def test_changing_course_and_declining_close_preserve_the_wait(self):
        items = [class_item()]
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused(items, 1000.0)
            window._on_course_changed()
            event = QCloseEvent()
            with (
                patch.object(window, "_busy", return_value=True),
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No),
            ):
                window.closeEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertTrue(window._quota_timer.isActive())
            self.assertTrue(window._check_quota_resume(now=2000))
            launch.assert_called_once_with(items, "")

    def test_accepting_close_cancels_scheduled_resume(self):
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused([class_item()], 1000.0)
            event = QCloseEvent()
            window.closeEvent(event)
            self.assertTrue(event.isAccepted())
            self.assert_wait_cleared(window)
            self.assertFalse(window._check_quota_resume(now=2000))
            launch.assert_not_called()

    def test_processing_a_local_selection_manually_cancels_the_wait(self):
        local = class_item(2)
        txt = self.s.transcripts_dir / "lista.txt"
        txt.write_text("Clase guardada para su cierre.", encoding="utf-8")
        StateStore(self.s).put("job", local["job_key"], txt=str(txt), txt_hash=digest(txt))
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused([class_item(1)], 1000.0)
            with patch.object(window, "_selected_for_queue", return_value=[(0, local)]):
                window._process_queue()
            launch.assert_called_once_with([local], "")
            self.assert_wait_cleared(window)

    def test_accepting_settings_cancels_the_wait(self):
        with self.ready_window() as (window, launch, _, _):
            window._on_quota_paused([class_item()], 1000.0)
            with (
                patch.object(
                    main_window.SettingsDialog, "exec", return_value=QDialog.DialogCode.Accepted
                ),
                patch.object(window, "_build_ui"),
            ):
                window._open_settings()
            self.assert_wait_cleared(window)
            self.assertFalse(window._check_quota_resume(now=2000))
            launch.assert_not_called()

    def test_starting_a_new_scan_or_manual_transcription_cancels_the_wait(self):
        with window_for(self.s) as window:
            window._on_quota_paused([class_item()], 1000.0)
            with patch.object(main_window.ScanWorker, "start") as start_scan:
                window._scan()
            start_scan.assert_called_once()
            self.assert_wait_cleared(window)
            window._on_quota_paused([class_item()], 1000.0)
            window.url_edit.setText("https://campus.zoom.us/rec/play/prueba")
            window.name_edit.setText("Clase de prueba")
            with (
                patch.object(window, "_ensure_credentials", return_value=""),
                patch.object(window, "_ensure_pipeline_health", return_value=True),
                patch.object(main_window.PipelineWorker, "start") as start_manual,
            ):
                window._start()
            start_manual.assert_called_once()
            self.assert_wait_cleared(window)

    def test_rejected_append_keeps_the_row_selected_and_out_of_the_batch(self):
        pending, running = class_item(1), class_item(2)
        with window_for(self.s) as window:
            window._on_scan_found([pending])
            window._queue_total = 1
            window._queue_items = [running]
            window.queue_worker = Mock()
            window.queue_worker.isRunning.return_value = True
            window.queue_worker.enqueue.return_value = 0
            window._append_to_queue()
            window.queue_worker.enqueue.assert_called_once()
            self.assertEqual(window._queue_total, 1)
            self.assertEqual(window._queue_items, [running])
            row = window.table.item(0, 0)
            self.assertTrue(row.flags() & Qt.ItemFlag.ItemIsEnabled)
            self.assertEqual(row.checkState(), Qt.CheckState.Checked)
            self.assertEqual(window.table.item(0, 5).text(), "Pendiente")
            self.assertIn("Continuar pendientes", window.scan_status.text())

    def test_out_of_range_queue_indexes_have_no_table_row(self):
        with window_for(self.s) as window:
            items = [class_item()]
            window._on_scan_found(items)
            window._queue_items = items
            self.assertEqual(window._queue_table_row(0), 0)
            for index in (-1, 1, 20):
                with self.subTest(index=index):
                    self.assertIsNone(window._queue_table_row(index))
