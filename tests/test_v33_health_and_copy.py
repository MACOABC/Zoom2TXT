"""F102 · full_health sin UnboundLocalError y textos honestos en GUI, Estado y arranque."""

import sys
import unittest
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace
from unittest.mock import DEFAULT, MagicMock, patch

import test_hardening as base
from PySide6 import QtWidgets
from PySide6.QtCore import QTimer
from v33_ui_fixtures import window_for

import main as entrypoint
from zoom2txt import config, health
from zoom2txt.gui import main_window
from zoom2txt.gui.health_view import HealthView
from zoom2txt.storage import StateStore
from zoom2txt.transcription import audio, quota


@contextmanager
def _startup_event_loop():
    with (
        patch.dict(
            sys.modules, {"PySide6.QtWebEngineWidgets": ModuleType("PySide6.QtWebEngineWidgets")}
        ),
        patch.object(sys, "argv", ["main.py"]),
        patch.object(
            QtWidgets, "QApplication", wraps=QtWidgets.QApplication, return_value=base.APP
        ),
        patch.object(base.APP, "exec", return_value=0),
        patch.object(entrypoint, "install_exception_handler"),
        patch("zoom2txt.gui.style.apply_theme"),
    ):
        yield


class HealthAndHonestCopyTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def _health_patches(self):
        self.s.blackboard_url = "https://example.invalid"
        cookie_file = self.root / "cookies.json"
        cookie_file.write_text("[]", encoding="utf-8")
        return (
            patch.object(health, "BB_COOKIES_FILE", cookie_file),
            patch("zoom2txt.blackboard.client.BlackboardClient"),
            patch.object(health, "credentials_status", return_value=[]),
            patch.object(config, "load_gemini_api_key", return_value="clave-ficticia-123"),
            patch("google.genai.Client"),
            patch.object(audio, "ffmpeg_path", return_value=None),
            patch.object(health, "yt_dlp_path", return_value=None),
        )

    def test_full_health_quota_store_error_after_ok_gemini_probe_returns_warning(self):
        p_cookie, p_bb, p_creds, p_key, p_genai, p_ff, p_yt = self._health_patches()
        with (
            p_cookie,
            p_bb as campus,
            p_creds,
            p_key,
            p_genai as gemini,
            p_ff,
            p_yt,
            patch.object(
                health,
                "StateStore",
                side_effect=RuntimeError(
                    "SQLite bloqueado Authorization: Bearer secreto-xyz-123456"
                ),
            ),
        ):
            campus.return_value.is_logged_in.return_value = True
            gemini.return_value.models.get.return_value = SimpleNamespace(display_name=quota.MODEL)
            results = health.full_health(self.s)
        by_key = {r.key: r for r in results}
        self.assertEqual(by_key["youtube"].status, "ok")
        row = by_key["gemini_quota"]
        self.assertEqual(row.status, "warning")
        self.assertIn("No se pudo comprobar", row.summary)
        self.assertNotIn("secreto-xyz-123456", row.detail)

    def test_full_health_quota_detail_respects_auto_resume_setting(self):
        p_cookie, p_bb, p_creds, p_key, p_genai, p_ff, p_yt = self._health_patches()
        store = StateStore(self.s)
        for model in quota.active_ladder():
            quota.remember_exhausted(store, model, 3600)
        with p_cookie, p_bb as campus, p_creds, p_key, p_genai as gemini, p_ff, p_yt:
            campus.return_value.is_logged_in.return_value = True
            gemini.return_value.models.get.return_value = SimpleNamespace(display_name=quota.MODEL)
            with self.subTest(auto_resume_quota=False):
                self.s.auto_resume_quota = False
                by_key = {r.key: r for r in health.full_health(self.s)}
                self.assertEqual(by_key["gemini_quota"].status, "warning")
                self.assertNotIn("se retoma sola", by_key["gemini_quota"].detail.lower())
            with self.subTest(auto_resume_quota=True):
                self.s.auto_resume_quota = True
                by_key = {r.key: r for r in health.full_health(self.s)}
                self.assertEqual(by_key["gemini_quota"].status, "warning")
                self.assertIn(
                    "La tanda se retoma sola si la app está abierta",
                    by_key["gemini_quota"].detail,
                )

    def test_full_health_quota_detail_uses_fallback_note_when_fallback_free(self):
        p_cookie, p_bb, p_creds, p_key, p_genai, p_ff, p_yt = self._health_patches()
        store = StateStore(self.s)
        quota.remember_exhausted(store, quota.MODEL, 3600)
        self.s.transcribe_fallback = True
        self.s.auto_resume_quota = False
        with p_cookie, p_bb as campus, p_creds, p_key, p_genai as gemini, p_ff, p_yt:
            campus.return_value.is_logged_in.return_value = True
            gemini.return_value.models.get.return_value = SimpleNamespace(display_name=quota.MODEL)
            by_key = {r.key: r for r in health.full_health(self.s)}
            self.assertIn("Gemini 3.5 Transcribe", by_key["gemini_quota"].detail)
            quota.remember_exhausted(store, quota.SECONDARY_TRANSCRIBE_MODEL, 3600)
            by_key = {r.key: r for r in health.full_health(self.s)}
        self.assertIn("Flash-Lite", by_key["gemini_quota"].detail)

    def test_transcription_checkbox_tooltip_states_request_and_48h_without_youtube(self):
        with window_for(self.s) as window:
            tooltip = window.delete_chk.toolTip()
        self.assertNotIn("se borra de google", tooltip.lower())
        self.assertNotIn("youtube", tooltip.lower())
        self.assertIn("pide", tooltip.lower())
        self.assertIn("48 h", tooltip)

    def test_import_toast_message_mentions_gemini_key_only_when_imported(self):
        imported_msg = entrypoint._import_toast_message({"jobs": 4, "gemini_key": "importada"})
        self.assertIn("4 clases en el historial", imported_msg)
        self.assertIn("y clave de Gemini", imported_msg)

        for status in ("sin_clave", "no_importada", "conservada", None):
            with self.subTest(gemini_key=status):
                summary = {"jobs": 4} if status is None else {"jobs": 4, "gemini_key": status}
                msg = entrypoint._import_toast_message(summary)
                self.assertIn("4 clases en el historial", msg)
                self.assertNotIn("clave de Gemini", msg)

    def test_main_import_toast_only_mentions_gemini_key_when_actually_imported(self):
        self.s.blackboard_url = "https://example.invalid"
        self.s.wizard_done = True
        self.s.save()
        for key_status, should_mention in (
            ("importada", True),
            ("no_importada", False),
            ("sin_clave", False),
        ):
            with self.subTest(gemini_key=key_status):
                fake_window = MagicMock()
                summary = {"jobs": 3, "gemini_key": key_status}
                with (
                    _startup_event_loop(),
                    patch("zoom2txt.edition_import.import_classic_data", return_value=summary),
                    patch.object(config, "credentials_status", return_value=[]),
                    patch.object(main_window, "MainWindow", return_value=fake_window),
                    patch.object(HealthView, "refresh"),
                    patch.object(QTimer, "singleShot"),
                    patch.multiple(
                        QtWidgets.QMessageBox,
                        critical=DEFAULT,
                        information=DEFAULT,
                        question=DEFAULT,
                        warning=DEFAULT,
                    ) as dialogs,
                ):
                    try:
                        code = entrypoint.main()
                    finally:
                        lock = getattr(base.APP, "_instance_lock", None)
                        if lock:
                            lock.unlock()
                self.assertEqual(code, 0, str(dialogs["critical"].call_args))
                fake_window.toasts.notify.assert_called_once()
                message = fake_window.toasts.notify.call_args.args[1]
                if should_mention:
                    self.assertIn("y clave de Gemini", message)
                else:
                    self.assertNotIn("clave de Gemini", message)


if __name__ == "__main__":
    unittest.main()
