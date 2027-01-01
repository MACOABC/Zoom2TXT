"""Entrar a Blackboard: sesión vencida, contraseña en el almacén seguro y acceso automático."""

import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
import test_hardening as base
from PySide6.QtCore import QUrl, Signal
from PySide6.QtWidgets import QWidget
from ui_fixtures import wait_until

from zoom2txt.auth import credentials
from zoom2txt.blackboard import client as bc
from zoom2txt.blackboard.browser_login import native_login_script
from zoom2txt.gui.login_webview import (
    ASKS_PASSWORD,
    BlackboardLoginDialog,
    CampusBrowser,
    _to_cookie,
)


class BlackboardLoginTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_network_failure_does_not_request_another_blackboard_login(self):
        client = bc.BlackboardClient("https://example.invalid")
        with patch.object(client.session, "get", side_effect=requests.ConnectionError("fixture")):
            with self.assertRaisesRegex(bc.BlackboardError, "conexión"):
                client.is_logged_in()
        client.session.close()

    def test_expired_session_requests_login_but_server_failure_keeps_session(self):
        client = bc.BlackboardClient("https://example.invalid")
        with patch.object(client.session, "get", return_value=Mock(status_code=401)):
            self.assertFalse(client.is_logged_in())
        with patch.object(client.session, "get", return_value=Mock(status_code=503)):
            with self.assertRaisesRegex(bc.BlackboardError, "503"):
                client.is_logged_in()
        client.session.close()

    def test_blackboard_password_is_scoped_to_campus_and_separate_from_zoom(self):
        ring = Mock()
        with patch.object(credentials, "secure_keyring", return_value=ring):
            credentials.set_blackboard_password(
                "https://one.invalid", "student", "synthetic-password"
            )
            credentials.get_blackboard_password("https://two.invalid", "student")
            credentials.get_zoom_password("student")
        stored_key = ring.set_password.call_args.args[1]
        self.assertNotEqual(stored_key, ring.get_password.call_args_list[0].args[1])
        self.assertNotEqual(stored_key, ring.get_password.call_args_list[1].args[1])

    def test_login_script_rejects_unencrypted_campus_url(self):
        with self.assertRaises(ValueError):
            native_login_script("http://example.invalid", "student", "synthetic-password")


class FakeBrowser(QWidget):
    """La página del campus, manejada por la prueba."""

    loadStarted = Signal()
    loadProgress = Signal(int)
    loadFinished = Signal(bool)
    urlChanged = Signal(QUrl)

    def __init__(self):
        super().__init__()
        self.cookies = [{"name": "sesion"}]
        self.loaded: list[str] = []
        self.scripts: list[str] = []
        self.answer = "missing"
        self.closed = False

    def load(self, url):
        self.loaded.append(url.toString())

    def url(self):
        return QUrl(self.loaded[-1])

    def run(self, script, callback):
        self.scripts.append(script)
        callback(self.answer)

    def close_page(self):
        self.closed = True


class LoginDialogTests(unittest.TestCase):
    CAMPUS = "https://campus.example.invalid"
    SECRET = "clave-sintetica"

    def setUp(self):
        base.HardeningTests.setUp(self)
        self.ring = {}
        patches = {
            "get_blackboard_password": lambda url, user: self.ring.get((url, user)),
            "set_blackboard_password": lambda url, user, secret: self.ring.update({(url, user): secret}),
            "get_zoom_password": lambda user: self.ring.get("anterior"),
        }
        for name, fake in patches.items():
            self.enterContext(patch.object(credentials, name, side_effect=fake))

    def tearDown(self):
        self.doCleanups()
        base.HardeningTests.tearDown(self)

    def dialog(self, saved: str = "") -> BlackboardLoginDialog:
        if saved:
            self.ring[self.CAMPUS, "alumna"] = saved
        dialog = BlackboardLoginDialog(self.CAMPUS + "/", user="alumna", browser=FakeBrowser())
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.done, 0)
        return dialog

    def test_the_saved_password_is_sent_only_once(self):
        dialog = self.dialog(self.SECRET)
        self.assertIn("contraseña guardada", dialog.banner.text())
        self.assertEqual(dialog.browser.loaded, [self.CAMPUS])
        dialog.browser.loadFinished.emit(True)  # el formulario todavía no aparece
        dialog.browser.answer = "submitted"
        dialog._fill()
        self.assertIn("Contraseña enviada", dialog.banner.text())
        self.assertFalse(dialog._timer.isActive())
        dialog.browser.answer = True  # el campus volvió a pedirla
        dialog.browser.loadFinished.emit(True)
        sent = [script for script in dialog.browser.scripts if self.SECRET in script]
        self.assertEqual(len(sent), 2)
        self.assertEqual(dialog.browser.scripts[-1], ASKS_PASSWORD)
        self.assertEqual(dialog.banner.tone(), "warning")
        self.assertIn("no aceptó", dialog.banner.text())
        self.assertNotIn(self.SECRET, dialog.banner.text())

    def test_an_external_provider_never_gets_the_password_from_the_app(self):
        dialog = self.dialog(self.SECRET)
        dialog.browser.answer = "external"
        dialog.browser.loadFinished.emit(True)
        self.assertIn("no envía tu contraseña", dialog.banner.text())

    def test_the_password_never_reaches_a_page_outside_the_campus(self):
        dialog = self.dialog(self.SECRET)
        dialog.browser.answer = "submitted"
        for place in ("https://acceso.example.invalid/saml", "http://campus.example.invalid/",
                      "https://campus.example.invalid:8443/", "about:blank"):  # fmt: skip
            with self.subTest(place=place):
                dialog.browser.loaded.append(place)
                dialog.browser.loadFinished.emit(True)
                self.assertEqual(dialog.browser.scripts, [])
                self.assertIn("no envía tu contraseña", dialog.banner.text())
        dialog.browser.loaded.append(self.CAMPUS + "/webapps/login/")
        dialog.browser.loadFinished.emit(True)
        self.assertIn("Contraseña enviada", dialog.banner.text())

    def test_a_corrected_password_is_a_new_attempt(self):
        """Algunos campus avisan del error sin recargar la página."""
        dialog = self.dialog(self.SECRET)
        dialog.browser.answer = "submitted"
        dialog.browser.loadFinished.emit(True)
        dialog._save("otra-sintetica")
        first, second = dialog.browser.scripts
        self.assertIn('"attempt": 1', first)
        self.assertIn('"attempt": 2', second)

    def test_without_a_password_you_sign_in_and_may_save_it(self):
        dialog = self.dialog()
        self.assertIn("Inicia sesión", dialog.banner.text())
        dialog.browser.loadFinished.emit(True)
        self.assertEqual(dialog.browser.scripts, [])
        self.assertTrue(dialog.card.isHidden())
        dialog.banner.action.click()
        self.assertFalse(dialog.card.isHidden())
        self.assertTrue(dialog.banner.action.isHidden() and dialog.legacy_btn.isHidden())
        dialog.save_btn.click()  # vacía: no hace nada
        self.assertEqual(self.ring, {})
        dialog.password.setText(self.SECRET)
        dialog.browser.answer = "submitted"
        dialog.save_btn.click()
        self.assertEqual(self.ring, {(self.CAMPUS, "alumna"): self.SECRET})
        self.assertEqual(dialog.password.text(), "")
        self.assertTrue(dialog.card.isHidden())
        self.assertIn("Contraseña enviada", dialog.banner.text())

    def test_the_password_of_an_old_version_can_be_reused(self):
        self.ring["anterior"] = self.SECRET
        dialog = self.dialog()
        self.assertFalse(dialog.legacy_btn.isHidden())
        dialog.legacy_btn.click()
        self.assertEqual(self.ring[self.CAMPUS, "alumna"], self.SECRET)

    def test_it_never_falls_back_to_plain_text(self):
        dialog = self.dialog()
        dialog.password.setText(self.SECRET)
        with patch.object(credentials, "set_blackboard_password", side_effect=RuntimeError("llavero")):
            dialog.save_btn.click()
        self.assertEqual(dialog.browser.scripts, [])
        self.assertIn("no guarda contraseñas en texto plano", dialog.banner.text())

    def test_it_closes_when_the_campus_lets_you_in(self):
        dialog = self.dialog()
        for url in ("http://campus.example.invalid/ultra", "https://otro.invalid/ultra", f"{self.CAMPUS}/"):
            dialog.browser.urlChanged.emit(QUrl(url))
        self.assertEqual(dialog.place.text(), "campus.example.invalid")
        self.assertFalse(dialog._entered)
        with patch("zoom2txt.gui.login_webview.SETTLE_MS", 0):
            dialog.browser.urlChanged.emit(QUrl(f"{self.CAMPUS}/ultra/stream"))
        self.assertTrue(wait_until(lambda: dialog.result() == dialog.DialogCode.Accepted))
        self.assertTrue(dialog.browser.closed)
        self.assertEqual(dialog.cookies, [{"name": "sesion"}])

    def test_without_internet_it_can_be_retried(self):
        dialog = self.dialog()
        dialog.browser.loadFinished.emit(False)
        self.assertEqual(dialog.banner.tone(), "error")
        dialog.banner.action.click()
        self.assertEqual(len(dialog.browser.loaded), 2)
        dialog.browser.loadStarted.emit()
        self.assertEqual(dialog.banner.tone(), "info")

    def test_only_the_cookies_of_the_campus_are_kept(self):
        browser = SimpleNamespace(cookies=[], _base=QUrl("https://aula.example.invalid"))
        browser._from_campus = partial(CampusBrowser._from_campus, browser)

        def receive(domain, value="1"):
            entry = {"name": "s", "value": value, "domain": domain, "expires": 1_900_000_000}
            CampusBrowser._keep(browser, _to_cookie(entry))

        for domain in (".example.invalid", "aula.example.invalid", "ajena.invalid", "la.example.invalid"):
            receive(domain)
        receive("aula.example.invalid", "2")  # la misma cookie, renovada
        self.assertEqual(
            [(c["domain"], c["value"], c["expires"]) for c in browser.cookies],
            [(".example.invalid", "1", 1_900_000_000), ("aula.example.invalid", "2", 1_900_000_000)],
        )


if __name__ == "__main__":
    unittest.main()
