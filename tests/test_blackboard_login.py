"""Entrar a Blackboard: sesión vencida, contraseña en el almacén seguro y acceso automático."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
import test_hardening as base

from zoom2txt.auth import credentials
from zoom2txt.blackboard import client as bc
from zoom2txt.blackboard.browser_login import native_login_script
from zoom2txt.gui.login_webview import BlackboardLoginDialog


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

    def test_missing_blackboard_password_explains_migration_instead_of_claiming_reconnection(self):
        dialog = SimpleNamespace(_password=None)
        hint = BlackboardLoginDialog._initial_hint(dialog)
        self.assertIn("Todavía no hay", hint)
        self.assertIn("versión anterior", hint)

    def test_legacy_password_button_reuses_existing_secret_without_retyping(self):
        dialog = SimpleNamespace(_user="student", _store_and_connect=Mock(), _hint=Mock())
        with patch.object(
            credentials, "get_zoom_password", return_value="synthetic-previous-password"
        ):
            BlackboardLoginDialog._use_legacy_password(dialog)
        dialog._store_and_connect.assert_called_once_with("student", "synthetic-previous-password")

    def test_migration_stores_scoped_password_and_restarts_auto_login(self):
        dialog = SimpleNamespace(
            _base_url="https://example.invalid",
            _password=None,
            _pass_edit=Mock(),
            _credentials_panel=Mock(),
            _hint=Mock(),
            _login_timer=Mock(),
            _try_login=Mock(),
        )
        with patch.object(credentials, "set_blackboard_password") as save:
            BlackboardLoginDialog._store_and_connect(dialog, "student", "synthetic-password")
        save.assert_called_once_with("https://example.invalid", "student", "synthetic-password")
        self.assertEqual(dialog._password, "synthetic-password")
        dialog._pass_edit.clear.assert_called_once()
        dialog._credentials_panel.hide.assert_called_once()
        dialog._try_login.assert_called_once()
        self.assertNotIn("synthetic-password", dialog._hint.setText.call_args.args[0])

    def test_migration_cannot_fall_back_to_plaintext_when_keyring_fails(self):
        dialog = SimpleNamespace(
            _base_url="https://example.invalid", _password=None, _hint=Mock(), _try_login=Mock()
        )
        with patch.object(
            credentials, "set_blackboard_password", side_effect=RuntimeError("fixture")
        ):
            BlackboardLoginDialog._store_and_connect(dialog, "student", "synthetic-password")
        self.assertIsNone(dialog._password)
        dialog._try_login.assert_not_called()

    def test_login_script_rejects_unencrypted_campus_url(self):
        with self.assertRaises(ValueError):
            native_login_script("http://example.invalid", "student", "synthetic-password")


if __name__ == "__main__":
    unittest.main()
