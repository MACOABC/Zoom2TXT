"""Tiempos por palabra, huecos reparados, turnos y respaldo del motor de transcripción.

La forma de las respuestas (partes, ``words`` con ``start_offset`` «4.160s») se copió de
pedidos reales a Gemini Transcribe 1 hechos el 30-dic-2026 con audio sintético."""

from __future__ import annotations

import json
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import test_hardening as base
from cache_fixtures import ScriptedTranscriber, make_job, read_manifest
from test_gemini_engine import (
    APIError,
    FakeClient,
    busy,
    per_day,
    response,
    transcriber,
    varied,
)

from zoom2txt import background
from zoom2txt.google_errors import classify_error
from zoom2txt.transcription import audio, gemini_client, quality, quota, timing
from zoom2txt.transcription import gemini_engine as ge
from zoom2txt.transcription.timing import Word


def talk(start: float, end: float, tag: str = "p", every: float = 0.5) -> list[Word]:
    """Una palabra cada medio segundo; cada diez termina una frase."""
    words = []
    count = int((end - start) / every)
    for i in range(count):
        dot = "." if i % 10 == 9 or i == count - 1 else ""
        at = start + i * every
        words.append(Word(at, at + 0.4, f"{tag}{i}{dot}"))
    return words


def timed(words: list[Word], finish: str = "FinishReason.STOP", model: str = quota.MODEL):
    return gemini_client.ChunkResult(
        timing.plain_text(words), finish, 1, 1, 1, model, list(words) or None
    )


def timed_response(words: list[Word], text: str | None = None):
    items = [NS(word=w.text, start_offset=f"{w.start:.3f}s", end_offset=f"{w.end:.3f}s") for w in words]
    part = NS(
        audio_transcription=NS(text=timing.plain_text(words) if text is None else text, words=items),
        text=None,
        thought=False,
    )
    return NS(
        candidates=[NS(finish_reason="STOP", content=NS(parts=[part]))],
        usage_metadata=NS(prompt_token_count=1, candidates_token_count=1),
    )


class TimingTests(unittest.TestCase):
    def test_reads_words_and_distrusts_incomplete_lists(self):
        words = talk(0, 20)
        part = timed_response(words).candidates[0].content.parts[0].audio_transcription
        self.assertEqual(timing.read_words([part, part])[: len(words)], words)
        part.text += " " + varied("sin_tiempo", 30)
        self.assertIsNone(timing.read_words([part]))
        self.assertIsNone(timing.read_words([NS(text="hola a todos", words=None)]))

    def test_gap_needs_time_and_voice(self):
        words = [*talk(0, 60), *talk(120, 180)]
        self.assertEqual(timing.find_gaps(words, 0, 180, []), [(59.9, 120)])
        self.assertEqual(timing.find_gaps(words, 0, 180, [(60, 119)]), [])  # era silencio
        self.assertEqual(timing.find_gaps(talk(0, 60), 0, 180, []), [(59.9, 180)])  # al final
        self.assertEqual(timing.find_gaps(talk(30, 60), 0, 60, []), [(0, 30)])  # al inicio
        self.assertEqual(timing.find_gaps(talk(15, 60), 0, 60, []), [])

    def test_a_word_without_its_time_goes_after_the_previous_one(self):
        words = talk(0, 20)
        part = timed_response(words).candidates[0].content.parts[0].audio_transcription
        part.words[7].start_offset = part.words[7].end_offset = None
        part.words[9].start_offset = part.words[9].end_offset = "nan"
        read = timing.read_words([part])
        self.assertEqual(read[7], Word(words[6].end, words[6].end, words[7].text))
        self.assertEqual(read[9].start, words[8].end)
        self.assertEqual(read[10:], words[10:])

    def test_one_misplaced_word_does_not_move_the_others(self):
        words = talk(0, 60)
        for absurd in (5000.0, -40.0, 3.0):
            with self.subTest(start=absurd):
                moved = [*words[:50], Word(absurd, absurd + 0.4, words[50].text), *words[51:]]
                tidied = timing.tidy(moved, 60)
                self.assertEqual(tidied[50].start, words[49].end)
                self.assertEqual(tidied[:50] + tidied[51:], words[:50] + words[51:])

    def test_scrambled_times_are_not_trusted(self):
        words = talk(0, 60)
        mixed = [*words[60:], *words[:60]]
        self.assertIsNone(timing.tidy(mixed, 60))
        self.assertIsNone(timing.tidy(timing.shift(words, 100), 60))  # fuera del audio

    def test_an_endless_word_does_not_hide_a_gap(self):
        words = [*talk(0, 60)[:-1], Word(59.5, 1200.0, "fin.")]
        tidied = timing.tidy(words, 1200)
        self.assertEqual(timing.find_gaps(tidied, 0, 1200, []), [(69.5, 1200)])

    def test_words_over_absolute_silence_are_dropped(self):
        words = [*talk(1, 5, "eco"), *talk(12, 20)]
        kept = timing.drop_silent_words(words, [(0, 10)])
        self.assertEqual(kept, talk(12, 20))
        self.assertEqual(timing.drop_silent_words(words, [(4.2, 4.9)]), words)  # pausa normal

    def test_paragraphs_carry_their_exact_minute(self):
        words = talk(3500, 3800)
        text = timing.render(words)
        blocks = text.split("\n\n")
        self.assertTrue(blocks[0].startswith("[0:58] p0 "), blocks[0][:30])
        self.assertTrue(any(b.startswith("[1:0") for b in blocks))
        self.assertTrue(all(b.endswith(".") for b in blocks))
        self.assertEqual(timing.MARK.sub("", text).split(), [w.text for w in words])
        self.assertNotIn("[", timing.render(words, marks=False))
        self.assertEqual(timing.spoken_words(text), len(words))

    def test_a_long_pause_starts_a_paragraph_but_a_comma_does_not(self):
        words = [*talk(0, 20), *talk(26, 46)]
        self.assertEqual(len(timing.paragraphs(words)), 2)
        words[39] = Word(19.5, 19.9, "coma,")
        self.assertEqual(len(timing.paragraphs(words)), 1)

    def test_subtitles_are_short_ordered_and_complete(self):
        words = talk(0, 60)
        srt = timing.to_srt(words)
        blocks = srt.strip().split("\n\n")
        self.assertTrue(blocks[0].startswith("1\n00:00:00,000 --> "))
        spoken = " ".join(" ".join(b.split("\n")[2:]) for b in blocks)
        self.assertEqual(spoken.split(), [w.text for w in words])
        ends = [b.split("\n")[1].split(" --> ") for b in blocks]
        self.assertTrue(all(a < b for a, b in ends))
        self.assertTrue(all(x[1] <= y[0] for x, y in zip(ends, ends[1:], strict=False)))


class QualityTests(unittest.TestCase):
    def test_a_local_repetition_does_not_erase_what_follows(self):
        text = varied("a", 50) + " " + " ".join([varied("eco", 8)] * 6) + " " + varied("z", 2000)
        trimmed, dropped = quality.trim_loop(text)
        self.assertEqual((len(trimmed.split()), dropped), (2058, 40))
        self.assertTrue(trimmed.endswith("z1999"))
        loops = quality.find_loops(text.split())
        self.assertFalse(quality.loop_needs_retry(len(text.split()), loops))
        endless = varied("a", 50) + " " + " ".join([varied("eco", 8)] * 9)
        self.assertTrue(
            quality.loop_needs_retry(len(endless.split()), quality.find_loops(endless.split()))
        )

    def test_repetition_with_real_sound_is_not_an_invention(self):
        long_text = varied("x", 3000)
        self.assertEqual(quality.assess(long_text, 600, "MAX_TOKENS", sound=600), "bucle")
        self.assertEqual(quality.assess(long_text, 600, "STOP", sound=600), "inventado")
        self.assertEqual(quality.assess(long_text, 8, "MAX_TOKENS", sound=12), "inventado")


class GoogleErrorTests(unittest.TestCase):
    def test_kinds(self):
        cases = [
            (APIError(400, "API key expired. Please renew the API key."), "auth"),
            (APIError(400, "INVALID_ARGUMENT audio of 429 seconds"), "bad_request"),
            (APIError(429, "Quota exceeded for metric: free_tier_requests, limit: 0"), "rate_day"),
            (APIError(429, "daily limit reached"), "rate_day"),
            (APIError(429, "RESOURCE_EXHAUSTED limit: 100000 per minute"), "rate_minute"),
            (
                APIError(
                    403, "Generative Language API has not been used in project 123 or is disabled"
                ),
                "denied",
            ),
            (APIError(403, "PERMISSION_DENIED for this model"), "missing"),
            (APIError(404, "models/x is not found"), "missing"),
            (APIError(500, "INTERNAL"), "overloaded"),
            (ConnectionError("sin red"), "network"),
            (TimeoutError(), "network"),
            (TypeError("'NoneType' object is not callable"), "other"),
        ]
        for exc, kind in cases:
            with self.subTest(error=str(exc)[:60]):
                self.assertEqual(classify_error(exc).kind, kind)


class BackgroundTests(unittest.TestCase):
    def test_cancel_and_timeout_stop_waiting_at_once(self):
        release = threading.Event()
        self.addCleanup(release.set)
        cancel = threading.Event()
        threading.Timer(0.15, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(InterruptedError):
            background.call(lambda: release.wait(20), cancel=cancel)
        with self.assertRaises(TimeoutError):
            background.call(lambda: release.wait(20), timeout=0.15)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(background.call(lambda: 7, timeout=5), 7)
        started = []
        cancel.set()
        with self.assertRaises(InterruptedError):  # cancelado antes de empezar: no gasta el pedido
            background.call(lambda: started.append(1), cancel=cancel)
        self.assertEqual(started, [])
        with self.assertRaisesRegex(ValueError, "falla"):
            background.call(lambda: (_ for _ in ()).throw(ValueError("falla")))


class ClientTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def ask(self, client, seconds=1200, **kw):
        tr, clock = transcriber(client, **kw)
        log: list[str] = []
        return tr, clock, log, lambda: tr.transcribe(Path(__file__), log.append, seconds=seconds)

    def test_asks_for_word_times_and_returns_them(self):
        client = FakeClient({quota.MODEL: [timed_response(talk(0, 30))]})
        configs = []
        original = client.generate_content
        client.generate_content = lambda model, contents, config: (
            configs.append(config),
            original(model=model, contents=contents, config=config),
        )[1]
        _, _, _, go = self.ask(client)
        result = go()
        self.assertTrue(configs[0].audio_transcription_config.word_timestamp)
        self.assertEqual(result.words, talk(0, 30))
        self.assertEqual(result.text, timing.plain_text(talk(0, 30)))

    def test_follows_without_times_if_google_stops_accepting_them(self):
        refused = APIError(400, "INVALID_ARGUMENT: word_timestamp is not supported")
        client = FakeClient({quota.MODEL: [refused, response("sigue igual")]})
        tr, _, _, go = self.ask(client)
        self.assertEqual(go().text, "sigue igual")
        self.assertFalse(tr.word_times)

    def test_a_loop_is_cut_from_text_and_times(self):
        words = talk(0, 100)
        loop = [Word(100 + i, 100.5 + i, t) for i, t in enumerate(["¿Es", "un?"] * 300)]
        client = FakeClient({quota.MODEL: [timed_response([*words, *loop])]})
        _, _, _, go = self.ask(client)
        result = go()
        self.assertEqual(result.words, [*words, *loop[:2]])
        self.assertIn(quality.LOOP_MARK, result.finish)

    def test_vocabulary_echo_is_removed_from_the_times_too(self):
        echo = [Word(i, i + 0.5, t) for i, t in enumerate("CNN RNN LSTM softmax".split())]
        client = FakeClient({quota.MODEL: [timed_response([*echo, *talk(30, 60)]), busy()]})
        _, _, _, go = self.ask(client, vocabulary=["CNN", "RNN", "LSTM", "softmax"])
        self.assertEqual(go().words, talk(30, 60))

    def test_tokens_per_minute_are_respected(self):
        client = FakeClient()
        tr, clock, _, _ = self.ask(client)
        for _ in range(3):
            tr.transcribe(Path(__file__), lambda _t: None, seconds=1300)  # 32 500 tokens
        spent = sum(clock.slept)
        self.assertLess(spent, 10)  # tres tramos caben en el minuto
        tr.transcribe(Path(__file__), lambda _t: None, seconds=1300)
        self.assertGreater(sum(clock.slept) - spent, 45)  # el cuarto espera al minuto siguiente

    def test_a_busy_model_rests_and_the_next_one_takes_over(self):
        client = FakeClient(
            {
                quota.MODEL: [busy()],
                quota.SECONDARY_TRANSCRIBE_MODEL: [response("respaldo")],
            }
        )
        tr, clock, log, go = self.ask(client)
        go()
        tried = client.calls.count(quota.MODEL)
        go()
        self.assertEqual(client.calls.count(quota.MODEL), tried)  # no se insiste enseguida
        self.assertEqual(sum("no responde" in line for line in log), 1)
        clock.now += gemini_client.DOWN_SECONDS
        self.assertEqual(tr.ladder()[0], quota.MODEL)

    def test_busy_model_plus_spent_fallbacks_is_not_a_spent_quota(self):
        client = FakeClient(
            {
                quota.MODEL: [busy()],
                quota.SECONDARY_TRANSCRIBE_MODEL: [per_day()],
                quota.FALLBACK_MODEL: [per_day()],
            }
        )
        _, _, _, go = self.ask(client, seconds=600)
        with self.assertRaises(gemini_client.GeminiUnavailable):
            go()

    def test_without_internet_other_models_are_not_tried(self):
        client = FakeClient({quota.MODEL: [ConnectionError("sin red")]})
        _, _, log, go = self.ask(client)
        with self.assertRaisesRegex(gemini_client.GeminiUnavailable, "conexión"):
            go()
        self.assertEqual(set(client.calls), {quota.MODEL})
        self.assertTrue(any("Sin conexión" in line for line in log))

    def test_pause_does_not_wait_for_google(self):
        release = threading.Event()
        self.addCleanup(release.set)
        client = FakeClient({quota.MODEL: [lambda _c: release.wait(20)]})
        cancel = threading.Event()
        tr = gemini_client.GeminiTranscriber("x", client=client)
        threading.Timer(0.2, cancel.set).start()
        started = time.monotonic()
        with self.assertRaises(InterruptedError):
            tr.transcribe(Path(__file__), lambda _t: None, cancel, seconds=600)
        self.assertLess(time.monotonic() - started, 3)


class CoverageTests(unittest.TestCase):
    """Una clase de 20 min en la que el modelo se salta una parte."""

    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_only_the_missing_part_is_requested_and_goes_in_its_place(self):
        partial = timed([*talk(0, 500, "a"), *talk(900, 1200, "c")])
        missing = timed(talk(0, 400, "b"))
        fake = ScriptedTranscriber(partial, missing)
        job, log = make_job(self, fake, time_marks=True)
        text = job.run()
        self.assertEqual([round(s) for s in fake.calls], [1200, 400])
        self.assertEqual(job.stats["recovered_words"], 800)
        self.assertEqual(job.stats["warnings"], [])
        order = [w[0] for w in timing.MARK.sub("", text).split()]
        self.assertEqual(order, ["a"] * 1000 + ["b"] * 800 + ["c"] * 600)
        self.assertRegex(text, r"\[0:08\] b\d+")  # cada parte conserva su minuto real
        self.assertTrue(job.stats["exact_times"])
        self.assertTrue(any("hay voz sin texto" in line for line in log))
        subtitles = self.root / "clase.srt"
        ge.finish_class(job.assembled, "Clase", self.s.transcripts_dir, subtitles)
        cues = subtitles.read_text(encoding="utf-8")
        self.assertIn("00:08:19,900 --> 00:08:24,800\nb0 b1 b2", cues)

    def test_noise_without_words_does_not_become_a_warning_or_endless_requests(self):
        speech = [w for k in range(8) for w in talk(k * 150, k * 150 + 60, f"s{k}_")]
        fake = ScriptedTranscriber(timed(speech), "", "", "")
        job, _ = make_job(self, fake)
        job.run()
        self.assertEqual(len(fake.calls), 1 + ge.MAX_EMPTY_REPAIRS)
        self.assertEqual(job.stats["warnings"], [])
        self.assertEqual(job.stats["words"], len(speech))

    def test_an_absurd_time_does_not_ask_for_audio_that_does_not_exist(self):
        words = talk(0, 1200, "a")
        words[1000] = Word(9000.0, 9000.4, words[1000].text)
        fake = ScriptedTranscriber(timed(words))
        job, _ = make_job(self, fake, time_marks=True)
        text = job.run()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(job.stats["warnings"], [])
        self.assertEqual(timing.MARK.sub("", text).split(), [w.text for w in words])

    def test_scrambled_times_become_approximate_minutes(self):
        words = talk(0, 1200, "a")
        fake = ScriptedTranscriber(timed([*words[1200:], *words[:1200]]))
        job, log = make_job(self, fake, time_marks=True)
        self.assertIn("[~0:05]", job.run())
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(any("minutos serán aproximados" in line for line in log))

    def test_a_cut_answer_leaves_a_warning_if_some_voice_has_no_text(self):
        """Con el aviso se conserva el video: sin él, esos minutos se perdían al borrarlo."""
        cut = [timed(talk(0, 120, tag), "MAX_TOKENS") for tag in "abc"]
        job, _ = make_job(self, ScriptedTranscriber(*cut))
        job.run()
        self.assertEqual(
            job.stats["warnings"], ["0:06:00–0:20:00: Google cortó su respuesta y quedó voz sin texto"]
        )

    def test_a_blocked_answer_is_not_taken_for_silence(self):
        partial = timed([*talk(0, 500, "a"), *talk(900, 1200, "c")])
        blocked = [timed([], "FinishReason.RECITATION") for _ in range(2)]
        job, _ = make_job(self, ScriptedTranscriber(partial, *blocked))
        job.run()
        self.assertEqual(job.stats["warnings"], ["0:08:20–0:15:00: no llegó ningún texto"])

    def test_pause_during_a_repair_keeps_what_was_already_paid(self):
        partial = timed([*talk(0, 500, "a"), *talk(900, 1200, "c")])
        job, _ = make_job(self, ScriptedTranscriber(partial, quota.GeminiDailyQuota("cuota")))
        with self.assertRaises(quota.GeminiDailyQuota):
            job.run()
        self.assertEqual(read_manifest(job.workspace)["done"], {})
        fake = ScriptedTranscriber(timed(talk(0, 400, "b")))
        resumed, _ = make_job(self, fake)
        text = resumed.run()
        self.assertEqual([round(s) for s in fake.calls], [400])  # solo lo que faltaba
        self.assertEqual(len(text.split()), 2400)

    def test_repair_by_a_model_without_times_keeps_the_order(self):
        partial = timed([*talk(0, 500, "a"), *talk(900, 1200, "c")])
        fake = ScriptedTranscriber(partial, varied("b", 800))
        job, _ = make_job(self, fake, time_marks=True)
        text = job.run()
        self.assertEqual(
            [w[0] for w in timing.MARK.sub("", text).split()],
            ["a"] * 1000 + ["b"] * 800 + ["c"] * 600,
        )
        self.assertIn("[~0:08] b0", text)
        self.assertFalse(job.stats["exact_times"])
        subtitles = self.root / "clase.srt"
        ge.finish_class(job.assembled, "Clase", self.s.transcripts_dir, subtitles)
        self.assertFalse(subtitles.exists())  # sin tiempos no hay subtítulos

    def test_times_survive_a_restart_between_pieces(self):
        first = ScriptedTranscriber(timed(talk(0, 1200, "a")), quota.GeminiDailyQuota("cuota"))
        plan = {"analysis": (2400.0, [], []), "time_marks": True}
        job, _ = make_job(self, first, **plan)
        with self.assertRaises(quota.GeminiDailyQuota):
            job.run()
        second = ScriptedTranscriber(timed(talk(0, 1200, "b")))
        resumed, _ = make_job(self, second, **plan)
        text = resumed.run()
        self.assertEqual(second.calls, [1200])
        self.assertIn("[0:00] a0", text)
        self.assertIn("[0:20] b0", text)
        cached = ge.assemble_cached(resumed.workspace, time_marks=True)
        self.assertEqual(cached.text, text)

    def test_damaged_times_lose_the_minutes_but_not_the_words(self):
        job, _ = make_job(self, ScriptedTranscriber(timed(talk(0, 1200, "a"))), time_marks=True)
        job.run()
        (job.workspace / "tramo_01.json").write_text("[{", encoding="utf-8")
        cached = ge.assemble_cached(job.workspace, time_marks=True)
        self.assertEqual(cached.words, 2400)
        self.assertTrue(cached.text.startswith("[~0:00] a0"))

    def test_piece_without_clear_voice_is_not_insisted_on(self):
        fake = ScriptedTranscriber("")
        job, _ = make_job(self, fake)
        with patch.object(ge, "measure_voice_seconds", return_value=2.0):
            job.run()
        self.assertEqual(fake.calls, [1200])
        self.assertEqual(job.stats["warnings"], [])

    def test_sparse_text_with_clear_voice_is_split(self):
        fake = ScriptedTranscriber(
            varied("x", 20), varied("y", 25), varied("mitadA", 1300), varied("mitadB", 1300)
        )
        job, _ = make_job(self, fake)
        with patch.object(ge, "measure_voice_seconds", return_value=1000.0):
            text = job.run()
        self.assertEqual(fake.calls, [1200, 1200, 600, 600])
        self.assertIn("mitadB1299", text)

    def test_an_older_plan_with_progress_is_continued(self):
        text_a = varied("a", 2000)
        job, _ = make_job(
            self,
            ScriptedTranscriber(text_a, quota.GeminiDailyQuota("cuota")),
            analysis=(2400.0, [], []),
            chunk_seconds=1200,
        )
        with self.assertRaises(quota.GeminiDailyQuota):
            job.run()
        manifest = read_manifest(job.workspace)
        manifest["chunk_seconds"] = 2700
        (job.workspace / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        fake = ScriptedTranscriber(varied("b", 2000))
        resumed, _ = make_job(self, fake, analysis=(2400.0, [], []))
        self.assertEqual(len(resumed.run().split()), 4000)
        self.assertEqual(fake.calls, [1200])


class AudioTests(unittest.TestCase):
    def test_both_thresholds_are_read_from_one_pass(self):
        log = """  Duration: 00:10:00.00, start: 0.000000, bitrate: 64 kb/s
[Parsed_silencedetect_2 @ 0b] silence_start: 101
size=N/A time=00:02:00 speed=1e+03x    [Parsed_silencedetect_1 @ 0a] silence_start: 100
[Parsed_silencedetect_2 @ 0b] silence_end: 110 | silence_duration: 9
[Parsed_silencedetect_1 @ 0a] silence_end: 120 | silence_duration: 20
[Parsed_silencedetect_1 @ 0a] silence_start: 590
[Parsed_volumedetect_0 @ 0c] mean_volume: -23.2 dB
"""
        with patch.object(audio, "_run_ffmpeg", return_value=(0, log)) as run:
            duration, silences, quiet = audio.analyze_audio(Path("x.mp4"))
        run.assert_called_once()
        self.assertEqual(duration, 600)
        self.assertEqual(silences, [(100, 120), (590, 600)])
        self.assertEqual(quiet, [(101, 110)])

    def test_a_very_soft_recording_is_measured_amplified(self):
        soft = "Duration: 00:10:00.00\n[volumedetect @ 1] mean_volume: -45.0 dB\n"
        with patch.object(audio, "_run_ffmpeg", return_value=(0, soft)) as run:
            audio.analyze_audio(Path("x.mp4"))
        self.assertEqual(run.call_count, 2)
        self.assertIn("volume=18.0dB", " ".join(run.call_args.args[0]))


if __name__ == "__main__":
    unittest.main()
