"""La subida usa reintentos acotados y el respaldo respeta el máximo de audio."""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_hardening as base
from test_gemini_engine import APIError, FakeClient, busy, response, transcriber

from zoom2txt.transcription import gemini_client, quota


class TranscriberTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_transient_uploads_wait_and_recover(self):
        for failures in ([busy(), busy()], [ConnectionError("conexión simulada")]):
            with self.subTest(errors=len(failures)):
                client = FakeClient({quota.MODEL: [response("clase de prueba")]})
                tr, clock = transcriber(client)
                active = NS(name="files/simulado", state=NS(name="ACTIVE"))
                with patch.object(client, "upload", side_effect=[*failures, active]) as upload:
                    self.assertEqual(
                        tr.transcribe(Path(__file__), lambda _: None).text, "clase de prueba"
                    )
                self.assertEqual(upload.call_count, len(failures) + 1)
                self.assertEqual(clock.slept, [5.0, 15.0][: len(failures)])
                self.assertEqual((client.calls, client.deleted), ([quota.MODEL], 1))

    def test_permanent_upload_error_and_pause_stop_immediately(self):
        pause = InterruptedError("pausa simulada")
        for failure, expected in (
            (APIError(403, "clave rechazada"), gemini_client.GeminiAuthError),
            (pause, InterruptedError),
        ):
            with self.subTest(error=expected):
                client = FakeClient()
                tr, clock = transcriber(client)
                with (
                    patch.object(client, "upload", side_effect=failure) as upload,
                    self.assertRaises(expected) as caught,
                ):
                    tr.transcribe(Path(__file__), lambda _: None)
                if expected is InterruptedError:
                    self.assertIs(caught.exception, pause)
                self.assertEqual(client.calls, [])
                self.assertEqual(clock.slept, [])
                upload.assert_called_once()

    def test_persistent_busy_upload_exhausts_retry_budget(self):
        client = FakeClient()
        tr, _ = transcriber(client)
        with (
            patch.object(client, "upload", side_effect=busy()) as upload,
            self.assertRaises(gemini_client.GeminiUnavailable),
        ):
            tr.transcribe(Path(__file__), lambda _: None)
        self.assertEqual(upload.call_count, len(gemini_client.RETRY_SECONDS) + 1)
        self.assertEqual(client.calls, [])

    def test_failed_processing_never_generates_content(self):
        client = FakeClient()
        tr, _ = transcriber(client)
        processing = NS(name="files/simulado", state=NS(name="PROCESSING"))
        failed = NS(name=processing.name, state=NS(name="FAILED"))
        with (
            patch.object(client, "upload", return_value=processing),
            patch.object(client, "get", return_value=failed),
            self.assertRaises(gemini_client.GeminiUnavailable),
        ):
            tr.transcribe(Path(__file__), lambda _: None)
        self.assertEqual(client.calls, [])

    def test_audio_too_long_for_the_only_model_left_is_not_even_uploaded(self):
        client = FakeClient({quota.FALLBACK_MODEL: [response("respaldo", transcription=False)]})
        tr, _ = transcriber(client, exhausted={quota.MODEL, quota.SECONDARY_TRANSCRIBE_MODEL})
        self.assertEqual(tr.max_seconds(), gemini_client.GENERIC_MAX_SECONDS)
        with self.assertRaises(gemini_client.NeedsSplit):
            tr.transcribe(Path(__file__), lambda _: None, seconds=1300)
        self.assertEqual((client.calls, client.uploaded), ([], 0))

    def test_long_audio_splits_when_falling_back_to_secondary_transcribe(self):
        client = FakeClient({quota.SECONDARY_TRANSCRIBE_MODEL: [response("ok 3.5")]})
        tr, _ = transcriber(client, exhausted={quota.MODEL})
        with self.assertRaises(gemini_client.NeedsSplit):
            tr.transcribe(Path(__file__), lambda _: None, seconds=2700)
        self.assertEqual(client.calls, [])
        self.assertEqual(
            tr.transcribe(Path(__file__), lambda _: None, seconds=1350).text, "ok 3.5"
        )
        self.assertEqual(client.calls, [quota.SECONDARY_TRANSCRIBE_MODEL])
