"""T18. La cuota que muestra Estado procede del perfil local."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_hardening as base

from zoom2txt import config, demo, health
from zoom2txt.storage import StateStore
from zoom2txt.transcription import audio, quota


class HealthDemoTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_full_health_reports_local_quota_in_display_order(self):
        self.s.blackboard_url = "https://example.invalid"
        cookie_file = self.root / "cookies.json"
        cookie_file.write_text("[]", encoding="utf-8")
        with (
            patch.object(health, "BB_COOKIES_FILE", cookie_file),
            patch("zoom2txt.blackboard.client.BlackboardClient") as campus,
            patch.object(health, "credentials_status", return_value=[]),
            patch.object(config, "load_gemini_api_key", return_value="clave-ficticia-123"),
            patch("google.genai.Client") as gemini,
            patch.object(audio, "ffmpeg_path", return_value=None),
            patch.object(health, "yt_dlp_path", return_value=None),
        ):
            campus.return_value.is_logged_in.return_value = True
            gemini.return_value.models.get.return_value = SimpleNamespace(display_name=quota.MODEL)
            with self.subTest(quota="libre"):
                results = health.full_health(self.s)
                by_key = {r.key: r for r in results}
                self.assertEqual(by_key["gemini_quota"].status, "ok")
                self.assertIn("gemini_quota", health.HEALTH_ORDER)
                keys = [r.key for r in results]
                self.assertEqual(keys.index("gemini_quota"), keys.index("youtube") + 1)
            quota.remember_exhausted(StateStore(self.s), quota.MODEL, 3600)
            by_key = {r.key: r for r in health.full_health(self.s)}
            self.assertEqual(by_key["gemini_quota"].status, "warning")
            self.assertEqual(
                {r.key for r in health.quick_health(self.s)},
                {
                    "accounts",
                    "videos",
                    "transcripts",
                    "materials",
                    "disk",
                    "engines",
                    "database",
                    "drive",
                    "ai_assistant",
                },
            )
            self.assertNotIn("gemini_quota", [r.key for r in health.pipeline_blockers(self.s)])

    def test_public_report_hides_home_with_different_capitalization(self):
        home = self.root / "PerfilSintetico"
        result = health.HealthResult(
            "case", "Prueba", "warning", str(home).upper(), str(home).lower()
        )
        with patch("pathlib.Path.home", return_value=home):
            public = result.public()
        for field in ("summary", "detail"):
            self.assertEqual(public[field], "%USERPROFILE%")

    def test_demo_stages_describe_the_gemini_workflow(self):
        labels = " ".join(demo.DEMO_STAGE_LABELS)
        self.assertIn("Gemini", labels)
        self.assertNotIn("Subiendo como no listado", labels)
        self.assertNotIn("Esperando subtítulos", labels)
