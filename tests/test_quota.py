"""Cuota diaria de cada clave, turno entre clases y vocabulario aislado por perfil."""

from __future__ import annotations

import hashlib
import json
import os
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_hardening as base
from test_gemini_engine import FakeClient

from zoom2txt.ai_models import next_pacific_midnight
from zoom2txt.storage import StateStore
from zoom2txt.transcription import gemini_client, quota, vocabulary


class QuotaTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_daily_until_uses_pacific_midnight_or_credible_retry(self):
        store = StateStore(self.s)
        lima = timezone(timedelta(hours=-5))
        for month in (11, 7):
            now = datetime(2026, month, 22, 15, tzinfo=lima).timestamp()
            for retry in (0, 30, 599, 600, 51887):
                with self.subTest(month=month, retry=retry):
                    quota.remember_exhausted(store, quota.MODEL, retry, now=now)
                    row = store.get("gemini_quota", quota.MODEL)
                    expected = now + retry if retry >= 600 else next_pacific_midnight(now) + 120
                    self.assertEqual(row["until"], expected)
                    self.assertEqual(row["noted"], now)

    def test_resume_depends_on_available_models_and_expiry(self):
        store = StateStore(self.s)
        now = 1000.0
        store.put("gemini_quota", "modelo-fuera-de-la-escalera", until=now + 1)
        store.put("gemini_quota", quota.MODEL, until=now + 100)
        store.put("gemini_quota", quota.SECONDARY_TRANSCRIBE_MODEL, until=now + 150)
        self.assertEqual(quota.quota_resume_time(store, True, now), 0.0)
        self.assertEqual(quota.quota_resume_time(store, False, now), now + 100)
        for until, expected in ((now + 200, now + 100), (now, 0.0), (now - 10, 0.0)):
            store.put("gemini_quota", quota.FALLBACK_MODEL, until=until)
            with self.subTest(until=until):
                self.assertEqual(quota.quota_resume_time(store, True, now), expected)

    def test_clear_only_active_profile_and_quota_kind(self):
        store = StateStore(self.s)
        other = StateStore(replace(self.s, zoom_user="otro"))
        for model in (quota.MODEL, quota.FALLBACK_MODEL, "modelo-anterior"):
            store.put("gemini_quota", model, until=1000)
        other.put("gemini_quota", quota.MODEL, until=2000)
        store.put("job", "testigo", status="pending")
        self.assertEqual(quota.clear_exhausted(store), 3)
        self.assertEqual(quota.clear_exhausted(store), 0)
        self.assertEqual(store.list("gemini_quota"), [])
        self.assertEqual(other.get("gemini_quota", quota.MODEL)["until"], 2000)
        self.assertEqual(store.get("job", "testigo")["status"], "pending")

    def test_two_classes_at_once_share_the_request_gap(self):
        first_waits, second_waits = [], []
        with (
            patch.object(gemini_client, "_SHARED_TURNS", gemini_client.Turns()),
            patch.dict(gemini_client.MIN_GAP_SECONDS, {quota.MODEL: 300.0}),
        ):
            for waits in (first_waits, second_waits):
                tr = gemini_client.GeminiTranscriber("x", client=FakeClient(), sleep=waits.append)
                tr.transcribe(Path(__file__), lambda _: None)
        self.assertEqual(first_waits, [])
        self.assertGreater(max(second_waits), 200)

    def test_vocabulary_excludes_other_profiles_but_keeps_unowned_material(self):
        store = StateStore(self.s)
        other = StateStore(replace(self.s, zoom_user="otro"))
        with store.connect() as db:
            for ns, term in ((store.namespace, "IQR"), (other.namespace, "RMSE"), ("", "lasso")):
                source = db.execute(
                    "INSERT INTO knowledge_sources(namespace, course_id, course_name, source_type, "
                    "title, file_path, file_hash, is_active, created_at) "
                    "VALUES(?, 'c1', 'Curso', 'pdf', 'Material', ?, 'h', 1, 'now')",
                    (ns, f"{term}.pdf"),
                ).lastrowid
                db.execute(
                    "INSERT INTO knowledge_chunks(source_id, course_id, chunk_index, content) "
                    "VALUES(?, 'c1', 0, ?)",
                    (source, f"{term} {term}"),
                )
        self.assertEqual(set(vocabulary.course_vocabulary(store, "c1")), {"IQR", "lasso"})
        self.assertEqual(set(vocabulary.course_vocabulary(other, "c1")), {"RMSE", "lasso"})


class QuotaCredentialFingerprintTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_quota_rows_store_truncated_sha256_and_ignore_other_credentials(self):
        key_a = "clave-ficticia-alpha-001"
        key_b = "clave-ficticia-beta-002"
        expected_fp_a = hashlib.sha256(key_a.encode("utf-8")).hexdigest()[:16]
        store = StateStore(self.s)
        now = time.time()

        expected_ladder = set(quota.active_ladder())
        with patch.dict(os.environ, {"GEMINI_API_KEY": key_a}):
            for model in quota.active_ladder():
                quota.remember_exhausted(store, model, 3600, now=now)

            row = store.get("gemini_quota", quota.MODEL)
            self.assertEqual(row["key_fp"], expected_fp_a)
            self.assertEqual(quota.exhausted_models(store, now=now), expected_ladder)
            self.assertFalse(quota.quota_available(store, use_fallback=True))
            self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), now + 3600)

        with store.connect() as db:
            raw_records = json.dumps([tuple(r) for r in db.execute("SELECT * FROM records").fetchall()])
        self.assertNotIn(key_a, raw_records)
        self.assertNotIn(key_b, raw_records)

        # Con otra clave efectiva (p. ej. cambio de GEMINI_API_KEY sin pasar por UI), se ignora.
        with patch.dict(os.environ, {"GEMINI_API_KEY": key_b}):
            self.assertEqual(quota.exhausted_models(store, now=now), set())
            self.assertTrue(quota.quota_available(store, use_fallback=True))
            self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), 0.0)

        # Sin clave configurada, una fila etiquetada de otra clave tampoco bloquea.
        self.assertEqual(quota.exhausted_models(store, now=now), set())
        self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), 0.0)

        # Volver a la clave original recupera la cuota vigente de esa credencial.
        with patch.dict(os.environ, {"GEMINI_API_KEY": key_a}):
            self.assertEqual(quota.exhausted_models(store, now=now), expected_ladder)
            self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), now + 3600)

    def test_legacy_untagged_quota_row_remains_compatible(self):
        store = StateStore(self.s)
        now = time.time()
        store.put("gemini_quota", quota.MODEL, until=now + 3600)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "clave-ficticia-gamma-003"}):
            self.assertEqual(quota.exhausted_models(store, now=now), {quota.MODEL})
            self.assertEqual(quota.quota_resume_time(store, use_fallback=False, now=now), now + 3600)


if __name__ == "__main__":
    unittest.main()
