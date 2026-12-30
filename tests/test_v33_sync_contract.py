"""T19. Identidad y estructura pública de las clases que se podrán sincronizar."""

import hashlib
import json
import unittest

import test_hardening as base


class SyncContractTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_class_identity_is_stable_across_hosts_and_specific_to_each_recording(self):
        from zoom2txt.sync_contract import class_uid

        uid = class_uid(" Example.INVALID ", " c1 ", " r1 ")
        expected = hashlib.sha256(b"example.invalid|c1|r1").hexdigest()[:32]
        self.assertEqual(uid, expected)
        self.assertEqual(uid, class_uid("example.invalid", "c1", "r1"))
        self.assertNotEqual(uid, class_uid("example.invalid", "c2", "r1"))
        self.assertNotEqual(uid, class_uid("example.invalid", "c1", "r2"))

    def test_portable_metadata_contains_only_shareable_values_even_in_piece_spans(self):
        from zoom2txt.sync_contract import class_uid, portable_class_record

        checksum = hashlib.sha256(b"texto").hexdigest()
        span = {"start": 0, "duration": 600, "words": 80, "models": ["modelo"]}
        private = "PRIVADO-SOLO-LOCAL"
        job = {
            "course_id": "c1",
            "course_name": "Curso X",
            "display_name": "Semana 1",
            "recording_id": "r1",
            "meeting_id": "m1",
            "txt_hash": checksum,
            "txt": str(self.root / private),
            "video": private,
            "zoom_url": "https://example.invalid/" + private,
            "cookie": private,
            "token": private,
            "api_key": private,
            "extension_desconocida": private,
            "gemini_stats": {
                "words": 80,
                "piece_spans": [dict(span, audio_path=private)],
                "private": private,
            },
        }
        result = portable_class_record(job, campus_host="example.invalid", job_key="local")
        self.assertEqual(result["class_uid"], class_uid("example.invalid", "c1", "r1"))
        self.assertEqual(result["course_id"], "c1")
        self.assertEqual(result["words"], 80)
        self.assertEqual(result["txt_hash"], checksum)
        self.assertEqual(result["piece_spans"], [span])
        for name in ("course_name", "display_name", "has_time_marks", "updated_utc"):
            self.assertIn(name, result)
        self.assertNotIn(private, json.dumps(result))
        for name in result:
            self.assertFalse(
                any(term in name.lower() for term in ("url", "path", "cookie", "token", "key"))
            )

    def test_meeting_id_precedes_ephemeral_job_identity(self):
        from zoom2txt.sync_contract import class_uid, portable_class_record

        for job, recording in (({"meeting_id": "m1"}, "m1"), ({}, "local")):
            with self.subTest(job=job):
                result = portable_class_record(
                    dict(job, course_id="c1"), campus_host="example.invalid", job_key="local"
                )
                self.assertEqual(result["class_uid"], class_uid("example.invalid", "c1", recording))
                if not job:
                    self.assertIs(result["uid_stable"], False)
