"""Lo que Blackboard publica, el inventario por curso y un avance semanal honesto."""

import unittest
from datetime import UTC, datetime
from unittest.mock import Mock

import test_hardening as base

from zoom2txt.blackboard import client as bc
from zoom2txt.blackboard import registry as reg
from zoom2txt.storage import atomic_write
from zoom2txt.workflow import WorkLedger

ZOOM = "https://applications.zoom.us"


class WorkflowTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown
    client = base.HardeningTests.client

    def test_denied_access_is_not_missing_video(self):
        for code in (401, 403, 429, 500):
            client = self.client()
            client.session.get.return_value = Mock(status_code=code)
            with self.assertRaisesRegex(bc.BlackboardError, str(code)):
                client.recording_detail(
                    ZOOM,
                    "scid",
                    {},
                    bc.Recording("c", "Course", "m", "T", "2026-04-01"),
                )

    def test_largest_mp4_never_larger_audio(self):
        client = self.client()
        files = [
            {
                "fileType": "M4A",
                "fileSize": 99999,
                "playUrl": "https://zoom.us/rec/play/audio",
            },
            {
                "fileType": "MP4",
                "fileSize": 400,
                "playUrl": "https://zoom.us/rec/play/video1",
            },
            {
                "fileType": " mp4 ",
                "fileSize": "800",
                "playUrl": "https://zoom.us/rec/play/video2",
            },
            {
                "fileType": "CC",
                "fileSize": 999999,
                "playUrl": "https://zoom.us/rec/play/captions",
            },
        ]
        client.session.get.return_value = Mock(
            status_code=200,
            json=lambda: {"status": True, "result": {"recordingFiles": files}},
        )
        result = client.recording_detail(
            ZOOM, "scid", {}, bc.Recording("c", "Course", "m", "T", "2026-04-01")
        )
        self.assertTrue(result.play_url.endswith("video2"))
        self.assertEqual(result.extra["selected_video_bytes"], 800)

    def test_malformed_file_payload_is_not_empty_inventory(self):
        client = self.client()
        for payload in (
            [],
            None,
            {"status": False, "result": {}},
            {"result": None},
            {"result": {"recordingFiles": {}}},
        ):
            client.session.get.return_value = Mock(
                status_code=200, json=lambda payload=payload: payload
            )
            with self.assertRaises(bc.BlackboardError):
                client.recording_detail(
                    ZOOM,
                    "scid",
                    {},
                    bc.Recording("c", "Course", "m", "T", "2026-04-01"),
                )

    def test_actual_audio_only_is_reported_as_such(self):
        client = self.client()
        client._dump = Mock()
        client.session.get.return_value = Mock(
            status_code=200,
            json=lambda: {
                "status": True,
                "result": {
                    "recordingFiles": [
                        {"fileType": "M4A", "playUrl": "https://zoom.us/rec/play/audio"}
                    ]
                },
            },
        )
        with self.assertRaisesRegex(bc.BlackboardError, "solo audio"):
            client.recording_detail(
                ZOOM,
                "scid",
                {},
                bc.Recording(
                    "c",
                    "Course",
                    "m",
                    "T",
                    "2026-04-01",
                    play_url="https://zoom.us/rec/play/stale",
                ),
            )

    def seed(self, now=None):
        ledger = WorkLedger(self.s)
        ledger.remember_courses([{"id": "c", "name": "Curso largo / 753"}])
        ledger.remember_course(
            "c",
            "Curso largo / 753",
            [
                {
                    "meeting_id": "m",
                    "name": "Clase Semana 1",
                    "start_time": "2026-04-01 17:00:00",
                    "duration": 90,
                },
                {
                    "meeting_id": "short",
                    "name": "Prueba corta",
                    "start_time": "2026-04-01 17:00:00",
                    "duration": 1,
                },
                {
                    "meeting_id": "week2",
                    "name": "Clase Semana 2",
                    "start_time": "2026-04-08 17:00:00",
                    "duration": 80,
                },
            ],
            now,
        )
        return ledger

    def test_backlog_survives_restart_omission_and_restore(self):
        self.seed()
        self.assertEqual(len(WorkLedger(self.s).pending()), 2)
        registry = reg.Registry(self.s)
        registry.mark_skipped("c", "m", "Omitted")
        self.assertEqual(len(WorkLedger(self.s).pending()), 1)
        registry.restore(reg.recording_key("c", "m"))
        self.assertEqual(len(WorkLedger(self.s).pending()), 2)

    def test_inventory_does_not_delete_short_alternative(self):
        ledger = self.seed()
        self.assertEqual(len(ledger.inventory()), 2)
        self.s.longest_per_day = False
        self.assertEqual(len(ledger.inventory()), 3)

    def test_verified_txt_removes_pending_and_missing_file_restores(self):
        ledger = self.seed()
        path = self.s.transcripts_dir / "class.txt"
        atomic_write(path, base.VTT)
        reg.Registry(self.s).mark_done("c", "m", "Class", path)
        self.assertEqual(len(ledger.pending()), 1)
        path.unlink()
        self.assertEqual(len(ledger.pending()), 2)

    def test_weekly_expectations_require_explicit_configuration(self):
        now = datetime(2026, 4, 9, 18, tzinfo=UTC)
        ledger = self.seed(now)
        self.assertTrue(all(r["missing"] is None for r in ledger.weekly(now)))
        ledger.set_expected("c", 2)
        rows = ledger.weekly(now)
        self.assertEqual(rows[0]["missing"], 1)
        self.assertIsNone(rows[1]["missing"])
        self.assertFalse(rows[1]["closed"])

    def test_weekly_failed_or_old_scan_cannot_claim_missing(self):
        sunday = datetime(2026, 4, 5, 18, tzinfo=UTC)
        monday = datetime(2026, 4, 6, 18, tzinfo=UTC)
        ledger = self.seed(sunday)
        ledger.set_expected("c", 2)
        self.assertIsNone(ledger.weekly(monday)[0]["missing"])
        self.seed(monday)
        self.assertEqual(ledger.weekly(monday)[0]["missing"], 1)
        ledger.course_error("c", "Course", "Network failure")
        self.assertIsNone(ledger.weekly(monday)[0]["missing"])
        self.assertEqual(len(ledger.pending()), 2)

    def test_an_incomplete_list_withdraws_nothing(self):
        ledger = self.seed()
        ledger.remember_course("c", "Curso largo / 753", [], complete=False)
        self.assertEqual(len(ledger.pending()), 2)
        self.assertIn("fecha válida", ledger.courses()[0]["error"])
        ledger.remember_course("c", "Curso largo / 753", [])
        self.assertEqual(ledger.pending(), [])

    def test_the_summary_counts_each_class_once(self):
        now = datetime(2026, 4, 9, 18, tzinfo=UTC)
        ledger = self.seed(now)
        path = self.s.transcripts_dir / "class.txt"
        atomic_write(path, base.VTT)
        reg.Registry(self.s).mark_done("c", "m", "Class", path)
        summary = ledger.overview(now)
        self.assertEqual((summary["inventory"], summary["transcribed"]), (2, 1))
        self.assertEqual([row["meeting_id"] for row in summary["pending"]], ["week2"])
        self.assertEqual(summary["by_week"], {1: (1, 0), 2: (1, 1)})
        self.assertEqual(summary["current_week"], 2)

    def test_the_week_changes_at_midnight_in_lima(self):
        ledger = self.seed()
        before = datetime(2026, 4, 6, 4, 59, tzinfo=UTC)
        after = datetime(2026, 4, 6, 5, 0, tzinfo=UTC)
        self.assertEqual(ledger.overview(before)["current_week"], 1)
        self.assertEqual(ledger.overview(after)["current_week"], 2)

    def test_expectations_do_not_leak_into_other_term(self):
        now = datetime(2026, 4, 9, 18, tzinfo=UTC)
        ledger = self.seed(now)
        ledger.set_expected("c", 2)
        self.s.term_start = "2026-08-24"
        self.assertEqual(ledger.inventory(), [])
        self.assertEqual(ledger.courses(), [])

    def test_weekly_plan_validation(self):
        ledger = self.seed()
        for count in (-1, 15, "2", None):
            with self.assertRaises(ValueError):
                ledger.set_expected("c", count)
        ledger.set_expected("c", 0)
        self.assertEqual(ledger.store.get("weekly_plan", "c")["count"], 0)

    def test_incomplete_recording_page_is_not_a_successful_inventory(self):
        client = self.client()
        for body in (
            {"list": [], "total": 3, "pageSize": 20},
            {"list": [{"meetingId": "a"}], "total": 3, "pageSize": 20},
            {"list": [{"topic": "no id"}], "total": 1, "pageSize": 20},
            {"list": [], "total": 0, "pageSize": 0},
        ):
            client.session.get.return_value = Mock(
                status_code=200,
                json=lambda body=body: {"status": True, "result": body},
            )
            with self.assertRaises(bc.BlackboardError):
                client.list_recordings(ZOOM, "scid", {}, "c", "Course")

    def test_valid_empty_recording_list_is_allowed(self):
        client = self.client()
        client.session.get.return_value = Mock(
            status_code=200,
            json=lambda: {
                "status": True,
                "result": {"list": [], "total": 0, "pageSize": 20},
            },
        )
        self.assertEqual(client.list_recordings(ZOOM, "scid", {}, "c", "Course"), [])

    def test_the_keys_of_the_session_do_not_leave_zoom(self):
        empty = {"status": True, "result": {"list": [], "total": 0, "pageSize": 20}}
        for jump, allowed in (
            ("https://us02web.zoom.us/api/v1/lti", True),
            ("https://otro.example.invalid/entrar", False),
            ("http://applications.zoom.us/api/v1/lti", False),
        ):
            client, asked = self.client(), []

            def get(url, *, asked=asked, jump=jump, **options):
                self.assertIs(options["allow_redirects"], False)
                asked.append(url)
                moved = len(asked) == 1
                headers = {"Location": jump} if moved else {}
                return Mock(status_code=302 if moved else 200, headers=headers, json=lambda: empty)

            client.session.get.side_effect = get
            with self.subTest(jump=jump):
                if allowed:
                    self.assertEqual(client.list_recordings(ZOOM, "s", {}, "c", "Course"), [])
                    self.assertEqual(asked[1], jump)
                else:
                    with self.assertRaisesRegex(bc.BlackboardError, "no reconocido"):
                        client.list_recordings(ZOOM, "s", {}, "c", "Course")
                    self.assertEqual(len(asked), 1)


if __name__ == "__main__":
    unittest.main()
