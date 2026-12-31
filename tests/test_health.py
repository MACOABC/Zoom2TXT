"""Estado: qué se comprueba, qué impide empezar y qué dice el informe que se comparte."""

import json
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QFileDialog

from zoom2txt import health
from zoom2txt.gui.health_view import HealthView
from zoom2txt.health import CHECKS, HealthResult
from zoom2txt.storage import StateStore
from zoom2txt.transcription import audio, quota

KEY = "clave-ficticia-123"


class HealthTests(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.s.blackboard_url = "https://campus.example.invalid"
        cookies = self.root / "cookies.json"
        cookies.write_text("[]", encoding="utf-8")
        for patcher in (
            patch.dict(os.environ, {"GEMINI_API_KEY": KEY}),
            patch.object(health, "BB_COOKIES_FILE", cookies),
            patch.object(health, "yt_dlp_path", return_value="yt-dlp"),
            patch.object(audio, "ffmpeg_path", return_value="ffmpeg"),
            patch.object(health, "run_process", return_value=NS(returncode=0)),
            patch.object(health.shutil, "disk_usage", return_value=NS(free=90 * 1024**3)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.campus = self.start(patch("zoom2txt.blackboard.client.BlackboardClient"))
        self.campus.return_value.is_logged_in.return_value = True
        self.gemini = self.start(patch("google.genai.Client"))
        self.store = StateStore(self.s)

    tearDown = base.HardeningTests.tearDown

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def check(self):
        return {result.key: result for result in health.full_health(self.s)}

    def test_everything_ready_keeps_the_display_order(self):
        results = health.full_health(self.s)
        self.assertEqual({r.key: r.summary for r in results if r.status != "ok"}, {})
        expected = [key for key, *_ in CHECKS if key != "drive"]  # sin carpeta de copia no se revisa
        self.assertEqual([result.key for result in results], expected)
        self.s.drive_dir = str(self.root / "copia")
        self.assertEqual(self.check()["drive"].status, "ok")

    def test_each_missing_account_is_reported_once_and_says_where_to_fix_it(self):
        self.s.blackboard_url = ""
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            problems = {key: r for key, r in self.check().items() if r.status != "ok"}
        self.assertEqual(
            {key: r.status for key, r in problems.items()},
            {"blackboard": "warning", "gemini": "error"},
        )
        for result in problems.values():
            self.assertIn("Ajustes → Cuentas", result.detail)
        self.gemini.assert_not_called()

    def test_google_problems_are_told_apart(self):
        rejected = Exception("400 API key not valid. Please pass a valid API key. " + KEY)
        for error, status in (
            (rejected, "error"),
            (ConnectionError("sin red"), "warning"),
            (Exception("503 UNAVAILABLE high demand"), "warning"),
        ):
            with self.subTest(status=status, error=str(error)[:20]):
                self.gemini.return_value.models.get.side_effect = error
                self.assertEqual(self.check()["gemini"].status, status)

    def test_an_expired_session_is_not_an_error(self):
        self.campus.return_value.is_logged_in.return_value = False
        for password, status in (("clave-guardada", "ok"), ("", "warning")):
            with (
                self.subTest(password=bool(password)),
                patch("zoom2txt.auth.credentials.get_blackboard_password", return_value=password),
            ):
                self.assertEqual(self.check()["blackboard"].status, status)

    def test_quota_explains_what_happens_next(self):
        self.assertEqual(self.check()["gemini_quota"].status, "ok")
        for model, fallback, resume, expected in (
            (quota.MODEL, True, True, "Mientras tanto se usa Gemini 3.5 Transcribe"),
            (quota.SECONDARY_TRANSCRIBE_MODEL, True, True, "Flash-Lite"),
            (quota.FALLBACK_MODEL, True, True, "La cola sigue sola si dejas la app abierta."),
            (quota.FALLBACK_MODEL, True, False, "Pulsa «Continuar» cuando se renueve."),
        ):
            with self.subTest(model=model, resume=resume):
                quota.remember_exhausted(self.store, model, 3600)
                self.s.transcribe_fallback, self.s.auto_resume_quota = fallback, resume
                row = self.check()["gemini_quota"]
                self.assertEqual(row.status, "warning")
                self.assertIn("agotó la cuota de hoy; vuelve a las", row.summary)
                self.assertIn(expected, row.detail)
        self.assertEqual(health.pipeline_blockers(self.s), [])  # la cola sabe esperar

    def test_a_broken_check_never_hides_the_others_nor_leaks_secrets(self):
        error = RuntimeError("SQLite bloqueado Authorization: Bearer secreto-xyz-123456")
        with patch.object(health, "StateStore", side_effect=error):
            results = self.check()
        for key in ("gemini_quota", "database"):
            self.assertEqual(results[key].status, "warning")
            self.assertEqual(results[key].summary, "No se pudo comprobar")
            self.assertNotIn("secreto-xyz-123456", results[key].detail)
        self.assertEqual(results["gemini"].status, "ok")

    def test_only_real_obstacles_stop_a_class(self):
        self.assertEqual(health.pipeline_blockers(self.s), [])
        with patch.object(health, "yt_dlp_path", return_value=None):
            self.assertEqual(health.pipeline_blockers(self.s), [])  # es solo un respaldo
        occupied = self.root / "archivo"
        occupied.write_bytes(b"no es una carpeta")
        for key, patcher in (
            ("disk", patch.object(health.shutil, "disk_usage", return_value=NS(free=512 * 1024**2))),
            ("engines", patch.object(audio, "ffmpeg_path", return_value=None)),
            ("transcripts", patch.object(self.s, "transcripts_dir", occupied)),
            ("database", patch.object(health, "StateStore", side_effect=OSError("dañada"))),
        ):
            with self.subTest(key=key), patcher:
                self.assertEqual([r.key for r in health.pipeline_blockers(self.s)], [key])

    def test_an_antivirus_blocking_ffmpeg_is_noticed(self):
        for outcome in ({"side_effect": PermissionError("bloqueado")}, {"return_value": NS(returncode=1)}):
            with self.subTest(outcome=str(outcome)), patch.object(health, "run_process", **outcome):
                self.assertIn("no se puede ejecutar", self.check()["engines"].summary)

    def test_the_shared_report_hides_the_home_folder_in_any_capitalization(self):
        home = self.root / "PerfilSintetico"
        result = HealthResult("case", "Prueba", "warning", str(home).upper(), str(home).lower())
        with patch("pathlib.Path.home", return_value=home):
            public = result.public()
        self.assertEqual((public["summary"], public["detail"]), ("%USERPROFILE%",) * 2)


class HealthViewTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def view(self, *results):
        view = HealthView(self.s)
        self.addCleanup(view.deleteLater)
        view._loaded(list(results))
        return view

    def test_problems_are_explained_with_words_not_only_color(self):
        disk = HealthResult("disk", "Espacio en disco", "error", "Solo quedan 0.5 GB libres",
                            "Libera al menos 2 GB.")  # fmt: skip
        ok = HealthResult("database", "Historial", "ok", "3 trabajos guardados")
        warning = HealthResult("gemini_quota", "Cuota de Gemini", "warning", "Agotada")
        for results, headline in (
            ((ok,), "Todo listo"),
            ((ok, warning), "Puedes trabajar, con algo por revisar"),
            ((disk, ok, warning), "Hay algo por corregir"),
            ((disk, disk), "Hay 2 cosas por corregir"),
        ):
            with self.subTest(headline=headline):
                self.assertEqual(self.view(*results).headline.text(), headline)
        view = self.view(disk, ok)
        self.assertEqual(view.table.item(0, 1).text(), "Por corregir")
        self.assertIn("Libera al menos 2 GB.", view.table.item(0, 2).text())

    def test_the_report_can_be_saved_and_has_no_secrets(self):
        view = self.view(HealthResult("gemini", "Clave", "error", "Rechazada", "Bearer abc123456789"))
        target = self.root / "informe"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")):
            view.export_button.click()
        report = json.loads(target.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(report["checks"][0]["status"], "error")
        self.assertNotIn("abc123456789", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
