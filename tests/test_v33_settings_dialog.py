"""T15 · Preferencias, cambios de credencial y cierre durante una prueba de conexión."""

import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QDialog, QMessageBox

from zoom2txt import config
from zoom2txt.gui import setup_wizard
from zoom2txt.gui.assistant_view import ApiKeyConfigDialog, AssistantView
from zoom2txt.gui.settings_dialog import SettingsDialog
from zoom2txt.gui.workers import GeminiConnectionTestWorker
from zoom2txt.storage import StateStore
from zoom2txt.transcription import gemini_engine as ge

SAVED = "clave-ficticia-guardada-123"
NEW = "clave-ficticia-reemplazo-456"


class TwoStageConnection(GeminiConnectionTestWorker):
    """El catálogo y la generación se desbloquean por separado, sin tráfico."""

    def __init__(self, parent):
        super().__init__(SAVED, None, parent)
        self.catalog = threading.Event()
        self.generating = threading.Event()
        self.generation = threading.Event()

    def run(self):
        if self.catalog.wait(5):
            self.generating.set()
            self.generation.wait(5)


class SettingsDialogTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def prepare_profile(self):
        self.s.blackboard_url = "https://example.invalid"
        self.s.wizard_done = True
        self.s.save()

    def set_quota(self):
        store = StateStore(self.s)
        for model in (ge.MODEL, ge.FALLBACK_MODEL):
            store.put("gemini_quota", model, until=time.time() + 3600)
        return store

    def save_in_settings(self, key):
        dialog = SettingsDialog(self.s)
        try:
            dialog.gemini_key_edit.setText(key)
            with patch.object(QMessageBox, "warning") as warned:
                dialog._save()
            warned.assert_not_called()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        finally:
            dialog.close()

    def test_checkboxes_read_and_save_independent_values(self):
        self.prepare_profile()
        self.s.auto_resume_quota = False
        self.s.txt_time_marks = True
        dialog = SettingsDialog(self.s)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.auto_resume_chk.isChecked())
        self.assertTrue(dialog.time_marks_chk.isChecked())
        dialog.auto_resume_chk.setChecked(True)
        dialog.time_marks_chk.setChecked(False)
        with patch.object(QMessageBox, "warning") as warning:
            dialog._save()
        warning.assert_not_called()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        loaded = config.Settings.load()
        self.assertTrue(loaded.auto_resume_quota)
        self.assertFalse(loaded.txt_time_marks)

    def test_settings_width_tooltip_and_removed_visibility_control(self):
        dialog = SettingsDialog(self.s)
        self.addCleanup(dialog.close)
        self.assertLess(dialog.minimumSizeHint().width(), 800)
        self.assertIn("Gemini Transcribe 1", dialog.fallback_chk.toolTip())
        self.assertIn("45 min", dialog.fallback_chk.toolTip())
        self.assertFalse(hasattr(dialog, "visibility"))

    def test_settings_reset_quota_only_when_the_effective_key_changes(self):
        self.prepare_profile()
        config.save_gemini_api_key(SAVED)
        store = self.set_quota()
        rows = store.list("gemini_quota")
        self.save_in_settings(SAVED)
        self.assertEqual(store.list("gemini_quota"), rows)
        self.save_in_settings(NEW)
        self.assertEqual(config.load_gemini_api_key(), NEW)
        self.assertEqual(store.list("gemini_quota"), [])

    def test_setup_wizard_uses_the_new_credential_for_quota(self):
        self.prepare_profile()
        config.save_gemini_api_key(SAVED)
        store = self.set_quota()
        with patch.object(setup_wizard, "get_blackboard_password", return_value=None):
            wizard = setup_wizard.SetupWizard(self.s)
        self.addCleanup(wizard.hide)
        page = wizard.findChildren(setup_wizard.GeminiKeyPage)[0]
        page.key_edit.setText(NEW)
        with patch.object(QMessageBox, "warning"), patch.object(QMessageBox, "information"):
            self.assertTrue(page.validatePage())
            wizard.accept()
        self.assertEqual(config.load_gemini_api_key(), NEW)
        self.assertEqual(store.list("gemini_quota"), [])

    def test_study_assistant_key_change_resets_quota_without_storing_the_key_in_records(self):
        self.prepare_profile()
        config.save_gemini_api_key(SAVED)
        store = self.set_quota()
        dialog = ApiKeyConfigDialog(self.s)
        self.addCleanup(dialog.close)
        dialog.key_edit.setText(NEW)
        with patch.object(QMessageBox, "warning"), patch.object(QMessageBox, "information"):
            dialog._save_and_accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(config.load_gemini_api_key(), NEW)
        self.assertEqual(store.list("gemini_quota"), [])
        with store.connect() as db:
            rows = db.execute("SELECT * FROM records").fetchall()
        for key in (SAVED, NEW):
            self.assertNotIn(key, json.dumps([tuple(r) for r in rows]))

    def test_study_inline_key_editor_also_compares_the_effective_credential(self):
        self.prepare_profile()
        config.save_gemini_api_key(SAVED)
        self.s.gemini_api_key = SAVED
        store = self.set_quota()
        rows = store.list("gemini_quota")
        with patch.object(AssistantView, "_maybe_refresh_models"):
            view = AssistantView(self.s)
            self.addCleanup(view.close)
            view.api_key_edit.setText(SAVED)
            view._save_inline_api_key()
            self.assertEqual(store.list("gemini_quota"), rows)
            view.api_key_edit.setText(NEW)
            view._save_inline_api_key()
        self.assertEqual(config.load_gemini_api_key(), NEW)
        self.assertEqual(store.list("gemini_quota"), [])

    def test_deleting_stored_key_compares_the_resulting_environment_credential(self):
        self.prepare_profile()
        for environment_key in (NEW, SAVED):
            with (
                self.subTest(environment_key=environment_key),
                patch.dict(os.environ, {"GEMINI_API_KEY": environment_key}),
            ):
                config.save_gemini_api_key(SAVED)
                store = self.set_quota()
                rows = store.list("gemini_quota")
                self.save_in_settings("")
                self.assertFalse((self.root / "gemini_key.json").exists())
                self.assertEqual(config.load_gemini_api_key(), environment_key)
                self.assertEqual(
                    store.list("gemini_quota"), [] if environment_key != SAVED else rows
                )

    def test_reject_during_catalog_waits_for_generation_then_closes_once(self):
        dialog = SettingsDialog(self.s)
        worker = TwoStageConnection(dialog)
        dialog._gemini_test_worker = worker
        finished = []
        dialog.finished.connect(finished.append)
        dialog.show()
        worker.start()
        try:
            started = time.monotonic()
            dialog.reject()
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(dialog.isVisible())
            worker.catalog.set()
            self.assertTrue(worker.generating.wait(2))
            base.APP.processEvents()
            self.assertTrue(dialog.isVisible())
            self.assertEqual(finished, [])
            worker.generation.set()
            deadline = time.monotonic() + 3
            while dialog.isVisible() and time.monotonic() < deadline:
                base.APP.processEvents()
                time.sleep(0.01)
            self.assertFalse(dialog.isVisible())
            self.assertEqual(finished, [QDialog.DialogCode.Rejected])
        finally:
            worker.catalog.set()
            worker.generation.set()
            worker.wait(5000)
            dialog.hide()
