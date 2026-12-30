"""Edición Gemini: motor de transcripción, escalera de modelos, cuota, reanudación,
flujo completo e importación desde la edición clásica. Sin red: cliente simulado."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_hardening as base

from zoom2txt import edition_import
from zoom2txt.core import pipeline
from zoom2txt.google_errors import classify_error
from zoom2txt.storage import StateStore, digest
from zoom2txt.transcription import audio, gemini_client, quality, quota, vocabulary
from zoom2txt.transcription import gemini_engine as ge
from zoom2txt.workflow import DailyLimitReached

SILENCE_LOG = """
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clase.mp4':
  Duration: 01:52:00.50, start: 0.000000, bitrate: 200 kb/s
[silencedetect @ 0x1] silence_start: 12.5
[silencedetect @ 0x1] silence_end: 14.0 | silence_duration: 1.5
[silencedetect @ 0x1] silence_start: 880.0
[silencedetect @ 0x1] silence_end: 884.0 | silence_duration: 4.0
[silencedetect @ 0x1] silence_start: 905.0
[silencedetect @ 0x1] silence_end: 906.0 | silence_duration: 1.0
[silencedetect @ 0x1] silence_start: 6700
"""


def varied(tag: str, n: int = 1500) -> str:
    """Texto sin repeticiones: el detector de bucles no lo confunde."""
    return " ".join(f"{tag}{i}" for i in range(n))


class APIError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(f"{code} {message}")
        self.code = code
        self.details = details


def per_minute():
    return APIError(429, "RESOURCE_EXHAUSTED", {"error": {"details": [
        {"violations": [{"quotaId": "GenerateContentInputTokensPerModelPerMinute-FreeTier"}]},
        {"retryDelay": "41s"}]}})


def per_day():
    return APIError(429, "RESOURCE_EXHAUSTED", {"error": {"details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue": "25"}]},
        {"retryDelay": "51887s"}]}})


def busy():
    return APIError(503, "UNAVAILABLE high demand")


def response(text, finish="STOP", transcription=True):
    part = NS(audio_transcription=NS(text=text), text=None, thought=False) if transcription else NS(
        audio_transcription=None, text=text, thought=False
    )
    return NS(
        candidates=[NS(finish_reason=finish, content=NS(parts=[part]))],
        usage_metadata=NS(prompt_token_count=22500, candidates_token_count=900),
    )


class FakeClient:
    """Simula files.* y models.generate_content con una guía por modelo."""

    def __init__(self, script=None):
        # script: {modelo: [respuesta | excepción | callable, ...]}
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls: list[str] = []
        self.uploaded = 0
        self.deleted = 0
        self.files = self
        self.models = self

    def upload(self, file, config=None):
        self.uploaded += 1
        return NS(name=f"files/{self.uploaded}", state=NS(name="ACTIVE"))

    def get(self, name):
        return NS(name=name, state=NS(name="ACTIVE"))

    def delete(self, name):
        self.deleted += 1

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        queue = self.script.get(model) or [response(f"texto de {model} " * 50)]
        step = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(step, Exception):
            raise step
        return step(contents) if callable(step) else step


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(round(seconds, 1))
        self.now += seconds


def transcriber(client, clock=None, **kw):
    clock = clock or Clock()
    return gemini_client.GeminiTranscriber("x", client=client, sleep=clock.sleep, clock=clock, **kw), clock


class AudioPlanTests(unittest.TestCase):
    def test_parses_duration_and_silences_including_open_tail(self):
        duration, silences = audio.parse_silences(SILENCE_LOG)
        self.assertAlmostEqual(duration, 6720.5)
        self.assertEqual(silences[:3], [(12.5, 14.0), (880.0, 884.0), (905.0, 906.0)])
        self.assertEqual(silences[-1], (6700.0, 6720.5))

    def test_cuts_snap_to_the_longest_nearby_silence_and_cover_everything(self):
        duration, silences = audio.parse_silences(SILENCE_LOG)
        pieces = audio.plan_pieces(duration, silences, 900)
        self.assertAlmostEqual(pieces[0].duration, 882.0)  # centro del silencio de 4 s
        self.assertAlmostEqual(sum(p.duration for p in pieces), duration)
        self.assertTrue(all(p.duration <= audio.CHUNK_SECONDS + audio.TAIL_ALLOWANCE + 1 for p in pieces))
        for a, b in zip(pieces, pieces[1:], strict=False):
            self.assertAlmostEqual(a.start + a.duration, b.start)
        self.assertLess(pieces[-1].speech, pieces[-1].duration)  # el silencio final no cuenta como voz

    def test_short_remainder_joins_the_last_piece(self):
        pieces = audio.plan_pieces(2 * audio.CHUNK_SECONDS + 150, [])
        self.assertEqual([round(p.duration) for p in pieces], [audio.CHUNK_SECONDS, audio.CHUNK_SECONDS + 150])
        self.assertEqual(len(audio.plan_pieces(600, [])), 1)

    def test_quality_checks(self):
        words = varied("w", 400)
        self.assertEqual(quality.assess(words, 300, "STOP"), "")
        self.assertEqual(quality.assess(words, 300, "FinishReason.MAX_TOKENS"), "bucle")
        self.assertEqual(quality.assess("", 300, "STOP"), "vacío")
        self.assertEqual(quality.assess("", 5, "STOP"), "")  # tramo en silencio
        self.assertEqual(quality.assess("hola " * 20, 900, "STOP"), "escaso")
        self.assertEqual(quality.assess(varied("x", 201), 6, "STOP", sound=21), "inventado")
        self.assertEqual(quality.assess(varied("x", 28), 48, "STOP", sound=60), "")
        self.assertEqual(quality.assess(varied("x", 2500), 850, "STOP", sound=880), "")
        loop = "y entonces el switch y entonces el switch " * 40
        self.assertTrue(quality.looks_looped(loop))
        self.assertEqual(quality.assess(loop, 120, "STOP"), "bucle")
        self.assertFalse(quality.looks_looped(words))

    def test_endless_cycles_are_cut_but_normal_repetition_is_kept(self):
        good = "Pregunta: ¿es un outlier? Profesor: sí, es un outlier. " + varied("x", 200)
        looped = "Chicos, entreguen el examen por favor. " + "¿Es un? " * 16000
        text, dropped = quality.trim_loop(looped)
        self.assertEqual(text, "Chicos, entreguen el examen por favor. ¿Es un?")
        self.assertGreater(dropped, 30000)
        long_cycle = varied("a", 50) + " " + " ".join([varied("ciclo", 40)] * 5)
        trimmed, dropped = quality.trim_loop(long_cycle)
        self.assertEqual(len(trimmed.split()), 90)
        self.assertEqual(quality.trim_loop(good), (good, 0))
        self.assertEqual(quality.trim_loop("no no no sí")[1], 0)  # repetición natural y corta

    def test_error_parsing(self):
        minute, day = classify_error(per_minute()), classify_error(per_day())
        self.assertEqual((minute.kind, minute.retry_after), ("rate_minute", 41.0))
        self.assertEqual((day.kind, day.retry_after), ("rate_day", 51887.0))
        self.assertEqual(classify_error(busy()).kind, "overloaded")

    def test_generic_output_is_cleaned(self):
        raw = "## Transcripción\n**Profesor:** Hola a todos.\n[00:12] Vamos a empezar.\n\n\n\nFin."
        self.assertEqual(quality.clean_generic_output(raw), "Hola a todos.\nVamos a empezar.\n\nFin.")


class TranscriberTests(unittest.TestCase):
    def setUp(self):
        self.audio = Path(__file__)  # cualquier archivo: el cliente es falso
        self.log: list[str] = []

    def test_transcribe_returns_text_and_always_deletes_the_upload(self):
        client = FakeClient({quota.MODEL: [response("hola clase")]})
        tr, _ = transcriber(client)
        result = tr.transcribe(self.audio, self.log.append)
        self.assertEqual((result.text, result.model), ("hola clase", quota.MODEL))
        self.assertEqual((client.uploaded, client.deleted), (1, 1))

    def test_per_minute_limit_waits_what_google_says(self):
        client = FakeClient({quota.MODEL: [per_minute(), response("ok")]})
        tr, clock = transcriber(client)
        self.assertEqual(tr.transcribe(self.audio, self.log.append).text, "ok")
        self.assertIn(43.0, clock.slept)
        self.assertEqual(tr.rate_waits, 1)

    def test_busy_model_backs_off_then_succeeds(self):
        client = FakeClient({quota.MODEL: [busy(), busy(), response("ok")]})
        tr, clock = transcriber(client)
        self.assertEqual(tr.transcribe(self.audio, self.log.append).attempts, 3)
        self.assertEqual(clock.slept[:2], [5.0, 15.0])

    def test_legacy_transcribe_model_keeps_one_minute_gap_on_retry(self):
        client = FakeClient({quota.LEGACY_TRANSCRIBE_MODEL: [busy(), busy(), response("ok")]})
        tr, clock = transcriber(client, model=quota.LEGACY_TRANSCRIBE_MODEL)
        self.assertEqual(tr.transcribe(self.audio, self.log.append).attempts, 3)
        self.assertEqual(clock.slept[0], 5.0)
        self.assertAlmostEqual(
            sum(clock.slept[:2]), gemini_client.MIN_GAP_SECONDS[quota.LEGACY_TRANSCRIBE_MODEL], places=0
        )

    def test_daily_quota_switches_to_next_best_ai_and_remembers(self):
        noted = []
        client = FakeClient(
            {
                quota.MODEL: [per_day()],
                quota.SECONDARY_TRANSCRIBE_MODEL: [response("tramo con 3.5")],
            }
        )
        tr, _ = transcriber(client, on_exhausted=lambda m, s: noted.append((m, s)))
        first = tr.transcribe(self.audio, self.log.append)
        second = tr.transcribe(self.audio, self.log.append)
        self.assertEqual(
            (first.model, second.model),
            (quota.SECONDARY_TRANSCRIBE_MODEL, quota.SECONDARY_TRANSCRIBE_MODEL),
        )
        self.assertEqual(noted, [(quota.MODEL, 51887.0)])
        self.assertEqual(client.calls.count(quota.MODEL), 1)  # no se insiste en el modelo agotado
        self.assertTrue(any("3.5 Transcribe" in line for line in self.log))

    def test_daily_quota_cascades_across_all_three_models(self):
        noted = []
        client = FakeClient(
            {
                quota.MODEL: [per_day()],
                quota.SECONDARY_TRANSCRIBE_MODEL: [per_day()],
                quota.FALLBACK_MODEL: [response("respaldo lite", transcription=False)],
            }
        )
        tr, _ = transcriber(client, on_exhausted=lambda m, s: noted.append((m, s)))
        result = tr.transcribe(self.audio, self.log.append)
        self.assertEqual(result.model, quota.FALLBACK_MODEL)
        self.assertEqual([m for m, _ in noted], [quota.MODEL, quota.SECONDARY_TRANSCRIBE_MODEL])
        self.assertTrue(any("Flash-Lite" in line for line in self.log))

    def test_without_fallback_or_quota_the_class_waits_for_tomorrow(self):
        tr, _ = transcriber(FakeClient({quota.MODEL: [per_day()]}), fallback_model=None)
        with self.assertRaises(quota.GeminiDailyQuota):
            tr.transcribe(self.audio, self.log.append)
        all_down, _ = transcriber(
            FakeClient({model: [per_day()] for model in quota.active_ladder()})
        )
        with self.assertRaises(DailyLimitReached):  # la cola lo trata como cupo diario
            all_down.transcribe(self.audio, self.log.append)
        blocked, _ = transcriber(FakeClient(), exhausted=set(quota.active_ladder()))
        with self.assertRaises(quota.GeminiDailyQuota):
            blocked.transcribe(self.audio, self.log.append)
        self.assertEqual(blocked.client.uploaded, 0)  # ni siquiera sube el audio

    def test_persistently_busy_transcribe_uses_next_best_fallback_for_that_piece(self):
        client = FakeClient(
            {
                quota.MODEL: [busy()],
                quota.SECONDARY_TRANSCRIBE_MODEL: [response("respaldo 3.5")],
            }
        )
        tr, _ = transcriber(client)
        result = tr.transcribe(self.audio, self.log.append)
        self.assertEqual(result.model, quota.SECONDARY_TRANSCRIBE_MODEL)
        self.assertEqual(client.calls.count(quota.MODEL), len(gemini_client.RETRY_SECONDS) + 1)

    def test_bad_key_is_fatal_and_not_retried(self):
        client = FakeClient({quota.MODEL: [APIError(400, "API key not valid. Please pass a valid API key.")]})
        tr, _ = transcriber(client)
        with self.assertRaises(gemini_client.GeminiAuthError):
            tr.transcribe(self.audio, self.log.append)
        self.assertEqual(client.calls, [quota.MODEL])
        with self.assertRaises(gemini_client.GeminiAuthError):
            gemini_client.GeminiTranscriber("")

    def test_looping_answer_is_trimmed_before_anyone_sees_it(self):
        client = FakeClient({quota.FALLBACK_MODEL: [response("Hola. " + "¿Es un? " * 500, transcription=False)]})
        tr, _ = transcriber(client, exhausted={quota.MODEL, quota.SECONDARY_TRANSCRIBE_MODEL})
        result = tr.transcribe(self.audio, self.log.append, seconds=900)
        self.assertEqual(result.text, "Hola. ¿Es un?")
        self.assertIn("LOOP_TRIMMED", result.finish)
        self.assertEqual(quality.assess(result.text, 300, result.finish), "bucle")

    def test_output_limit_follows_piece_length(self):
        seen = []
        client = FakeClient()
        original = client.generate_content

        def spy(model, contents, config):
            seen.append(config.max_output_tokens)
            return original(model=model, contents=contents, config=config)

        client.generate_content = spy
        tr, _ = transcriber(client)
        tr.transcribe(self.audio, self.log.append, seconds=900)
        tr.transcribe(self.audio, self.log.append, seconds=60)
        self.assertEqual(seen, [15 * gemini_client.OUTPUT_TOKENS_PER_MINUTE, 4096])

    def test_requests_to_transcribe_are_spaced_by_model_gap(self):
        client = FakeClient()
        tr, clock = transcriber(client)
        tr.transcribe(self.audio, self.log.append)
        clock.now += 1
        tr.transcribe(self.audio, self.log.append)
        self.assertAlmostEqual(clock.slept[-1], gemini_client.MIN_GAP_SECONDS[quota.MODEL] - 1, places=0)

    def test_vocabulary_echo_is_stripped_and_retried_without_vocabulary(self):
        vocab = ["CNN", "RNN", "LSTM", "softmax", "ReLU", "dropout"]
        seen_vocabs: list[object] = []
        client = FakeClient(
            {
                quota.MODEL: [
                    response("CNN RNN LSTM softmax ReLU dropout Está. Pero chicos"),
                    response("Está todo listo, chicos. Empecemos con el modelo."),
                ]
            }
        )
        original = client.generate_content

        def spy(model, contents, config):
            seen_vocabs.append(config.audio_transcription_config.custom_vocabulary)
            return original(model=model, contents=contents, config=config)

        client.generate_content = spy
        tr, _ = transcriber(client, vocabulary=vocab)
        result = tr.transcribe(self.audio, self.log.append)
        self.assertEqual(seen_vocabs, [vocab, None])
        self.assertEqual(result.text, "Está todo listo, chicos. Empecemos con el modelo.")
        self.assertEqual(result.attempts, 2)
        self.assertTrue(any("vocabulario" in line.lower() for line in self.log))

    def test_strip_vocabulary_echo_ignores_normal_speech(self):
        vocab = ["CNN", "RNN", "LSTM", "softmax", "ReLU"]
        normal = "Hoy vamos a comparar CNN y RNN en visión computacional."
        self.assertEqual(quality.strip_vocabulary_echo(normal, vocab), (normal, False))
        echoed = "CNN RNN LSTM softmax ReLU. Bueno chicos, empecemos."
        self.assertEqual(quality.strip_vocabulary_echo(echoed, vocab), ("Bueno chicos, empecemos.", True))
        only_echo = "CNN RNN LSTM softmax ReLU"
        self.assertEqual(quality.strip_vocabulary_echo(only_echo, vocab), ("", True))

    def test_transcribe_request_uses_language_mode_and_vocabulary(self):
        seen = {}

        def capture(contents):
            return response("ok")

        client = FakeClient({quota.MODEL: [capture]})
        original = client.generate_content

        def spy(model, contents, config):
            seen["config"] = config
            return original(model=model, contents=contents, config=config)

        client.generate_content = spy
        tr, _ = transcriber(client, vocabulary=["regresión logística", "overfitting"])
        tr.transcribe(self.audio, self.log.append)
        audio_config = seen["config"].audio_transcription_config
        self.assertEqual(audio_config.language_codes, ["es-419"])
        self.assertEqual(audio_config.custom_vocabulary, ["regresión logística", "overfitting"])
        self.assertEqual(str(audio_config.mode).split(".")[-1], "VERBATIM")


class FakeTranscriber:
    """Devuelve textos programados por llamada; registra cada tramo pedido."""

    def __init__(self, outputs=None, default_words=1500, fail_after=None):
        self.outputs = list(outputs or [])
        self.default_words = default_words
        self.fail_after = fail_after
        self.calls = 0
        self.rate_waits = 0

    def max_seconds(self):
        return gemini_client.MODEL_MAX_SECONDS[quota.MODEL]

    def transcribe(self, audio, log, cancel=None, seconds=None):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise quota.GeminiDailyQuota(quota.QUOTA_MESSAGE)
        text = self.outputs.pop(0) if self.outputs else " ".join(
            f"palabra{self.calls}_{i}" for i in range(self.default_words)
        )
        finish = "MAX_TOKENS" if text == "BUCLE" else "STOP"
        return gemini_client.ChunkResult("" if text == "BUCLE" else text, finish, 1, 1, 1, quota.MODEL)


class ClassTranscriptionTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def make_job(self, fake, duration=3 * 900 + 60, cancel=None):
        media = self.root / "clase.mp4"
        media.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 100)
        patches = [
            patch.object(ge, "analyze_audio", return_value=(duration, [])),
            patch.object(ge, "cut_audio", side_effect=lambda m, s, d, t, c=None: (t.write_bytes(b"a"), t)[1]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        log: list[str] = []
        job = ge.ClassTranscription(media, self.root / "work", fake, log.append, cancel, source_id="v1", chunk_seconds=900)
        return job, log

    def test_joins_pieces_in_order_and_cleans_audio(self):
        fake = FakeTranscriber([varied("uno"), varied("dos"), varied("tres")])
        job, log = self.make_job(fake)
        text = job.run()
        self.assertEqual([t.split()[0] for t in text.split("\n\n")], ["uno0", "dos0", "tres0"])
        self.assertFalse(list((self.root / "work").glob("*.m4a")))
        self.assertEqual(job.stats["pieces"], 3)

    def test_resume_never_repeats_finished_pieces(self):
        fake = FakeTranscriber(fail_after=1)
        job, _ = self.make_job(fake)
        with self.assertRaises(quota.GeminiDailyQuota):
            job.run()
        self.assertTrue(job.has_progress())
        again = FakeTranscriber()
        job2 = ge.ClassTranscription(job.media, job.workspace, again, lambda _t: None, source_id="v1", chunk_seconds=900)
        text = job2.run()
        self.assertEqual(again.calls, 2)  # solo los dos tramos que faltaban
        self.assertEqual(len(text.split("\n\n")), 3)

    def test_a_different_video_invalidates_saved_pieces(self):
        job, _ = self.make_job(FakeTranscriber())
        job.run()
        other = FakeTranscriber()
        ge.ClassTranscription(
            job.media, job.workspace, other, lambda _t: None, source_id="v2", chunk_seconds=900
        ).run()
        self.assertEqual(other.calls, 3)

    def test_empty_piece_is_retried_then_split_in_halves(self):
        fake = FakeTranscriber(["", "", varied("mitadA", 800), varied("mitadB", 800), varied("b"), varied("c")])
        job, log = self.make_job(fake)
        text = job.run()
        self.assertEqual(job.stats["splits"], 1)
        self.assertIn("mitadA0 ", text)
        self.assertIn("mitadB0 ", text)
        self.assertEqual(fake.calls, 6)
        self.assertTrue(any("se divide en dos mitades" in line for line in log))

    def test_looping_piece_that_cannot_be_split_is_kept_with_a_warning(self):
        fake = FakeTranscriber(["BUCLE", "BUCLE"])
        job, log = self.make_job(fake, duration=400)
        job.run()
        self.assertTrue(job.stats["warnings"])
        self.assertTrue(any(line.startswith("[!] Revisa") for line in log))

    def test_silent_pieces_are_not_sent_to_gemini(self):
        fake = FakeTranscriber()
        media = self.root / "clase.mp4"
        media.write_bytes(b"x")
        silences = [(900.0, 1800.0)]  # el segundo tramo es silencio completo
        with (
            patch.object(ge, "analyze_audio", return_value=(2760.0, silences)),
            patch.object(ge, "cut_audio", side_effect=lambda m, s, d, t, c=None: (t.write_bytes(b"a"), t)[1]),
        ):
            job = ge.ClassTranscription(media, self.root / "work", fake, lambda _t: None, source_id="s", chunk_seconds=900)
            text = job.run()
        self.assertEqual(fake.calls, 2)
        self.assertEqual(job.stats["silent_pieces"], 1)
        self.assertEqual(len([t for t in text.split("\n\n") if t]), 2)

    def test_text_invented_over_silence_is_dropped(self):
        media = self.root / "clase.mp4"
        media.write_bytes(b"x")
        # Segundo tramo: 15 min con solo 12 s de sonido real (como el examen de la prueba real).
        quiet = [(900.0, 1794.0)]
        invented = "La energía libre de Helmholtz " + varied("termo", 200)
        fake = FakeTranscriber([varied("a"), invented, invented, varied("c")])
        with (
            patch.object(ge, "analyze_audio", return_value=(2760.0, quiet, quiet)),
            patch.object(ge, "cut_audio", side_effect=lambda m, s, d, t, c=None: (t.write_bytes(b"a"), t)[1]),
        ):
            log = []
            job = ge.ClassTranscription(media, self.root / "work", fake, log.append, source_id="i", chunk_seconds=900)
            text = job.run()
        self.assertNotIn("Helmholtz", text)
        self.assertEqual(fake.calls, 4)  # se reintentó una vez antes de descartar
        self.assertTrue(any("no corresponde al audio" in w for w in job.stats["warnings"]))

    def test_pieces_without_any_sound_are_skipped_even_with_noise_at_minus_35(self):
        media = self.root / "clase.mp4"
        media.write_bytes(b"x")
        fake = FakeTranscriber()
        with (
            patch.object(ge, "analyze_audio", return_value=(2760.0, [], [(900.0, 1798.0)])),
            patch.object(ge, "cut_audio", side_effect=lambda m, s, d, t, c=None: (t.write_bytes(b"a"), t)[1]),
        ):
            job = ge.ClassTranscription(media, self.root / "work", fake, lambda _t: None, source_id="q", chunk_seconds=900)
            job.run()
        self.assertEqual(fake.calls, 2)

    def test_pause_returns_none_and_keeps_progress(self):
        cancel = threading.Event()
        fake = FakeTranscriber()
        original = fake.transcribe

        def pause_after_first(audio, log, c=None, seconds=None):
            result = original(audio, log, c)
            cancel.set()
            return result

        fake.transcribe = pause_after_first
        job, _ = self.make_job(fake, cancel=cancel)
        self.assertIsNone(job.run())
        self.assertEqual(len(json.loads(job.manifest_path.read_text(encoding="utf-8"))["done"]), 1)

    def test_writes_the_usual_txt_and_keeps_the_previous_version(self):
        media = self.root / "clase.mp4"
        media.write_bytes(b"x" * 10)
        target_dir = self.root / "txt" / "ns"
        target_dir.mkdir(parents=True)
        (target_dir / "Clase_Semana01_Para_NotebookLM.txt").write_text("versión anterior", encoding="utf-8")
        with (
            patch.object(ge, "analyze_audio", return_value=(600, [])),
            patch.object(ge, "cut_audio", side_effect=lambda m, s, d, t, c=None: (t.write_bytes(b"a"), t)[1]),
        ):
            path, stats = ge.transcribir_con_gemini(
                media, "Clase_Semana01", target_dir, self.root / "work", "k",
                lambda _t: None, transcriber=FakeTranscriber(["Hola, clase. " + varied("p", 598)]),
            )
        self.assertEqual(path.name, "Clase_Semana01_Para_NotebookLM.txt")
        self.assertTrue(path.read_text(encoding="utf-8").startswith("Hola, clase."))
        self.assertEqual(path.with_name(path.name + ".previous").read_text(encoding="utf-8"), "versión anterior")
        self.assertFalse((self.root / "work").exists())  # caché borrada al terminar
        self.assertEqual(stats["words"], 600)


class QuotaMemoryTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_exhausted_models_expire_when_google_renews(self):
        store = StateStore(self.s)
        quota.remember_exhausted(store, quota.MODEL, 3600, now=1000)
        self.assertEqual(quota.exhausted_models(store, now=2000), {quota.MODEL})
        self.assertEqual(quota.exhausted_models(store, now=5000), set())
        self.assertTrue(quota.quota_available(store))
        for model in quota.active_ladder():
            quota.remember_exhausted(store, model, 3600)
        self.assertFalse(quota.quota_available(store))
        self.assertGreater(quota.quota_resume_time(store), 0)


class PipelineTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def run_pipe(self, key="a" * 24, **kw):
        stages: list[int] = []
        log: list[str] = []
        result = pipeline.run_pipeline(
            "https://campus.zoom.us/rec/play/x", "", "Curso_Semana01_2026-04-01", self.s,
            log.append, stages.append, threading.Event(), job_key=key, **kw,
        )
        return result, stages, log

    def fake_download(self, *args, **kwargs):
        target = Path(args[3]) / "clase.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00\x00\x00\x18ftypmp42video")
        return target

    def fake_transcribe(self, media, name, folder, workspace, key, log, cancel=None, **kw):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}_Para_NotebookLM.txt"
        path.write_text("Texto de Gemini.\n", encoding="utf-8")
        return path, {"pieces": 1, "words": 3, "models": {quota.MODEL: 1}, "warnings": []}

    def test_downloads_transcribes_and_completes_without_youtube(self):
        with (
            patch.object(pipeline, "load_gemini_api_key", return_value="AIzaFAKE"),
            patch.object(pipeline, "descargar_zoom", side_effect=self.fake_download) as download,
            patch.object(pipeline, "transcribir_con_gemini", side_effect=self.fake_transcribe),
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
        ):
            (txt, video_id), stages, _ = self.run_pipe()
        self.assertIsNone(video_id)
        self.assertEqual(stages, [0, 1, 3])
        job = StateStore(self.s).get("job", "a" * 24)
        self.assertEqual((job["status"], job["engine"]), ("done", "gemini"))
        self.assertEqual(job["txt_hash"], digest(txt))
        download.assert_called_once()

    def test_missing_key_stops_before_downloading(self):
        with (
            patch.object(pipeline, "load_gemini_api_key", return_value=""),
            patch.object(pipeline, "descargar_zoom") as download,
        ):
            with self.assertRaises(gemini_client.GeminiAuthError):
                self.run_pipe()
        download.assert_not_called()

    def test_exhausted_quota_stops_before_downloading_and_keeps_the_slot(self):
        store = StateStore(self.s)
        for model in quota.active_ladder():
            quota.remember_exhausted(store, model, 3600)
        with (
            patch.object(pipeline, "load_gemini_api_key", return_value="AIzaFAKE"),
            patch.object(pipeline, "descargar_zoom") as download,
        ):
            with self.assertRaisesRegex(quota.GeminiDailyQuota, "cuota gratuita diaria"):
                self.run_pipe()
        download.assert_not_called()
        from zoom2txt.workflow import WorkLedger

        self.assertEqual(WorkLedger(self.s).daily()["used"], 0)

    def test_verified_txt_is_not_transcribed_again(self):
        with (
            patch.object(pipeline, "load_gemini_api_key", return_value="AIzaFAKE"),
            patch.object(pipeline, "descargar_zoom", side_effect=self.fake_download),
            patch.object(pipeline, "transcribir_con_gemini", side_effect=self.fake_transcribe) as tr,
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
        ):
            self.run_pipe()
            self.run_pipe()
        self.assertEqual(tr.call_count, 1)

    def test_pause_during_transcription_keeps_job_resumable(self):
        with (
            patch.object(pipeline, "load_gemini_api_key", return_value="AIzaFAKE"),
            patch.object(pipeline, "descargar_zoom", side_effect=self.fake_download),
            patch.object(pipeline, "transcribir_con_gemini", return_value=(None, {})),
        ):
            (txt, _), _, _ = self.run_pipe()
        self.assertIsNone(txt)
        self.assertEqual(StateStore(self.s).get("job", "a" * 24)["status"], "transcribing")

    def test_queue_stops_the_batch_when_the_quota_is_gone(self):
        from zoom2txt.gui import workers

        items = [
            {"course_id": "c", "meeting_id": f"m{n}", "name": f"Clase{n}", "job_key": f"{n}" * 24}
            for n in range(1, 4)
        ]
        calls = []

        def fake_pipeline(*args, **kwargs):
            calls.append(kwargs["job_key"])
            raise quota.GeminiDailyQuota(quota.QUOTA_MESSAGE)

        worker = workers.QueueWorker(items, "", self.s)
        logs = []
        worker.log.connect(logs.append)
        with patch.object(workers, "run_pipeline", side_effect=fake_pipeline):
            worker.run()
        self.assertEqual(calls, ["1" * 24])  # no intenta (ni descarga) las demás
        self.assertTrue(any("cuota gratuita diaria" in line for line in logs))

    def test_no_remote_cleanup_exists(self):
        self.assertIsNone(pipeline.retry_pending_cleanup(self.s, print, threading.Event()))


class ImportTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_first_start_clones_classic_data_without_youtube(self):
        classic = self.root / "classic"
        target = self.root / "gemini"
        (classic / "jobs" / "ns").mkdir(parents=True)
        (classic / "jobs" / "ns" / "k1.json").write_text("{}", encoding="utf-8")
        for name in ("bb_cookies.json", "gemini_key.json", "processed.json", "token.json", "client_secrets.json"):
            (classic / name).write_text("{}", encoding="utf-8")
        (classic / "settings.json").write_text(json.dumps({
            "zoom_user": "u", "videos_dir": "D:/videos-clasicos", "transcripts_dir": "C:/txt",
            "auto_delete_youtube": True, "youtube_private": False}), encoding="utf-8")
        db = sqlite3.connect(classic / "state.sqlite3")
        db.execute("CREATE TABLE records(namespace TEXT, kind TEXT, id TEXT, payload TEXT, updated REAL)")
        rows = [
            ("ns", "job", "waiting", {"status": "waiting_captions", "video": "v.mp4", "cleanup_pending": True}),
            ("ns", "job", "done", {"status": "done", "txt": "a.txt"}),
            ("ns", "daily_admissions", "2026-11-17", {"jobs": ["x"]}),
        ]
        db.executemany("INSERT INTO records VALUES(?,?,?,?,0)", [(a, b, c, json.dumps(d)) for a, b, c, d in rows])
        db.commit()
        db.close()

        summary = edition_import.import_classic_data(classic, target)
        self.assertEqual(summary["jobs"], 2)
        self.assertTrue((target / "bb_cookies.json").is_file())
        self.assertTrue((target / "jobs" / "ns" / "k1.json").is_file())
        self.assertFalse((target / "token.json").exists())
        self.assertFalse((target / "client_secrets.json").exists())
        settings = json.loads((target / "settings.json").read_text(encoding="utf-8"))
        self.assertNotEqual(settings["videos_dir"], "D:/videos-clasicos")
        self.assertEqual(settings["transcripts_dir"], "C:/txt")
        self.assertNotIn("auto_delete_youtube", settings)
        copy = sqlite3.connect(target / "state.sqlite3")
        jobs = {k: json.loads(p) for k, p in copy.execute("SELECT id, payload FROM records WHERE kind='job'")}
        kinds = [r[0] for r in copy.execute("SELECT kind FROM records")]
        copy.close()
        self.assertEqual(jobs["waiting"]["status"], "downloaded")
        self.assertFalse(jobs["waiting"]["cleanup_pending"])
        self.assertEqual(jobs["done"]["status"], "done")
        self.assertNotIn("daily_admissions", kinds)
        # Solo una vez.
        self.assertIsNone(edition_import.import_classic_data(classic, target))

    def test_never_imports_without_classic_settings(self):
        self.assertIsNone(edition_import.import_classic_data(self.root / "no-existe", self.root / "g"))


class Version32Tests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_vocabulary_comes_from_course_material_not_spanish_words(self):
        slides = [
            "Regularización: Lasso (L1) y Ridge (L2). El lasso evita el overfitting.",
            "Outliers con IQR: Q1 y Q3. Métrica RMSE. Para entender y aprender, leer el material.",
            "Lasso y ridge en Python con scikit. IQR otra vez. RMSE otra vez. overfitting y outlier.",
        ]
        vocab = vocabulary.extract_vocabulary(slides)
        for term in ("lasso", "ridge", "overfitting", "IQR", "RMSE"):
            self.assertIn(term, vocab)
        for spanish in ("entender", "aprender", "leer", "material", "DE", "Y"):
            self.assertNotIn(spanish, vocab)

    def test_course_vocabulary_reads_only_materials(self):
        store = StateStore(self.s)
        with store.connect() as db:
            db.execute(
                "INSERT INTO knowledge_sources(namespace, course_id, course_name, source_type, title, file_path, "
                "file_hash, is_active, created_at) VALUES('', 'c1', 'ML', 'pdf', 'Slides', 'a.pdf', 'h', 1, 'now')"
            )
            db.execute(
                "INSERT INTO knowledge_sources(namespace, course_id, course_name, source_type, title, file_path, "
                "file_hash, is_active, created_at) VALUES('', 'c1', 'ML', 'transcript', 'Clase', 'b.txt', 'h', 1, 'now')"
            )
            db.execute("INSERT INTO knowledge_chunks(source_id, course_id, chunk_index, content) "
                       "VALUES(1, 'c1', 0, 'lasso ridge lasso ridge IQR IQR')")
            db.execute("INSERT INTO knowledge_chunks(source_id, course_id, chunk_index, content) "
                       "VALUES(2, 'c1', 0, 'lazo lazo kakaw kakaw')")
            db.commit()
        vocab = vocabulary.course_vocabulary(store, "c1")
        self.assertEqual(set(vocab), {"lasso", "ridge", "IQR"})
        self.assertEqual(vocabulary.course_vocabulary(store, ""), [])
        self.assertEqual(vocabulary.course_vocabulary(store, "otro"), [])

    def test_fallback_model_never_gets_more_than_15_minutes(self):
        media = self.root / "clase.mp4"
        media.write_bytes(b"x")
        lengths = []

        def cut(m, start, duration, target, c=None):
            lengths.append(round(duration))
            target.write_bytes(b"a")
            return target

        class Lite(FakeTranscriber):
            def max_seconds(self):
                return gemini_client.GENERIC_MAX_SECONDS

        with (
            patch.object(ge, "analyze_audio", return_value=(2 * 1200.0, [], [])),
            patch.object(ge, "cut_audio", side_effect=cut),
        ):
            job = ge.ClassTranscription(
                media,
                self.root / "work",
                Lite(default_words=1200),
                lambda _t: None,
                source_id="g",
                chunk_seconds=1200,
            )
            job.run()
        self.assertEqual(lengths, [600, 600, 600, 600])  # dos tramos de 20 min → cuatro de 10

    def test_an_old_45_minute_plan_is_split_for_the_generic_model(self):
        media = self.root / "clase.mp4"
        media.write_bytes(b"x")
        lengths = []

        def cut(m, start, duration, target, c=None):
            lengths.append(round(duration))
            target.write_bytes(b"a")
            return target

        class Lite(FakeTranscriber):
            def max_seconds(self):
                return gemini_client.GENERIC_MAX_SECONDS

        with (
            patch.object(ge, "analyze_audio", return_value=(2700.0, [], [])),
            patch.object(ge, "cut_audio", side_effect=cut),
        ):
            job = ge.ClassTranscription(
                media,
                self.root / "work",
                Lite(default_words=1200),
                lambda _t: None,
                source_id="g45",
                chunk_seconds=2700,
            )
            job.run()
        self.assertEqual(lengths, [675, 675, 675, 675])  # 45 min → 4 × 11.25 min (≤15 min)
        self.assertTrue(all(length <= gemini_client.GENERIC_MAX_SECONDS for length in lengths))

    def test_pieces_of_20_minutes_fit_both_transcription_models(self):
        self.assertEqual(quota.MODEL, "gemini-transcribe-1")
        self.assertEqual(quota.MODEL_LABELS[quota.MODEL], "Gemini Transcribe 1")
        self.assertEqual(quota.MODEL_LABELS[quota.LEGACY_TRANSCRIBE_MODEL], "Gemini 3.5 Transcribe")
        longest = audio.CHUNK_SECONDS + audio.TAIL_ALLOWANCE
        self.assertTrue(all(longest <= m for m in gemini_client.MODEL_MAX_SECONDS.values()))
        pieces = audio.plan_pieces(112 * 60, [])
        self.assertEqual(len(pieces), 6)  # 6 pedidos por clase de ~2 h (hay 300 al día)
        self.assertTrue(all(p.duration <= audio.CHUNK_SECONDS + audio.TAIL_ALLOWANCE for p in pieces))

    def test_an_old_45_minute_plan_is_split_for_the_transcription_models(self):
        media = self.root / "clase.mp4"
        media.write_bytes(b"x")
        lengths = []

        def cut(m, start, duration, target, c=None):
            lengths.append(round(duration))
            target.write_bytes(b"a")
            return target

        class Secondary(FakeTranscriber):
            def max_seconds(self):
                return gemini_client.MODEL_MAX_SECONDS[quota.SECONDARY_TRANSCRIBE_MODEL]

        with (
            patch.object(ge, "analyze_audio", return_value=(2700.0, [], [])),
            patch.object(ge, "cut_audio", side_effect=cut),
        ):
            job = ge.ClassTranscription(
                media,
                self.root / "work",
                Secondary(default_words=1500),
                lambda _t: None,
                source_id="g35",
                chunk_seconds=2700,
            )
            job.run()
        self.assertEqual(lengths, [1350, 1350])  # 45 min → 2 × 22.5 min (≤23 min)
        self.assertTrue(all(length <= gemini_client.MODEL_MAX_SECONDS[quota.LEGACY_TRANSCRIBE_MODEL] for length in lengths))

    def test_thinking_level_depends_on_the_model(self):
        levels = {}
        client = FakeClient()
        original = client.generate_content

        def spy(model, contents, config):
            levels[model] = str(config.thinking_config.thinking_level).split(".")[-1]
            return original(model=model, contents=contents, config=config)

        client.generate_content = spy
        for model in (quota.FALLBACK_MODEL, "gemini-3.8-flash"):
            tr, _ = transcriber(
                client,
                exhausted={quota.MODEL, quota.SECONDARY_TRANSCRIBE_MODEL},
                fallback_model=model,
            )
            tr.transcribe(Path(__file__), lambda _t: None, seconds=900)
        self.assertEqual(levels, {quota.FALLBACK_MODEL: "MINIMAL", "gemini-3.8-flash": "LOW"})


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg no está instalado en este equipo")
class RealFfmpegTests(unittest.TestCase):
    def test_detects_silence_and_cuts_audio_without_reencoding(self):
        with base.tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            sample = folder / "voz.m4a"
            subprocess.run(  # noqa: S603
                [shutil.which("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                 "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=5", "-f", "lavfi", "-i",
                 "sine=frequency=330:duration=20", "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1",
                 "-c:a", "aac", str(sample)],
                check=True,
            )
            duration, silences, quiet = ge.analyze_audio(sample)
            self.assertLessEqual(len(quiet), len(silences) + 1)
            self.assertAlmostEqual(duration, 45, delta=0.6)
            self.assertTrue(any(19 <= a <= 21 and 24 <= b <= 26 for a, b in silences), silences)
            piece = ge.cut_audio(sample, 10, 20, folder / "tramo.m4a")
            self.assertGreater(piece.stat().st_size, 1000)
            self.assertAlmostEqual(ge.analyze_audio(piece)[0], 20, delta=0.6)


if __name__ == "__main__":
    unittest.main()
