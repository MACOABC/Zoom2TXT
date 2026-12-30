"""Diagnósticos, decisión de repetir un tramo escaso y medición de voz."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from unittest.mock import patch

import test_hardening as base
from test_gemini_engine import varied
from v33_cache_fixtures import ScriptedTranscriber, make_job, read_manifest

from zoom2txt.transcription import gemini_client, quality, quota
from zoom2txt.transcription import gemini_engine as ge


class SparseTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_pick_better_keeps_text_and_its_own_diagnosis_together(self):
        # (primer diagnóstico, segundo diagnóstico, longitudes, intento elegido)
        cases = [
            ("escaso", "", 8, 3, 2),
            ("vacío", "", 0, 9, 2),
            ("bucle", "", 35, 7, 2),
            ("inventado", "", 40, 5, 2),
            ("escaso", "bucle", 5, 30, 2),  # 30 palabras buenas valen más que 5
            ("escaso", "bucle", 30, 5, 1),
            ("escaso", "inventado", 5, 30, 1),
            ("escaso", "vacío", 5, 0, 1),
            ("escaso", "escaso", 5, 8, 2),
            ("escaso", "escaso", 8, 5, 1),
            ("vacío", "escaso", 0, 4, 2),
            ("vacío", "bucle", 0, 10, 2),
            ("vacío", "inventado", 0, 30, 1),
            ("vacío", "vacío", 0, 0, 1),
            ("bucle", "bucle", 5, 8, 2),
            ("bucle", "bucle", 8, 5, 1),
            ("bucle", "vacío", 5, 0, 1),
            ("bucle", "inventado", 5, 8, 1),
            ("inventado", "escaso", 50, 4, 2),
        ]
        for first_problem, second_problem, n, m, winner in cases:
            with self.subTest(first=first_problem, second=second_problem, lengths=(n, m)):
                first = gemini_client.ChunkResult(varied("primero", n), "STOP", 0, 0, 1, quota.MODEL)
                second = gemini_client.ChunkResult(varied("segundo", m), "STOP", 0, 0, 1, quota.FALLBACK_MODEL)
                result = ge.pick_better_attempt(first, first_problem, second, second_problem)
                self.assertEqual(
                    result, (first, first_problem) if winner == 1 else (second, second_problem)
                )

    def test_little_text_is_accepted_only_with_little_clear_voice(self):
        stop = "FinishReason.STOP"
        for words, finish, voice, model, accepted in [
            (60, stop, 30.0, quota.MODEL, True),
            (200, stop, 180.0, quota.MODEL, True),
            (60, stop, None, quota.MODEL, False),
            (10, stop, 30.0, quota.MODEL, False),
            (60, "MAX_TOKENS", 30.0, quota.MODEL, False),
            (60, stop, 30.0, quota.FALLBACK_MODEL, False),
            (50, stop, 700.0, quota.MODEL, False),
        ]:
            with self.subTest(words=words, voice=voice, model=model, finish=finish):
                self.assertEqual(
                    quality.sparse_is_plausible(words, finish, voice, model), accepted
                )

    def test_sparse_class_measures_before_deciding_whether_to_repeat(self):
        text = varied("voz", 60)
        for index, voice in enumerate((30.0, 700.0, None), start=1):
            with self.subTest(voice=voice):
                # Si se insiste y tampoco por mitades sale nada, queda el texto escaso.
                fake = ScriptedTranscriber(text, text, "", "")
                job, log = make_job(self, fake, key=str(index) * 24)

                def measure(audio, cancel=None, *, value=voice):
                    self.assertTrue(audio.is_file())
                    return value

                with patch.object(ge, "measure_voice_seconds", side_effect=measure):
                    self.assertEqual(job.run(), text)
                self.assertEqual(fake.calls, [1200] if voice == 30 else [1200, 1200, 600, 600])
                self.assertTrue(any("60 palabras" in line for line in log), log)
                if voice == 30:
                    self.assertTrue(any("poca voz clara" in w for w in job.stats["warnings"]))

    def test_fallback_transition_splits_before_sending_full_length_to_generic_model(self):
        a, b = varied("primera", 700), varied("segunda", 700)
        for index, prefix in enumerate(([], [""]), start=1):
            with self.subTest(on_retry=bool(prefix)):
                fake = ScriptedTranscriber(*prefix, gemini_client.NeedsSplit("respaldo"), a, b)
                job, _ = make_job(self, fake, key=str(index) * 24)
                self.assertEqual(job.run(), a + "\n\n" + b)
                self.assertEqual(fake.calls, [1200] * (1 + len(prefix)) + [600, 600])
                split = read_manifest(job.workspace)["splits"][ge.span_key(0.0, 1200.0)]
                self.assertEqual(split, {"reason": "respaldo", "halves": [[0, 600], [600, 600]]})

    def test_invented_first_attempt_does_not_discard_usable_sparse_retry(self):
        # 2000 palabras en 400 s exceden el máximo plausible. 40 son escasas.
        useful = varied("recuperada", 40)
        fake = ScriptedTranscriber(varied("inventada", 2000), useful)
        job, _ = make_job(self, fake, analysis=(400.0, [], []))
        with patch.object(ge, "measure_voice_seconds", return_value=400):
            self.assertEqual(job.run(), useful)
        self.assertEqual(fake.calls, [400, 400])
        self.assertTrue(any("poco texto" in line for line in job.stats["warnings"]))

    @unittest.skipUnless(shutil.which("ffmpeg"), "requiere FFmpeg")
    def test_voice_band_distinguishes_tone_from_soft_brown_noise(self):
        def measure(name, source):
            target = self.root / (name + ".wav")
            subprocess.run(
                [
                    shutil.which("ffmpeg"),
                    "-hide_banner",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    source,
                    "-t",
                    "3",
                    str(target),
                ],
                check=True,
                timeout=15,
                capture_output=True,
            )
            seconds = ge.measure_voice_seconds(target)
            self.assertIsNotNone(seconds)
            return seconds

        tone = measure("tono", "sine=frequency=1000:sample_rate=16000,volume=4")
        noise = measure("ruido", "anoisesrc=color=brown:amplitude=0.001:sample_rate=16000:seed=7")
        self.assertGreater(tone, noise)
