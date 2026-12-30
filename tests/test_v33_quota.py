"""Cuota diaria, turno entre clases y vocabulario aislado por perfil."""

from __future__ import annotations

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

    def test_two_real_clock_transcribers_share_the_request_gap(self):
        first_waits, second_waits = [], []
        gap = gemini_client.MIN_GAP_SECONDS[quota.MODEL]
        with patch.object(gemini_client, "_SHARED_TURNS", gemini_client.Turns()):
            for waits in (first_waits, second_waits):
                tr = gemini_client.GeminiTranscriber("x", client=FakeClient(), sleep=waits.append)
                tr.transcribe(Path(__file__), lambda _: None)
        self.assertEqual(first_waits, [])
        self.assertTrue(any(gap - 2.0 <= wait <= gap + 0.5 for wait in second_waits), second_waits)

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
