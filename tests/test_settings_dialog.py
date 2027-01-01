"""Ajustes, la cuenta del campus y el asistente inicial."""

import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QCheckBox, QDialog, QLabel, QMessageBox

import main as entrypoint
from zoom2txt import config
from zoom2txt.gui import blackboard_login, settings_dialog, setup_wizard
from zoom2txt.gui.blackboard_login import AccountForm
from zoom2txt.gui.settings_dialog import SettingsDialog

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


def all_text(widget):
    return "\n".join(label.text() for label in widget.findChildren(QLabel))


class DirectionsTests(unittest.TestCase):
    def test_every_message_names_a_tab_that_exists(self):
        """Un aviso que dice «Ajustes → …» tiene que llevar a donde se arregla el problema."""
        package = Path(config.__file__).parent
        tabs = re.findall(r'\("\w+", "([^"]+)", ', (package / "gui/settings_dialog.py").read_text("utf-8"))
        self.assertGreaterEqual(len(tabs), 5)
        for file in package.rglob("*.py"):
            text = re.sub(r'"\s*\n\s*f?"', "", file.read_text("utf-8-sig"))  # une lo partido
            for place in re.findall(r"Ajustes → ([^.;,\n]{3,14})", text):
                with self.subTest(file=file.name, place=place):
                    self.assertTrue(place.startswith(tuple(tabs)))
            for place in re.findall(r"clave[^\"]{0,120}Ajustes → (\w+)", text):
                with self.subTest(file=file.name, key=place):
                    self.assertEqual(place, "Cuentas")


class SettingsTestCase(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.s.blackboard_url = "https://campus.example.invalid"
        cookies = self.root / "bb_cookies.json"
        self.cookies = cookies
        for module in (blackboard_login, settings_dialog):
            change = patch.object(module, "BB_COOKIES_FILE", cookies)
            change.start()
            self.addCleanup(change.stop)
        passwords = {
            (blackboard_login, "get_blackboard_password"): None,
            (blackboard_login, "set_blackboard_password"): None,
            (settings_dialog, "delete_blackboard_password"): None,
        }
        for (module, name), value in passwords.items():
            change = patch.object(module, name, return_value=value)
            setattr(self, name, change.start())
            self.addCleanup(change.stop)

    tearDown = base.HardeningTests.tearDown

    def dialog(self, **options):
        dialog = SettingsDialog(self.s, **options)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def save(self, dialog, answer=YES):
        """Pulsa «Guardar cambios»; devuelve los avisos que salieron."""
        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "question", return_value=answer) as question,
        ):
            dialog._save()
        self.asked = question.called
        return [call.args[2] for call in warning.call_args_list]


class SettingsDialogTests(SettingsTestCase):
    def test_every_option_is_saved_and_read_back(self):
        dialog = self.dialog()
        boxes = dialog.findChildren(QCheckBox)
        self.assertGreaterEqual(len(boxes), 10)
        before = [box.isChecked() for box in boxes]
        for box in boxes:
            box.setChecked(not box.isChecked())
        dialog.batch.setValue(3)
        dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("light"))
        dialog.grounding_combo.setCurrentIndex(dialog.grounding_combo.findData("tutor"))
        self.assertEqual(self.save(dialog), [])
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        loaded = config.Settings.load()
        self.assertEqual((loaded.batch_size, loaded.theme, loaded.ai_grounding), (3, "light", "tutor"))
        self.s.__dict__.update(loaded.__dict__)
        again = [box.isChecked() for box in self.dialog().findChildren(QCheckBox)]
        self.assertEqual(again, [not value for value in before])

    def test_nothing_changes_until_saving(self):
        self.s.save()
        before = config.SETTINGS_FILE.read_bytes()
        dialog = self.dialog()
        dialog.batch.setValue(9)
        dialog.time_marks_chk.toggle()
        dialog.reject()
        self.assertEqual(config.SETTINGS_FILE.read_bytes(), before)
        self.assertTrue(self.s.txt_time_marks)

    def test_a_wrong_folder_opens_its_tab_and_explains(self):
        for field, value in (("transcripts", "carpeta"), ("drive", str(self.root / "no existe"))):
            with self.subTest(field=field):
                dialog = self.dialog()
                getattr(dialog, field).edit.setText(value)
                (message,) = self.save(dialog)
                self.assertIn("carpeta", message)
                self.assertEqual(dialog.tabs.tabText(dialog.tabs.currentIndex()), "Carpetas")
                self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_it_opens_at_the_requested_tab_with_its_notice(self):
        dialog = self.dialog(section="notebooklm", notice="Falta tu clave de Gemini.")
        self.assertEqual(dialog.tabs.tabText(dialog.tabs.currentIndex()), "NotebookLM")
        self.assertIn("Falta tu clave de Gemini.", all_text(dialog))

    def test_important_effects_are_explained_in_view(self):
        text = all_text(self.dialog())
        for phrase in (
            "Solo se borra lo que descargó la app, nunca tus propios archivos.",
            "Google lo elimina a las 48 horas",
            "Gemini 3.5 Transcribe",
            "Zoom2TXT nunca lee sus cookies",
            "No incluye los textos, los videos, tus ajustes, contraseñas ni claves",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        self.assertNotIn("YouTube", text)

    def test_it_fits_a_small_laptop(self):
        size = self.dialog().minimumSizeHint()
        self.assertLessEqual(size.width(), 800)
        self.assertLessEqual(size.height(), 640)

    def test_changing_the_account_asks_and_forgets_the_old_session(self):
        self.s.blackboard_url, self.s.zoom_user = "https://uno.invalid", "ana"
        self.cookies.write_text("{}", encoding="utf-8")
        for answer, user, kept in ((NO, "ana", True), (YES, "luis", False)):
            with self.subTest(answer=answer):
                dialog = self.dialog()
                dialog.account.user_edit.setText("luis")
                self.assertEqual(self.save(dialog, answer), [])
                self.assertTrue(self.asked)
                self.assertEqual(self.s.zoom_user, user)
                self.assertEqual(self.cookies.exists(), kept)

    def test_a_key_that_fails_does_not_lose_the_new_account(self):
        dialog = self.dialog()
        dialog.account.user_edit.setText("luis")
        with patch.object(dialog.key, "save", return_value=False):
            self.save(dialog)
        self.assertEqual(self.s.zoom_user, "test")
        self.save(dialog)  # corregida la clave, se guarda todo
        self.assertEqual(self.s.zoom_user, "luis")

    def test_the_account_is_locked_while_work_is_running(self):
        dialog = self.dialog(account_locked=True)
        self.assertFalse(dialog.account.isEnabled())
        self.assertFalse(dialog.forget_btn.isEnabled())
        self.assertIn("primero pausa", all_text(dialog))

    def test_forgetting_the_session_deletes_every_local_copy(self):
        from zoom2txt.storage import StateStore

        self.s.blackboard_url, self.s.zoom_user = "https://uno.invalid", "ana"
        self.cookies.write_text("{}", encoding="utf-8")
        session = self.root / "sessions" / StateStore(self.s).namespace / "clase.json"
        session.parent.mkdir(parents=True)
        session.write_text("{}", encoding="utf-8")
        dialog = self.dialog()
        with (
            patch.object(settings_dialog, "DATA_DIR", self.root),
            patch.object(QMessageBox, "question", return_value=YES),
        ):
            dialog.forget_btn.click()
        self.assertFalse(self.cookies.exists())
        self.assertFalse(session.exists())
        self.delete_blackboard_password.assert_called_once_with("https://uno.invalid", "ana")

    def test_google_drive_is_only_searched_when_asked(self):
        folder = self.root / "Mi unidad" / "Zoom2TXT"
        with patch.object(settings_dialog, "detect_drive_dir", return_value=str(folder)) as detect:
            dialog = self.dialog()
            detect.assert_not_called()
            dialog._use_google_drive()
        self.assertTrue(folder.is_dir())
        self.assertEqual(dialog.drive.text(), str(folder))
        with (
            patch.object(settings_dialog, "detect_drive_dir", return_value=""),
            patch.object(QMessageBox, "information") as information,
        ):
            dialog._use_google_drive()
        self.assertIn("No encontré Google Drive", information.call_args.args[2])


class AccountFormTests(SettingsTestCase):
    def form(self):
        form = AccountForm(self.s)
        self.addCleanup(form.deleteLater)
        return form

    def test_empty_is_valid_and_half_filled_explains_what_is_missing(self):
        form = self.form()
        form.url_edit.setText("")
        form.user_edit.setText("")
        self.assertEqual(form.problem(), "")
        form.url_edit.setText("campus.example.invalid/ultra/course")
        self.assertIn("usuario", form.problem())
        form.user_edit.setText("ana")
        self.assertEqual(form.problem(), "")
        self.assertEqual(form.values(), ("https://campus.example.invalid", "ana"))

    def test_a_password_is_never_kept_if_the_secure_store_fails(self):
        form = self.form()
        form.url_edit.setText("https://campus.example.invalid")
        form.user_edit.setText("ana")
        form.password_edit.setText("contraseña-sintética")
        self.set_blackboard_password.side_effect = RuntimeError("sin almacén seguro")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(form.save(self.s))
        self.assertIn("no guarda contraseñas en texto plano", warning.call_args.args[2])
        self.s.save()
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn("contraseña-sintética".encode(), path.read_bytes())


class SetupWizardTests(SettingsTestCase):
    def setUp(self):
        super().setUp()
        self.s.blackboard_url = self.s.zoom_user = ""
        self.wizard = setup_wizard.SetupWizard(self.s)
        self.addCleanup(self.wizard.deleteLater)

    def page(self, kind):
        return self.wizard.findChild(kind)

    def test_it_talks_about_this_edition_only(self):
        text = all_text(self.wizard)
        self.assertIn("Gemini", text)
        for old in ("YouTube", "Google Cloud", "OAuth"):
            self.assertNotIn(old, text)

    def test_the_campus_is_optional(self):
        page = self.page(setup_wizard.AccountPage)
        self.assertTrue(page.isComplete())
        self.assertFalse(page.connect_btn.isEnabled())
        page.account.url_edit.setText("https://campus.example.invalid")
        self.assertFalse(page.isComplete())
        page.account.user_edit.setText("ana")
        self.assertTrue(page.isComplete())
        self.assertTrue(page.connect_btn.isEnabled())
        self.assertTrue(page.validatePage())
        self.assertEqual((self.s.blackboard_url, self.s.zoom_user), ("https://campus.example.invalid", "ana"))

    def test_folders_must_be_complete_paths(self):
        page = self.page(setup_wizard.FoldersPage)
        page.videos.edit.setText("videos")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.validatePage())
        warning.assert_called_once()
        page.videos.edit.setText(str(self.root / "Videos nuevos"))
        self.assertTrue(page.validatePage())
        self.wizard.accept()
        saved = json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(Path(saved["videos_dir"]), self.root / "Videos nuevos")
        self.assertTrue(saved["wizard_done"])

    def test_going_on_keeps_the_session_just_started(self):
        """«Siguiente» la borraba y había que entrar otra vez al buscar clases."""
        page = self.page(setup_wizard.AccountPage)
        page.account.url_edit.setText("https://campus.example.invalid")
        page.account.user_edit.setText("ana")

        def sign_in(*_):
            self.cookies.write_text("{}", encoding="utf-8")
            return True

        with patch.object(setup_wizard, "connect_blackboard", side_effect=sign_in):
            page.connect_btn.click()
        self.assertTrue(page.validatePage())
        self.assertTrue(self.cookies.exists())
        page.account.user_edit.setText("luis")
        self.assertTrue(page.validatePage())
        self.assertFalse(self.cookies.exists())  # esa sesión era de otra persona

    def test_what_was_filled_in_before_closing_it_is_kept(self):
        page = self.page(setup_wizard.AccountPage)
        page.account.url_edit.setText("https://campus.example.invalid")
        page.account.user_edit.setText("ana")
        page.validatePage()  # «Siguiente» y, en la página de la clave, «Ahora no»
        with (
            patch.object(setup_wizard, "SetupWizard", return_value=self.wizard),
            patch.object(self.wizard, "exec", side_effect=self.wizard.reject),
        ):
            entrypoint.run_wizard(self.s)
        self.assertEqual(config.Settings.load().zoom_user, "ana")

    def test_closing_it_saves_nothing(self):
        self.page(setup_wizard.FoldersPage).videos.edit.setText(str(self.root / "otra"))
        self.wizard.reject()
        self.assertFalse(config.SETTINGS_FILE.exists())


if __name__ == "__main__":
    unittest.main()
