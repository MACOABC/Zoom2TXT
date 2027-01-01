"""Buscar clases: cada curso con su propia sesión, sin perder lo anterior ni pedir de más."""

import unittest
from unittest.mock import patch

import requests
import test_hardening as base
from ui_fixtures import observe

from zoom2txt.blackboard import access
from zoom2txt.blackboard import client as bc
from zoom2txt.blackboard.registry import Registry, recording_key
from zoom2txt.gui import workers
from zoom2txt.storage import StateStore
from zoom2txt.work_items import pending_items
from zoom2txt.workflow import WorkLedger

COURSES = [{"id": cid, "name": "Curso con el mismo nombre"} for cid in ("primero", "segundo")]


class Campus:
    """Un Blackboard sintético. Cada cliente que se abre queda anotado en ``clients``."""

    def __init__(self, *, logged_in=True, broken=(), without_zoom=(), hour=17, undated=False):
        self.logged_in, self.hour, self.undated = logged_in, hour, undated
        self.broken, self.without_zoom = set(broken), set(without_zoom)
        self.clients = []

    def __call__(self, *_):
        campus = self

        class Session:
            closed = 0

            def close(self):
                Session.closed += 1

        class Client:
            def __init__(self):
                self.session, self.portals, self.details = Session(), [], []

            def is_logged_in(self):
                return campus.logged_in

            def get_current_courses(self):
                return COURSES

            def find_zoom_content(self, course_id):
                return None if course_id in campus.without_zoom else "zoom"

            def open_zoom_portal(self, course_id, content_id):
                self.portals.append(course_id)
                if course_id in campus.broken:
                    raise requests.ConnectionError("https://campus.invalid/?token=secreto-sintetico")
                return "origen", course_id, {}

            def list_recordings(self, origin, scid, headers, course_id, name):
                if scid != course_id:
                    raise AssertionError("Se mezcló la sesión de dos cursos")
                rows = [
                    bc.Recording(
                        course_id,
                        name,
                        f"{course_id}-{day}",
                        "Clase",
                        "",
                        extra={
                            "startTime": f"2026-04-{day:02d}T{campus.hour:02d}:00:00",
                            "duration": 90,
                        },
                    )
                    for day in range(1, 5)
                ]
                if campus.undated:
                    rows[0].extra["startTime"] = "sin fecha"
                return rows

            def recording_detail(self, origin, scid, headers, recording):
                self.details.append(recording.meeting_id)
                recording.play_url = "https://zoom.us/rec/play/sintetico"
                return recording

            def export_cookies(self, path):
                self.cookies = path

        client = Client()
        self.clients.append(client)
        return client


class ScanTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def scan(self, course_id=None, **campus):
        self.campus = Campus(**campus)
        worker = workers.ScanWorker(self.s, course_id=course_id)
        self.events = {
            name: observe(getattr(worker, name))
            for name in ("log", "needs_login", "courses_loaded", "done", "failed")
        }
        with patch.object(bc, "BlackboardClient", self.campus):
            worker.run()
        for client in self.campus.clients:
            self.assertEqual(client.session.closed, 1)
        self.portals = sorted(sum((client.portals for client in self.campus.clients), []))
        return worker

    def test_every_course_is_read_with_its_own_session(self):
        self.scan()
        self.assertEqual(self.events["failed"], [])
        self.assertEqual(self.events["done"], [([],)])
        self.assertEqual(self.portals, ["primero", "segundo"])
        self.assertTrue(all(len(client.portals) <= 1 for client in self.campus.clients))
        self.assertEqual(len(pending_items(self.s)), 8)
        # Buscar no abre ninguna grabación: el permiso se pide al transcribirla.
        self.assertFalse([detail for client in self.campus.clients for detail in client.details])

    def test_choosing_a_course_visits_only_that_one(self):
        self.scan("segundo")
        self.assertEqual(self.portals, ["segundo"])
        self.assertEqual({item["course_id"] for item in pending_items(self.s)}, {"segundo"})
        self.assertEqual(self.events["courses_loaded"], [(COURSES,)])
        self.assertEqual(WorkLedger(self.s).course_choices(), COURSES)

    def test_a_course_that_left_the_term_never_becomes_all_courses(self):
        self.scan("retirado")
        self.assertEqual(self.portals, [])
        self.assertEqual(self.events["done"], [])
        self.assertIn("ya no está disponible", self.events["failed"][0][0])

    def test_one_broken_course_does_not_hide_the_others(self):
        self.scan()
        self.scan(broken=["primero"])
        ((problems,),) = self.events["done"]
        self.assertEqual(len(problems), 1)
        self.assertNotIn("secreto-sintetico", problems[0])
        self.assertEqual(len(pending_items(self.s)), 8)
        rows = {course["id"]: course["error"] for course in WorkLedger(self.s).courses()}
        self.assertTrue(rows["primero"])
        self.assertFalse(rows["segundo"])

    def test_a_course_without_zoom_is_not_a_problem_unless_it_had_classes(self):
        self.scan(without_zoom=["primero"])
        self.assertEqual(self.events["done"], [([],)])
        self.assertFalse(WorkLedger(self.s).overview()["partial"])  # Inicio no dice que algo falló
        self.scan()
        self.scan(without_zoom=["primero"])
        ((problems,),) = self.events["done"]
        self.assertIn("ya no aparece", problems[0])
        self.assertEqual(len(pending_items(self.s)), 8)

    def test_a_recording_without_a_date_is_reported_and_withdraws_nothing(self):
        self.scan()
        self.scan("primero", undated=True)
        ((problems,),) = self.events["done"]
        self.assertIn("sin una fecha válida", problems[0])
        self.assertEqual(len(pending_items(self.s)), 8)

    def test_an_expired_session_asks_to_sign_in_and_keeps_everything(self):
        self.scan()
        self.scan(logged_in=False)
        self.assertEqual(self.events["needs_login"], [()])
        self.assertEqual(self.events["done"], [])
        self.assertEqual(WorkLedger(self.s).course_choices(), COURSES)
        self.assertEqual(len(pending_items(self.s)), 8)

    def test_a_cancelled_search_keeps_what_was_already_saved(self):
        self.scan()
        worker = workers.ScanWorker(self.s)
        done = observe(worker.done)
        worker.cancel()
        with patch.object(bc, "BlackboardClient", Campus()):
            worker.run()
        self.assertEqual(done, [])
        self.assertEqual(len(pending_items(self.s)), 8)

    def test_zoom_hours_become_lima_hours_before_grouping_by_day(self):
        self.scan("primero", hour=1)
        self.assertEqual(pending_items(self.s)[0]["start_time"], "2026-03-31 20:00:00")

    def test_course_and_week_filters_intersect(self):
        self.scan()
        rows = pending_items(self.s, [("2026-04-02", "2026-04-03")], course_id="segundo")
        self.assertEqual(
            [(row["course_id"], row["start_time"][:10]) for row in rows],
            [("segundo", "2026-04-02"), ("segundo", "2026-04-03")],
        )

    def test_omitted_classes_stay_out_and_come_back_when_restored(self):
        self.scan("segundo")
        registry = Registry(self.s)
        registry.mark_skipped("segundo", "segundo-1", "Omitida")
        self.scan("segundo")
        self.assertEqual(len(pending_items(self.s)), 3)
        registry.restore(recording_key("segundo", "segundo-1"))
        self.assertEqual(len(pending_items(self.s)), 4)

    def test_choices_do_not_leak_into_another_term(self):
        WorkLedger(self.s).remember_courses(COURSES)
        self.s.term_start = "2026-08-24"
        self.assertEqual(WorkLedger(self.s).course_choices(), [])


class ZoomAccessTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def ask(self, meeting_id="segundo-2", **campus):
        self.campus = Campus(**campus)
        with patch.object(access, "BlackboardClient", self.campus):
            try:
                return access.zoom_access(self.s, "segundo", meeting_id, "clave", lambda _: None)
            finally:
                self.assertEqual([c.session.closed for c in self.campus.clients], [1])

    def test_it_opens_only_the_requested_recording(self):
        url, cookies = self.ask()
        self.assertEqual(url, "https://zoom.us/rec/play/sintetico")
        self.assertEqual(cookies, access.cookies_path(StateStore(self.s), "clave"))
        self.assertEqual(self.campus.clients[0].details, ["segundo-2"])

    def test_each_obstacle_says_what_to_do(self):
        with self.assertRaises(access.LoginNeeded):
            self.ask(logged_in=False)
        with self.assertRaisesRegex(bc.BlackboardError, "retirado"):
            self.ask("borrada")
        with self.assertRaisesRegex(bc.BlackboardError, "módulo de Zoom"):
            self.ask(without_zoom=["segundo"])


if __name__ == "__main__":
    unittest.main()
