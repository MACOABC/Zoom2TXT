"""La cola de la ventana: qué muestra, qué guarda y cuándo se retoma sola."""

import time
import unittest
from datetime import datetime
from unittest.mock import patch

import test_hardening as base
from ui_fixtures import FakeQueueWorker, class_item, observe

from zoom2txt import health
from zoom2txt.blackboard.registry import Registry
from zoom2txt.gui import queue_controller
from zoom2txt.gui.queue_controller import QueueController, entry_status
from zoom2txt.storage import StateStore
from zoom2txt.transcription import quota
from zoom2txt.workflow import LOCAL_ZONE


class QueueControllerTests(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.items = [class_item(number) for number in (1, 2, 3)]
        self.queue = self.make_queue()
        for name, module in (("missing_setup", queue_controller), ("pipeline_blockers", health)):
            change = patch.object(module, name, return_value=[])
            setattr(self, name, change.start())
            self.addCleanup(change.stop)

    tearDown = base.HardeningTests.tearDown

    def make_queue(self):
        queue = QueueController(self.s, make_worker=FakeQueueWorker)
        self.addCleanup(queue.deleteLater)
        self.addCleanup(queue._timer.stop)
        return queue

    def states(self, queue=None):
        return [entry.state for entry in (queue or self.queue).entries]

    # ── Tanda ─────────────────────────────────────────────────────
    def test_a_batch_shows_each_class_and_ends_once(self):
        finished, ready = observe(self.queue.finished), observe(self.queue.class_ready)
        self.assertEqual(self.queue.add(self.items[:2] + self.items[:1]), 2)
        worker = self.queue._worker
        self.assertEqual(worker.calls, ["start"])
        worker.item_started.emit(0)
        worker.stage.emit(2)
        worker.progress.emit(2, 0.5, "tramo 2 de 4")
        self.assertEqual(self.queue.position(), (1, 2))
        self.assertEqual(entry_status(self.queue.entries[0], self.queue.step), ("Transcribiendo", "info"))
        self.assertAlmostEqual(self.queue.batch_progress(), (0.45 + 0.25) / 2)
        worker.progress.emit(1, 0.9, "aviso atrasado")
        self.assertEqual(self.queue.step_detail, "tramo 2 de 4")
        worker.item_finished.emit(0, "done", "D:/TXT/uno.txt")
        worker.finish(1, "failed", "Sin audio")
        worker.all_done.emit(1, 1)
        self.assertEqual(self.states(), ["done", "failed"])
        self.assertEqual(self.queue.entries[1].detail, "Sin audio")
        self.assertEqual(ready, [("Clase de prueba 1", "D:/TXT/uno.txt")])
        self.assertEqual(finished, [(1, 1)])
        self.assertFalse(self.queue.running())
        self.assertEqual(self.queue.unfinished(), [self.items[1]])

    def test_a_class_in_the_queue_is_not_repeated_and_new_ones_join(self):
        self.queue.add(self.items[:1])
        worker = self.queue._worker
        self.assertEqual(self.queue.add(self.items[:2]), 1)
        self.assertEqual(worker.items, self.items[:2])
        self.assertEqual(self.states(), ["queued", "queued"])

    def test_a_class_added_at_the_last_moment_starts_the_next_batch(self):
        finished = observe(self.queue.finished)
        self.queue.add(self.items[:1])
        first = self.queue._worker
        first.finish(0)
        first.accepting = False
        self.queue.add(self.items[1:2])
        first.all_done.emit(1, 0)
        self.assertIsNot(self.queue._worker, first)
        self.assertEqual(self.queue._worker.items, self.items[1:2])
        self.assertEqual(finished, [])
        self.queue._worker.finish(0)
        self.queue._worker.all_done.emit(1, 0)
        self.assertEqual(finished, [(1, 0)])

    def test_a_batch_that_dies_leaves_its_classes_paused(self):
        self.queue.add(self.items[:2])
        self.queue._worker.item_started.emit(0)
        self.queue._worker.all_done.emit(0, 0)
        self.assertEqual(self.states(), ["paused", "paused"])
        self.assertEqual(self.queue.unfinished(), self.items[:2])

    def test_removing_a_class_keeps_the_others(self):
        self.queue.add(self.items)
        worker = self.queue._worker
        worker.item_started.emit(0)
        self.queue.discard(self.items[0]["job_key"])  # en proceso: hay que pausarla antes
        self.queue.discard(self.items[1]["job_key"])
        self.assertIn(("skip", 1), worker.calls)
        self.assertEqual([entry.item for entry in self.queue.entries], [self.items[0], self.items[2]])

    def test_what_was_removed_does_not_count_in_the_progress(self):
        self.queue.add(self.items)
        worker = self.queue._worker
        worker.finish(0, "failed", "Sin audio")
        worker.item_started.emit(1)
        worker.stage.emit(3)
        self.queue.discard(self.items[2]["job_key"])
        self.assertEqual(self.queue.position(), (2, 2))
        self.assertAlmostEqual(self.queue.batch_progress(), 1.95 / 2)
        self.queue.add(self.items[:1])  # otro intento: ocupa el lugar del anterior
        self.assertEqual(self.queue.position(), (1, 2))

    def test_a_class_removed_at_the_last_moment_does_not_start(self):
        self.queue.add(self.items[:1])
        worker = self.queue._worker
        worker.finish(0)
        worker.accepting = False
        self.queue.add(self.items[1:2])
        self.queue.discard(self.items[1]["job_key"])
        worker.all_done.emit(1, 0)
        self.assertFalse(self.queue.running())

    def test_pausing_and_retrying_reach_the_running_batch(self):
        self.queue.add(self.items[:1])
        worker = self.queue._worker
        worker.waiting.emit(30, "Sin conexión")
        self.assertEqual(self.queue.waiting, (30, "Sin conexión"))
        self.queue.retry_now()
        worker.waiting.emit(0, "")
        self.assertIsNone(self.queue.waiting)
        self.queue.pause()
        self.assertTrue(self.queue.pausing)
        self.assertEqual(worker.calls, ["start", "retry_now", "cancel"])
        worker.finish(0, "pending")
        worker.all_done.emit(0, 0)
        self.assertFalse(self.queue.pausing)
        self.assertEqual(self.states(), ["paused"])

    def test_the_running_batch_keeps_its_own_settings(self):
        self.queue.add(self.items[:1])
        self.s.txt_time_marks = not self.s.txt_time_marks
        self.assertNotEqual(self.queue._worker.settings.txt_time_marks, self.s.txt_time_marks)

    # ── Lo guardado en disco ──────────────────────────────────────
    def test_unfinished_classes_survive_a_restart_in_pause_and_encrypted(self):
        link = {
            "job_key": "c" * 24,
            "name": "Enlace pegado",
            "play_url": "https://zoom.us/rec/play/privado",
            "password": "contraseña-sintética",
        }
        self.queue.add([*self.items[:2], link])
        self.queue._worker.finish(0, "done", "D:/TXT/uno.txt")
        saved = self.queue._file()
        self.assertTrue(saved.is_file())
        self.assertNotIn(b"contrase", saved.read_bytes())
        self.assertNotIn(b"zoom.us", saved.read_bytes())
        again = self.make_queue()
        again.restore()
        self.assertEqual([entry.item for entry in again.entries], [self.items[1], link])
        self.assertEqual(self.states(again), ["paused", "paused"])
        self.assertFalse(again.running())

    def test_a_class_finished_elsewhere_does_not_come_back(self):
        self.queue.add(self.items[:2])
        txt = self.root / "lista.txt"
        txt.write_text("Texto sintético.", encoding="utf-8")
        Registry(self.s).mark_done("curso-prueba", "reunion-1", "Clase", txt)
        StateStore(self.s).put("job", self.items[1]["job_key"], status="done", txt=str(txt))
        again = self.make_queue()
        again.restore()
        self.assertEqual(again.entries, [])

    def test_a_finished_batch_leaves_nothing_on_disk(self):
        self.queue.add(self.items[:1])
        self.queue._worker.finish(0)
        self.queue._worker.all_done.emit(1, 0)
        self.assertFalse(self.queue._file().exists())

    def test_a_damaged_file_opens_an_empty_queue(self):
        path = self.queue._file()
        path.parent.mkdir(parents=True, exist_ok=True)
        for content in (b"", b"no es json", b"{}"):
            with self.subTest(content=content):
                path.write_bytes(content)
                again = self.make_queue()
                again.restore()
                self.assertEqual(again.entries, [])

    def test_each_account_has_its_own_queue(self):
        self.queue.add(self.items[:1])
        self.queue._worker.finish(0, "pending")
        self.queue._worker.all_done.emit(0, 0)
        self.queue.schedule_resume(time.time() + 60)
        account = self.s.zoom_user
        self.s.zoom_user = "otra-persona"
        self.queue.settings_changed()
        self.assertEqual(self.queue.entries, [])
        self.assertEqual(self.queue.resume_at, 0)
        self.s.zoom_user = account
        self.queue.settings_changed()
        self.assertEqual([entry.item for entry in self.queue.entries], self.items[:1])

    # ── Espera por la cuota ───────────────────────────────────────
    def pause_for_quota(self, resume_at=1000.0):
        self.queue.add(self.items[:2])
        worker = self.queue._worker
        worker.finish(0, "pending", "Cuota")
        worker.item_finished.emit(1, "pending", "")
        worker.quota_paused.emit(self.items[:2], resume_at)
        worker.all_done.emit(0, 0)

    def test_it_resumes_exactly_once_after_the_renewal(self):
        logs = observe(self.queue.log)
        until = 1_800_123_456.0
        self.pause_for_quota(until)
        clock = datetime.fromtimestamp(until, LOCAL_ZONE).strftime("%H:%M")
        self.assertTrue(any(clock in text and "Lima" in text for (text,) in logs))
        self.assertTrue(self.queue._timer.isActive())
        self.assertFalse(self.queue.check_resume(now=until - 1))
        self.assertFalse(self.queue.running())
        self.assertTrue(self.queue.check_resume(now=until + 1))
        self.assertEqual(self.queue._worker.items, self.items[:2])
        self.assertFalse(self.queue.check_resume(now=until + 1))
        self.assertFalse(self.queue._timer.isActive())

    def test_it_waits_for_a_click_if_the_student_prefers_that(self):
        self.s.auto_resume_quota = False
        self.pause_for_quota()
        self.assertEqual(self.queue.resume_at, 0)
        self.assertFalse(self.queue.check_resume(now=2000))

    def test_if_the_quota_is_still_exhausted_it_waits_for_the_recorded_hour(self):
        now = time.time()
        for model in quota.active_ladder():
            StateStore(self.s).put("gemini_quota", model, until=now + 3600)
        self.pause_for_quota(now - 1)
        self.assertFalse(self.queue.check_resume(now=now))
        self.assertAlmostEqual(self.queue.resume_at, now + 3600, delta=1)
        self.assertTrue(self.queue._timer.isActive())

    def test_missing_setup_or_a_blocked_folder_cancels_the_wait(self):
        for blocker in (self.missing_setup, self.pipeline_blockers):
            with self.subTest(blocker=blocker):
                self.pause_for_quota()
                blocker.return_value = ["algo por corregir"]
                self.assertFalse(self.queue.check_resume(now=2000))
                self.assertEqual(self.queue.resume_at, 0)
                self.assertFalse(self.queue.running())
                blocker.return_value = []

    def test_pausing_cancels_the_wait(self):
        self.pause_for_quota()
        self.queue.pause()
        self.assertEqual(self.queue.resume_at, 0)
        self.assertFalse(self.queue.check_resume(now=2000))

    def test_the_wait_ends_when_there_is_nothing_left_to_wait_for(self):
        def remove_them():
            for item in self.items[:2]:
                self.queue.discard(item["job_key"])

        def continue_by_hand():
            self.queue.add(self.items[:2])

        def prefer_a_click():
            self.s.auto_resume_quota = False
            self.queue.settings_changed()

        for action in (remove_them, continue_by_hand, prefer_a_click):
            with self.subTest(action=action.__name__):
                self.queue = self.make_queue()
                self.pause_for_quota(time.time() + 3600)
                self.assertTrue(self.queue.resume_at)
                action()
                self.assertEqual(self.queue.resume_at, 0)
                self.assertFalse(self.queue._timer.isActive())

    def test_the_wait_is_programmed_again_after_a_restart(self):
        until = time.time() + 3600
        for model in quota.active_ladder():
            StateStore(self.s).put("gemini_quota", model, until=until)
        self.pause_for_quota(until)
        again = self.make_queue()
        again.restore()
        self.assertAlmostEqual(again.resume_at, until, delta=5)


if __name__ == "__main__":
    unittest.main()
