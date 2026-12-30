"""Validación de tramos y reanudación de mitades y candidatos guardados."""

from __future__ import annotations

import hashlib
import threading
import unittest
from unittest.mock import patch

import test_hardening as base
from test_gemini_engine import varied
from v33_cache_fixtures import ScriptedTranscriber, make_job, read_manifest, save_manifest

from zoom2txt.transcription import gemini_engine as ge
from zoom2txt.transcription import quota


class CacheTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_piece_metadata_hash_and_selective_repair(self):
        a, b = varied("a", 600), varied("b", 600)
        job, _ = make_job(self, ScriptedTranscriber(a, b), analysis=(800, []), chunk_seconds=400)
        self.assertEqual(job.run(), a + "\n\n" + b)
        manifest = read_manifest(job.workspace)
        for i in range(2):
            entry = manifest["done"][str(i)]
            self.assertEqual(entry["file"], f"tramo_{i + 1:02d}.txt")
            data = (job.workspace / entry["file"]).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual((entry["start"], entry["end"]), (i * 400, (i + 1) * 400))
            self.assertIs(entry["sent"], True)
            self.assertEqual(entry["warnings"], [])
        (job.workspace / "tramo_01.txt").write_text("alterado", encoding="utf-8")
        new_a = varied("reparada", 600)
        fake = ScriptedTranscriber(new_a)
        resumed, _ = make_job(self, fake, analysis=(800, []), chunk_seconds=400)
        self.assertEqual(resumed.run(), new_a + "\n\n" + b)
        self.assertEqual(fake.calls, [400])

    def test_legacy_piece_without_hash_is_reused(self):
        text = varied("viejo")
        job, _ = make_job(self, ScriptedTranscriber(text))
        job.run()
        manifest = read_manifest(job.workspace)
        entry = manifest["done"]["0"]
        for field in ("sha256", "sent", "warnings", "start", "end"):
            entry.pop(field, None)
        save_manifest(job.workspace, manifest)
        fake = ScriptedTranscriber()
        resumed, _ = make_job(self, fake)
        self.assertEqual(resumed.run(), text)
        self.assertEqual(fake.calls, [])

    def test_pause_after_questionable_piece_retains_its_warning(self):
        cancel = threading.Event()

        def pause_on_second_response():
            cancel.set()
            return "BUCLE"

        first = ScriptedTranscriber("BUCLE", pause_on_second_response)
        job, _ = make_job(self, first, analysis=(800, []), chunk_seconds=400, cancel=cancel)
        self.assertIsNone(job.run())
        self.assertEqual(first.calls, [400, 400])
        self.assertEqual(set(read_manifest(job.workspace)["done"]), {"0"})
        second = ScriptedTranscriber(varied("segunda", 600))
        resumed, _ = make_job(self, second, analysis=(800, []), chunk_seconds=400)
        resumed.run()
        self.assertEqual(second.calls, [400])
        self.assertTrue(
            any("repitiendo una frase" in w and "0:00:00–0:06:40" in w for w in resumed.stats["warnings"]),
            resumed.stats["warnings"],
        )

    def test_saved_half_survives_quota_for_both_split_reasons(self):
        a, b = varied("primera", 700), varied("segunda", 700)
        for key, reason in (("a" * 24, "respaldo"), ("b" * 24, "calidad")):
            with self.subTest(reason=reason):
                fallback = reason == "respaldo"
                prefix = [] if fallback else ["", ""]
                fake = ScriptedTranscriber(model=quota.FALLBACK_MODEL if fallback else quota.MODEL)
                job, _ = make_job(self, fake, key=key)

                def check_split_saved_before_first_child(
                    workspace=job.workspace, expected_reason=reason
                ):
                    saved = read_manifest(workspace)["splits"][ge.span_key(0, 1200)]
                    self.assertEqual(
                        saved, {"reason": expected_reason, "halves": [[0, 600], [600, 600]]}
                    )
                    return a

                fake.steps.extend(
                    [*prefix, check_split_saved_before_first_child, quota.GeminiDailyQuota("cuota")]
                )
                with self.assertRaises(quota.GeminiDailyQuota):
                    job.run()
                self.assertEqual(fake.calls, [1200] * len(prefix) + [600, 600])
                manifest = read_manifest(job.workspace)
                parent = ge.span_key(0.0, 1200.0)
                self.assertEqual(parent, "0.000+1200.000")
                self.assertEqual(
                    manifest["splits"][parent],
                    {
                        "reason": reason,
                        "halves": [[0, 600], [600, 600]],
                    },
                )
                entry = manifest["spans"][ge.span_key(0, 600)]
                data = (job.workspace / entry["file"]).read_bytes()
                self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(data.decode("utf-8").strip(), a)
                self.assertEqual(entry["warnings"], [])
                self.assertIs(entry["sent"], True)
                second = ScriptedTranscriber(b, model=quota.MODEL)
                resumed, _ = make_job(self, second, key=key)
                self.assertEqual(resumed.run(), a + "\n\n" + b)
                self.assertEqual(second.calls, [600])

    def test_fallback_split_with_no_saved_half_is_discarded(self):
        first = ScriptedTranscriber(quota.GeminiDailyQuota("cuota"), model=quota.FALLBACK_MODEL)
        job, _ = make_job(self, first)
        with self.assertRaises(quota.GeminiDailyQuota):
            job.run()
        self.assertEqual(first.calls, [600])
        parent = ge.span_key(0, 1200)
        manifest = read_manifest(job.workspace)
        self.assertEqual(manifest["splits"][parent]["reason"], "respaldo")
        self.assertFalse(manifest.get("spans"))
        good = varied("completa", 1300)
        second = ScriptedTranscriber(good, model=quota.MODEL)
        resumed, _ = make_job(self, second)
        self.assertEqual(resumed.run(), good)
        self.assertEqual(second.calls, [1200])
        self.assertNotIn(parent, read_manifest(job.workspace).get("splits", {}))

    def test_resume_retries_only_pending_candidate_and_preserves_better_sparse_text(self):
        useful = varied("aprovechable", 60)
        first = ScriptedTranscriber(useful, quota.GeminiDailyQuota("cuota durante la repetición"))
        job, _ = make_job(self, first)
        with patch.object(ge, "measure_voice_seconds", return_value=700):
            with self.assertRaises(quota.GeminiDailyQuota):
                job.run()
            self.assertEqual(first.calls, [1200, 1200])
            second = ScriptedTranscriber("BUCLE", "", "")
            resumed, _ = make_job(self, second)
            self.assertEqual(resumed.run(), useful)
        self.assertEqual(second.calls, [1200, 600, 600])
        self.assertTrue(any("poco texto" in w for w in resumed.stats["warnings"]))
