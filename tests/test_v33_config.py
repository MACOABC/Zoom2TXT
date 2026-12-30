"""T03 · Clave de Gemini: solo acciones explícitas la guardan o borran, nunca en
claro, la del entorno no se copia a disco y la copia heredada nunca se pierde.
Los diálogos con «Probar conexión» esperan al hilo sin destruirlo ni bloquear."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_hardening as base
from PySide6.QtWidgets import QAbstractButton, QDialog, QLabel, QMessageBox

from zoom2txt import config, security
from zoom2txt.auth import credentials
from zoom2txt.core import pipeline
from zoom2txt.gui import setup_wizard, workers
from zoom2txt.gui.assistant_view import ApiKeyConfigDialog, AssistantView
from zoom2txt.gui.settings_dialog import SettingsDialog
from zoom2txt.storage import StateStore, atomic_write, digest

CAMPUS = "https://campus.example.invalid"
GUARDADA = "clave-ficticia-123"
NUEVA = "clave-nueva-456"
ENTORNO = "clave-entorno-789"
LEGADO = "clave-legado-222"
LARGA = "clave-ficticia-aaaaaaaaaa"  # 25 caracteres: el asistente pide al menos 20


def failing_protect():
    """DPAPI (o el llavero) no puede cifrar ni descifrar."""
    return patch.object(
        security, "_protect", side_effect=RuntimeError("Cifrado no disponible (prueba)")
    )


def wait_until(predicate, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        base.APP.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    base.APP.processEvents()
    return bool(predicate())


class ControlledWorker(workers.GeminiConnectionTestWorker):
    """Hilo de prueba: no llama a Google; termina cuando la prueba lo libera."""

    def __init__(self, release: threading.Event, parent):
        super().__init__("clave-ficticia-123", None, parent)
        self.release = release

    def run(self) -> None:
        self.release.wait(10)


class GeminiKeyStorageTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    # Auxiliares ----------------------------------------------------
    def key_file(self):
        return config.DATA_DIR / "gemini_key.json"

    def write_settings_json(self, **values):
        atomic_write(config.SETTINGS_FILE, json.dumps(values))

    def settings_json(self) -> dict:
        return json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))

    def plain_key_on_disk(self, key: str) -> bool:
        path = self.key_file()
        return path.is_file() and key in path.read_text(encoding="utf-8")

    # Ajustes nuevos --------------------------------------------------
    def test_new_preferences_default_to_true_and_round_trip(self):
        defaults = config.Settings()
        self.assertIs(defaults.auto_resume_quota, True)
        self.assertIs(defaults.txt_time_marks, True)
        config.Settings(
            zoom_user="test",
            blackboard_url=CAMPUS,
            videos_dir=self.s.videos_dir,
            transcripts_dir=self.s.transcripts_dir,
            materials_dir=self.s.materials_dir,
            auto_resume_quota=False,
            txt_time_marks=False,
        ).save()
        loaded = config.Settings.load()
        self.assertIs(loaded.auto_resume_quota, False)
        self.assertIs(loaded.txt_time_marks, False)
        self.write_settings_json(blackboard_url=CAMPUS, zoom_user="test")
        old = config.Settings.load()
        self.assertIs(old.auto_resume_quota, True)
        self.assertIs(old.txt_time_marks, True)

    # Settings.save no toca el secreto --------------------------------
    def test_saving_settings_never_deletes_nor_creates_the_key(self):
        config.save_gemini_api_key(GUARDADA)
        config.Settings(zoom_user="test", blackboard_url=CAMPUS, gemini_api_key="").save()
        self.assertTrue(self.key_file().is_file())
        self.assertEqual(config.load_gemini_api_key(), GUARDADA)
        self.key_file().unlink()
        config.Settings(zoom_user="test", blackboard_url=CAMPUS, gemini_api_key=NUEVA).save()
        self.assertFalse(self.key_file().exists())
        self.assertNotIn(NUEVA, config.SETTINGS_FILE.read_text(encoding="utf-8"))

    def test_a_failed_encryption_raises_and_keeps_the_previous_key(self):
        config.save_gemini_api_key(GUARDADA)
        before = self.key_file().read_bytes()
        with failing_protect(), self.assertRaises(RuntimeError):
            config.save_gemini_api_key(NUEVA)
        self.assertEqual(self.key_file().read_bytes(), before)
        self.assertNotIn(NUEVA.encode(), self.key_file().read_bytes())
        self.assertEqual(config.load_gemini_api_key(), GUARDADA)

    def test_a_plain_key_file_from_an_old_version_is_read_and_encrypted(self):
        atomic_write(self.key_file(), json.dumps({"api_key": GUARDADA}))
        self.assertEqual(config.stored_gemini_api_key(), GUARDADA)
        self.assertEqual(
            json.loads(self.key_file().read_text(encoding="utf-8")).get("zoom2txt_encrypted"), 1
        )
        self.assertFalse(self.plain_key_on_disk(GUARDADA))
        self.assertEqual(config.load_gemini_api_key(), GUARDADA)

    def test_a_legacy_key_in_settings_json_is_migrated(self):
        self.write_settings_json(
            blackboard_url=CAMPUS, zoom_user="test", gemini_api_key=LEGADO, schema_version=2
        )
        loaded = config.Settings.load()
        self.assertEqual(loaded.gemini_api_key, LEGADO)
        self.assertNotIn("gemini_api_key", self.settings_json())
        self.assertEqual(config.load_gemini_api_key(), LEGADO)
        self.assertEqual(
            json.loads(self.key_file().read_text(encoding="utf-8")).get("zoom2txt_encrypted"), 1
        )

    def test_the_only_legacy_copy_survives_a_failed_encryption(self):
        self.write_settings_json(
            blackboard_url=CAMPUS, zoom_user="test", gemini_api_key=LEGADO, schema_version=2
        )
        with failing_protect():
            loaded = config.Settings.load()
            self.assertEqual(loaded.gemini_api_key, LEGADO)
            self.assertEqual(self.settings_json().get("gemini_api_key"), LEGADO)
            loaded.save()
            self.assertEqual(self.settings_json().get("gemini_api_key"), LEGADO)
        self.assertFalse(self.plain_key_on_disk(LEGADO), "La clave no debe escribirse en claro")
        config.Settings.load()
        self.assertEqual(config.load_gemini_api_key(), LEGADO)
        self.assertNotIn("gemini_api_key", self.settings_json())
        self.assertEqual(
            json.loads(self.key_file().read_text(encoding="utf-8")).get("zoom2txt_encrypted"), 1
        )

    def test_two_inherited_copies_are_both_kept_while_nothing_is_verified_encrypted(self):
        # Nota obligatoria 7: un archivo en claro legible no prueba que exista una copia cifrada.
        atomic_write(self.key_file(), json.dumps({"api_key": GUARDADA}))
        self.write_settings_json(
            blackboard_url=CAMPUS, zoom_user="test", gemini_api_key=LEGADO, schema_version=2
        )
        with failing_protect():
            config.Settings.load().save()
        self.assertEqual(self.settings_json().get("gemini_api_key"), LEGADO)
        self.assertEqual(
            json.loads(self.key_file().read_text(encoding="utf-8")).get("api_key"), GUARDADA
        )

    def test_the_legacy_key_still_counts_as_configured_while_encryption_fails(self):
        # Nota obligatoria 7: la clave en memoria debe verse en credentials_status.
        self.write_settings_json(
            blackboard_url=CAMPUS,
            zoom_user="test",
            wizard_done=True,
            gemini_api_key=LEGADO,
            schema_version=2,
        )
        with failing_protect():
            loaded = config.Settings.load()
            self.assertNotIn("gemini", config.credentials_status(loaded))
        self.assertFalse(self.plain_key_on_disk(LEGADO), "La clave no debe escribirse en claro")

    def test_configured_profile_can_transcribe_with_its_only_legacy_key(self):
        self.write_settings_json(
            blackboard_url=CAMPUS,
            zoom_user="test",
            wizard_done=True,
            gemini_api_key=LEGADO,
            videos_dir=str(self.s.videos_dir),
            transcripts_dir=str(self.s.transcripts_dir),
            materials_dir=str(self.s.materials_dir),
        )
        key = "a" * 24
        video = self.s.videos_dir / "clase.mp4"
        video.write_bytes(b"grabacion sintetica")
        txt = self.s.transcripts_dir / "resultado.txt"
        txt.write_text("Texto de la clase.", encoding="utf-8")
        with failing_protect():
            settings = config.Settings.load()
            store = StateStore(settings)
            store.put("job", key, status="downloaded", video=str(video), video_hash=digest(video))
            with (
                patch.object(pipeline, "descargar_zoom") as download,
                patch.object(
                    pipeline,
                    "transcribir_con_gemini",
                    autospec=True,
                    return_value=(txt, {"words": 4, "warnings": [], "quality_known": True}),
                ) as transcribe,
                patch("zoom2txt.rag_engine.auto_ingest_transcript"),
            ):
                result, _ = pipeline.run_pipeline(
                    "",
                    "",
                    "Clase",
                    settings,
                    lambda _: None,
                    lambda _: None,
                    threading.Event(),
                    job_key=key,
                )
            self.assertEqual(result, txt)
            download.assert_not_called()
            transcribe.assert_called_once()
            args, kwargs = transcribe.call_args
            self.assertEqual(args[4] if len(args) > 4 else kwargs["api_key"], LEGADO)
            self.assertEqual(store.get("job", key)["status"], "done")
            self.assertEqual(self.settings_json().get("gemini_api_key"), LEGADO)
            self.assertFalse(self.plain_key_on_disk(LEGADO))

    # Variable de entorno --------------------------------------------
    def test_the_environment_key_is_used_but_never_prefilled_nor_copied(self):
        self.s.blackboard_url = CAMPUS
        with patch.dict(os.environ, {"GEMINI_API_KEY": ENTORNO}):
            self.assertEqual(config.stored_gemini_api_key(), "")
            self.assertEqual(config.load_gemini_api_key(), ENTORNO)
            self.s.gemini_api_key = config.load_gemini_api_key()  # lo que hace Settings.load()
            page = setup_wizard.GeminiKeyPage(self.s)
            self.assertEqual(page.key_edit.text(), "")
            self.assertTrue(page.isComplete())
            with patch.object(QMessageBox, "warning"):
                self.assertTrue(page.validatePage())
            self.assertFalse(self.key_file().exists())
            dialog = self.settings_dialog()
            self.assertEqual(dialog.gemini_key_edit.text(), "")
            self.save_settings_dialog(dialog)
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
            self.assertFalse(self.key_file().exists())
            self.assertNotIn(ENTORNO, config.SETTINGS_FILE.read_text(encoding="utf-8"))
            api_dialog = ApiKeyConfigDialog(self.s)
            self.addCleanup(api_dialog.close)
            self.assertEqual(api_dialog.key_edit.text(), "")
        page = setup_wizard.GeminiKeyPage(self.s)
        self.assertFalse(page.isComplete())

    # Asistente inicial ----------------------------------------------
    def make_wizard(self):
        password = patch.object(setup_wizard, "get_blackboard_password", return_value=None)
        password.start()
        self.addCleanup(password.stop)
        wizard = setup_wizard.SetupWizard(self.s)
        self.addCleanup(wizard.hide)
        return wizard

    def test_finishing_the_wizard_keeps_the_key_just_written(self):
        wizard = self.make_wizard()
        page = wizard.findChildren(setup_wizard.GeminiKeyPage)[0]
        self.assertEqual(page.key_edit.text(), "")
        page.key_edit.setText(LARGA)
        with (
            patch.object(QMessageBox, "warning"),
            patch.object(QMessageBox, "information"),
            patch.object(QMessageBox, "critical"),
        ):
            self.assertTrue(page.validatePage())
            wizard.accept()
        self.assertEqual(config.load_gemini_api_key(), LARGA)
        self.assertFalse(self.plain_key_on_disk(LARGA))

    def test_the_wizard_prefills_only_the_stored_key(self):
        config.save_gemini_api_key(LARGA)
        page = setup_wizard.GeminiKeyPage(self.s)
        self.assertEqual(page.key_edit.text(), LARGA)

    def test_the_wizard_warns_instead_of_saving_in_plain_text(self):
        page = setup_wizard.GeminiKeyPage(self.s)
        page.key_edit.setText(LARGA)
        with failing_protect(), patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.validatePage())
        warning.assert_called()
        self.assertFalse(self.plain_key_on_disk(LARGA))

    def test_the_welcome_page_no_longer_mentions_youtube_or_google_cloud(self):
        page = setup_wizard.WelcomePage()
        self.addCleanup(page.close)
        texts = [label.text() for label in page.findChildren(QLabel)]
        texts += [button.text() for button in page.findChildren(QAbstractButton)]
        joined = "\n".join(texts)
        self.assertNotIn("YouTube", joined)
        self.assertNotIn("Google Cloud", joined)

    def test_testing_the_key_runs_in_a_background_thread(self):
        main_thread = threading.get_ident()
        threads: list[int] = []

        def fake_connection_test(key, model=None):
            threads.append(threading.get_ident())
            return True, "Conexión verificada (prueba)."

        patches = [patch.object(config, "test_gemini_connection", side_effect=fake_connection_test)]
        if hasattr(setup_wizard, "test_gemini_connection"):
            patches.append(
                patch.object(
                    setup_wizard, "test_gemini_connection", side_effect=fake_connection_test
                )
            )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        page = setup_wizard.GeminiKeyPage(self.s)
        page.key_edit.setText(LARGA)
        page._test()
        running = page.findChildren(workers.GeminiConnectionTestWorker)
        try:
            self.assertTrue(running, "La prueba de la clave no usó GeminiConnectionTestWorker")
            for worker in running:
                self.assertTrue(worker.wait(5000))
            self.assertTrue(
                wait_until(lambda: "Conexión verificada (prueba)" in page.status.text())
            )
        finally:
            for worker in running:
                worker.wait(5000)
        self.assertTrue(threads)
        self.assertNotIn(main_thread, threads)

    def test_closing_the_wizard_waits_for_the_key_test_thread(self):
        wizard = self.make_wizard()
        page = wizard.findChildren(setup_wizard.GeminiKeyPage)[0]
        release = threading.Event()
        worker = ControlledWorker(release, page)
        worker.start()
        try:
            wizard.show()
            base.APP.processEvents()
            with (
                patch.object(QMessageBox, "information"),
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            ):
                wizard.reject()
                base.APP.processEvents()
                self.assertTrue(
                    wizard.isVisible(), "El asistente se cerró con la prueba de la clave en curso"
                )
                self.assertTrue(worker.isRunning())
                release.set()
                self.assertTrue(
                    wait_until(lambda: not wizard.isVisible()), "El asistente no se cerró"
                )
        finally:
            release.set()
            worker.wait(5000)

    # Ajustes -----------------------------------------------------------
    def settings_dialog(self):
        self.s.blackboard_url = CAMPUS
        dialog = SettingsDialog(self.s)
        self.addCleanup(dialog.close)
        return dialog

    def save_settings_dialog(self, dialog):
        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch.object(QMessageBox, "information"),
        ):
            dialog._save()
        return warning

    def test_settings_delete_and_replace_the_key_explicitly(self):
        config.save_gemini_api_key(GUARDADA)
        dialog = self.settings_dialog()
        self.assertEqual(dialog.gemini_key_edit.text(), GUARDADA)
        dialog.gemini_key_edit.setText("")
        self.save_settings_dialog(dialog)
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertFalse(self.key_file().exists())
        again = self.settings_dialog()
        again.gemini_key_edit.setText(NUEVA)
        self.save_settings_dialog(again)
        self.assertEqual(
            json.loads(self.key_file().read_text(encoding="utf-8")).get("zoom2txt_encrypted"), 1
        )
        self.assertEqual(config.load_gemini_api_key(), NUEVA)

    def test_settings_warn_and_stay_open_if_the_key_cannot_be_protected(self):
        config.save_gemini_api_key(GUARDADA)
        dialog = self.settings_dialog()
        dialog.gemini_key_edit.setText(NUEVA)
        with failing_protect():
            warning = self.save_settings_dialog(dialog)
        warning.assert_called()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(config.load_gemini_api_key(), GUARDADA)
        self.assertFalse(self.plain_key_on_disk(NUEVA))

    # Asistente de estudio ----------------------------------------------
    def test_ai_settings_prefill_the_stored_key(self):
        config.save_gemini_api_key(GUARDADA)
        self.s.gemini_api_key = ""
        dialog = ApiKeyConfigDialog(self.s)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.key_edit.text(), GUARDADA)

    def test_study_preferences_and_refresh_do_not_copy_an_environment_key(self):
        self.s.blackboard_url = CAMPUS
        self.s.gemini_api_key = ENTORNO
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": ENTORNO}),
            patch.object(AssistantView, "sync_transcripts"),
            patch.object(AssistantView, "_maybe_refresh_models"),
        ):
            view = AssistantView(self.s)
            self.addCleanup(view.close)
            self.assertEqual(view.api_key_edit.text(), "")
            view.refresh()
            self.assertEqual(view.api_key_edit.text(), "")
            view._on_semantic_toggled(False)
            view._on_grounding_toggled(False)
            self.assertFalse(self.key_file().exists())
            self.assertNotIn(ENTORNO, config.SETTINGS_FILE.read_text(encoding="utf-8"))

    def test_study_inline_save_keeps_stored_key_if_encryption_fails(self):
        self.s.gemini_api_key = GUARDADA
        config.save_gemini_api_key(GUARDADA)
        before = self.key_file().read_bytes()
        view = AssistantView(self.s)
        self.addCleanup(view.close)
        view.api_key_edit.setText(NUEVA)
        with failing_protect(), patch.object(QMessageBox, "warning"):
            view._save_inline_api_key()
        self.assertEqual(self.key_file().read_bytes(), before)
        self.assertEqual(config.load_gemini_api_key(), GUARDADA)

    def test_ai_settings_warn_without_raising_if_the_key_cannot_be_protected(self):
        config.save_gemini_api_key(GUARDADA)
        dialog = ApiKeyConfigDialog(self.s)
        self.addCleanup(dialog.close)
        dialog.key_edit.setText(NUEVA)
        with (
            failing_protect(),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "critical") as critical,
            patch.object(QMessageBox, "information") as information,
        ):
            dialog._save_and_accept()
        warned = (
            warning.called or critical.called or information.called or not dialog.status.isHidden()
        )
        self.assertTrue(warned, "No se avisó que la clave no se pudo guardar")
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(config.load_gemini_api_key(), GUARDADA)
        self.assertFalse(self.plain_key_on_disk(NUEVA))

    def test_closing_ai_settings_waits_for_the_test_thread_without_blocking(self):
        dialog = ApiKeyConfigDialog(self.s)
        release = threading.Event()
        worker = ControlledWorker(release, dialog)
        dialog._test_worker = worker
        worker.start()
        try:
            dialog.show()
            base.APP.processEvents()
            started = time.monotonic()
            dialog.reject()
            self.assertLess(time.monotonic() - started, 1.0, "Cerrar no debe bloquear la interfaz")
            base.APP.processEvents()
            self.assertTrue(
                dialog.isVisible(), "El diálogo se cerró con la prueba de conexión en curso"
            )
            self.assertTrue(worker.isRunning())
            release.set()
            self.assertTrue(wait_until(lambda: not dialog.isVisible()), "El diálogo no se cerró")
        finally:
            release.set()
            worker.wait(5000)
            dialog.hide()

    # Llavero -------------------------------------------------------------
    def test_deleting_the_zoom_password_uses_the_secure_keyring(self):
        ring = Mock()
        with (
            patch.object(credentials, "secure_keyring", return_value=ring),
            patch.object(credentials.keyring, "delete_password") as direct,
        ):
            credentials.delete_zoom_password("usuario-ficticio-z2t")
        ring.delete_password.assert_called_once()
        self.assertEqual(ring.delete_password.call_args.args[1], "usuario-ficticio-z2t")
        direct.assert_not_called()
        with (
            patch.object(
                credentials, "secure_keyring", side_effect=RuntimeError("sin almacén seguro")
            ),
            patch.object(credentials.keyring, "delete_password"),
        ):
            credentials.delete_zoom_password("usuario-ficticio-z2t")


if __name__ == "__main__":
    unittest.main()
