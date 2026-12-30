"""La clave de Gemini: se guarda solo cifrada, la del entorno nunca se copia a disco y una
copia heredada de versiones antiguas no se pierde."""

import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QDialog, QMessageBox
from ui_fixtures import wait_until

from zoom2txt import config, security
from zoom2txt.gui import gemini_key, setup_wizard, workers
from zoom2txt.gui.gemini_key import GeminiKeyField, KeyGuideDialog
from zoom2txt.gui.settings_dialog import SettingsDialog
from zoom2txt.storage import StateStore, atomic_write
from zoom2txt.transcription import quota

CAMPUS = "https://campus.example.invalid"
SAVED = "clave-ficticia-guardada-123"
NEW = "clave-ficticia-reemplazo-456"
ENVIRONMENT = "clave-ficticia-entorno-789"
LEGACY = "clave-ficticia-heredada-222"


def failing_protection():
    """Ni DPAPI ni el llavero pueden cifrar."""
    return patch.object(security, "_protect", side_effect=RuntimeError("Sin cifrado (prueba)"))


class KeyTestCase(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def key_file(self):
        return config.DATA_DIR / "gemini_key.json"

    def settings_json(self):
        return json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))

    def write_old_settings(self, **values):
        fields = {"blackboard_url": CAMPUS, "zoom_user": "test", "gemini_api_key": LEGACY}
        atomic_write(config.SETTINGS_FILE, json.dumps({**fields, "schema_version": 2, **values}))

    def assert_encrypted(self, key):
        content = self.key_file().read_text(encoding="utf-8")
        self.assertEqual(json.loads(content).get("zoom2txt_encrypted"), 1)
        self.assertNotIn(key, content)
        self.assertEqual(config.load_gemini_api_key(), key)

    def assert_not_on_disk(self, key):
        for path in config.DATA_DIR.rglob("*"):
            if path.is_file():
                self.assertNotIn(key.encode(), path.read_bytes(), path.name)


class StorageTests(KeyTestCase):
    def test_saving_settings_never_deletes_nor_writes_the_key(self):
        config.save_gemini_api_key(SAVED)
        config.Settings(zoom_user="test", blackboard_url=CAMPUS).save()
        self.assert_encrypted(SAVED)
        self.assertNotIn("gemini_api_key", self.settings_json())

    def test_a_failed_encryption_keeps_the_previous_key(self):
        config.save_gemini_api_key(SAVED)
        before = self.key_file().read_bytes()
        with failing_protection(), self.assertRaises(RuntimeError):
            config.save_gemini_api_key(NEW)
        self.assertEqual(self.key_file().read_bytes(), before)
        self.assertEqual(config.load_gemini_api_key(), SAVED)

    def test_a_plain_file_from_an_old_version_is_read_and_encrypted(self):
        atomic_write(self.key_file(), json.dumps({"api_key": SAVED}))
        self.assertEqual(config.stored_gemini_api_key(), SAVED)
        self.assert_encrypted(SAVED)

    def test_a_key_inside_an_old_settings_file_is_moved_out(self):
        self.write_old_settings()
        config.Settings.load()
        self.assertNotIn("gemini_api_key", self.settings_json())
        self.assert_encrypted(LEGACY)

    def test_the_only_old_copy_survives_a_failed_encryption(self):
        self.write_old_settings()
        with failing_protection():
            loaded = config.Settings.load()
            loaded.save()
            self.assertEqual(self.settings_json()["gemini_api_key"], LEGACY)
            self.assertNotIn("gemini", config.credentials_status(loaded))
            self.assertEqual(config.load_gemini_api_key(), LEGACY)
        self.assertFalse(self.key_file().exists())
        config.Settings.load()
        self.assert_encrypted(LEGACY)
        self.assertNotIn("gemini_api_key", self.settings_json())

    def test_two_old_copies_are_kept_until_one_is_encrypted(self):
        atomic_write(self.key_file(), json.dumps({"api_key": SAVED}))
        self.write_old_settings()
        with failing_protection():
            config.Settings.load().save()
        self.assertEqual(self.settings_json()["gemini_api_key"], LEGACY)
        self.assertEqual(json.loads(self.key_file().read_text(encoding="utf-8"))["api_key"], SAVED)

    def test_changing_the_key_forgets_the_limits_of_the_previous_one(self):
        config.save_gemini_api_key(SAVED)
        store = StateStore(self.s)
        store.put("gemini_quota", quota.MODEL, until=time.time() + 3600)
        config.use_gemini_key(self.s, SAVED)
        self.assertTrue(store.list("gemini_quota"))
        config.use_gemini_key(self.s, NEW)
        self.assertEqual(store.list("gemini_quota"), [])
        with store.connect() as db:
            rows = json.dumps([tuple(row) for row in db.execute("SELECT * FROM records")])
        self.assertNotIn(SAVED, rows)
        self.assertNotIn(NEW, rows)

    def test_deleting_the_key_compares_against_the_environment_one(self):
        for environment, forgotten in ((NEW, True), (SAVED, False)):
            with (
                self.subTest(forgotten=forgotten),
                patch.dict(os.environ, {"GEMINI_API_KEY": environment}),
            ):
                config.save_gemini_api_key(SAVED)
                store = StateStore(self.s)
                store.put("gemini_quota", quota.MODEL, until=time.time() + 3600)
                config.use_gemini_key(self.s, "")
                self.assertFalse(self.key_file().exists())
                self.assertEqual(config.load_gemini_api_key(), environment)
                self.assertEqual(store.list("gemini_quota") == [], forgotten)


class KeyFieldTests(KeyTestCase):
    def field(self):
        field = GeminiKeyField()
        self.addCleanup(field.deleteLater)
        return field

    def test_it_shows_only_the_stored_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ENVIRONMENT}):
            field = self.field()
            self.assertEqual(field.edit.text(), "")
            self.assertTrue(field.ready())
            self.assertIn("GEMINI_API_KEY", field.edit.placeholderText())
            self.assertTrue(field.save(self.s))
        self.assertFalse(self.key_file().exists())
        self.assertFalse(self.field().ready())
        config.save_gemini_api_key(SAVED)
        self.assertEqual(self.field().edit.text(), SAVED)

    def test_a_short_key_is_not_ready(self):
        field = self.field()
        field.edit.setText("corta")
        self.assertFalse(field.ready())
        field.edit.setText(NEW)
        self.assertTrue(field.ready())

    def test_it_warns_instead_of_saving_in_plain_text(self):
        config.save_gemini_api_key(SAVED)
        field = self.field()
        field.edit.setText(NEW)
        with failing_protection(), patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(field.save(self.s))
        warning.assert_called_once()
        self.assertEqual(config.load_gemini_api_key(), SAVED)
        self.assert_not_on_disk(NEW)

    def test_testing_the_key_runs_in_a_background_thread(self):
        threads = []

        def connection(key, model=None):
            threads.append((threading.get_ident(), key))
            return key == NEW, "Resultado de la prueba"

        field = self.field()
        for key, tone in ((NEW, "success"), (SAVED, "error")):
            with (
                self.subTest(tone=tone),
                patch.object(config, "test_gemini_connection", side_effect=connection),
            ):
                field.edit.setText(key)
                field.test()
                self.assertFalse(field.test_btn.isEnabled())
                self.assertTrue(wait_until(field.test_btn.isEnabled))
                self.assertTrue(field._worker.wait(5000))
                self.assertEqual(threads[-1][1], key)
        self.assertNotIn(threading.get_ident(), [ident for ident, _ in threads])
        self.assertFalse(self.key_file().exists())  # probar no guarda

    def test_the_links_open_google_ai_studio_and_the_guide_is_in_plain_steps(self):
        with patch.object(gemini_key.QDesktopServices, "openUrl") as opened:
            gemini_key.open_ai_studio()
        self.assertEqual(opened.call_args.args[0].toString(), config.AI_STUDIO_APIKEY_URL)
        guide = KeyGuideDialog()
        self.addCleanup(guide.deleteLater)
        self.assertTrue(guide.windowTitle())


class DialogsWithKeyTests(KeyTestCase):
    def wizard(self):
        wizard = setup_wizard.SetupWizard(self.s)
        self.addCleanup(wizard.deleteLater)
        return wizard, wizard.findChild(setup_wizard.KeyPage)

    def test_the_wizard_saves_the_key_just_written(self):
        wizard, page = self.wizard()
        self.assertFalse(page.isComplete())
        page.key.edit.setText(NEW)
        self.assertTrue(page.isComplete())
        self.assertTrue(page.validatePage())
        wizard.accept()
        self.assert_encrypted(NEW)
        self.assertTrue(config.Settings.load().wizard_done)

    def test_settings_replace_and_delete_the_key_only_on_save(self):
        self.s.blackboard_url = CAMPUS
        config.save_gemini_api_key(SAVED)
        for typed, accept, expected in ((NEW, False, SAVED), (NEW, True, NEW), ("", True, "")):
            with self.subTest(typed=typed, accept=accept):
                dialog = SettingsDialog(self.s)
                self.addCleanup(dialog.deleteLater)
                dialog.key.edit.setText(typed)
                with patch.object(QMessageBox, "warning") as warning:
                    dialog._save() if accept else dialog.reject()
                warning.assert_not_called()
                self.assertEqual(config.load_gemini_api_key(), expected)

    def test_settings_stay_open_if_the_key_cannot_be_protected(self):
        self.s.blackboard_url = CAMPUS
        config.save_gemini_api_key(SAVED)
        dialog = SettingsDialog(self.s)
        self.addCleanup(dialog.deleteLater)
        dialog.key.edit.setText(NEW)
        with failing_protection(), patch.object(QMessageBox, "warning") as warning:
            dialog._save()
        warning.assert_called_once()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(config.load_gemini_api_key(), SAVED)

    def test_closing_waits_for_the_test_thread_without_freezing(self):
        release = threading.Event()

        class SlowTest(workers.GeminiConnectionTestWorker):
            def run(self):
                release.wait(10)

        for build in (lambda: SettingsDialog(self.s), lambda: self.wizard()[0]):
            release.clear()
            dialog = build()
            self.addCleanup(dialog.deleteLater)
            with self.subTest(dialog=type(dialog).__name__):
                worker = SlowTest(SAVED, None, dialog)
                finished = []
                dialog.finished.connect(finished.append)
                worker.start()
                try:
                    dialog.show()
                    started = time.monotonic()
                    dialog.reject()
                    self.assertLess(time.monotonic() - started, 1)
                    base.APP.processEvents()
                    self.assertTrue(dialog.isVisible())
                    release.set()
                    self.assertTrue(wait_until(lambda dialog=dialog: not dialog.isVisible()))
                    self.assertEqual(finished, [QDialog.DialogCode.Rejected])
                finally:
                    release.set()
                    worker.wait(5000)


if __name__ == "__main__":
    unittest.main()
