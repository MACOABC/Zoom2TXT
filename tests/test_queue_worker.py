"""La tanda: orden, cortes de red, cuota agotada, pausas y clases que llegan tarde."""

import threading
import time
import unittest
from unittest.mock import patch

import requests
import test_hardening as base
from ui_fixtures import class_item, observe

from zoom2txt.blackboard.access import LoginNeeded
from zoom2txt.blackboard.registry import Registry
from zoom2txt.gui import queue_worker
from zoom2txt.gui.queue_worker import QueueWorker
from zoom2txt.storage import StateStore, digest
from zoom2txt.transcription import quota
from zoom2txt.transcription.gemini_client import GeminiAuthError, GeminiUnavailable
from zoom2txt.transcription.quota import GeminiDailyQuota


class QueueWorkerTests(unittest.TestCase):
    def setUp(self):
        base.HardeningTests.setUp(self)
        self.items = [class_item(number) for number in (1, 2, 3)]
        self.txt = self.root / "clase.txt"
        self.txt.write_text("Texto sintético.", encoding="utf-8")
        # Ningún caso espera de verdad: las pausas duran un instante.
        for name, value in (("OFFLINE_PAUSES", (0.01, 0.02)), ("BUSY_PAUSES", (0.01,))):
            change = patch.object(queue_worker, name, value)
            change.start()
            self.addCleanup(change.stop)

    tearDown = base.HardeningTests.tearDown

    def run_batch(self, items, effect):
        """Corre la tanda con este doble del pipeline y guarda todo lo que avisó."""
        worker = QueueWorker(items, self.s)
        self.events = {
            name: observe(getattr(worker, name))
            for name in (
                "log",
                "item_started",
                "item_finished",
                "waiting",
                "quota_paused",
                "login_needed",
                "all_done",
            )
        }
        with patch.object(queue_worker, "run_pipeline", side_effect=effect) as run:
            worker.run()
        self.messages = "\n".join(text for (text,) in self.events["log"])
        return run

    def finished(self):
        return [(index, state) for index, state, _ in self.events["item_finished"]]

    def test_every_class_is_processed_in_order_and_registered(self):
        run = self.run_batch(self.items, lambda *a, **k: self.txt)
        self.assertEqual(
            [call.kwargs["job_key"] for call in run.call_args_list],
            [item["job_key"] for item in self.items],
        )
        self.assertEqual(self.finished(), [(0, "done"), (1, "done"), (2, "done")])
        self.assertEqual(self.events["all_done"], [(3, 0)])
        registry = Registry(self.s)
        self.assertTrue(all(registry.is_processed("curso-prueba", i["meeting_id"]) for i in self.items))

    def test_a_class_with_problems_does_not_block_the_others(self):
        def effect(*args, job_key, **kwargs):
            if job_key == self.items[0]["job_key"]:
                raise RuntimeError("Respuesta sintética inválida")
            return self.txt

        self.run_batch(self.items, effect)
        self.assertEqual(self.finished(), [(0, "failed"), (1, "done"), (2, "done")])
        self.assertEqual(self.events["all_done"], [(2, 1)])
        self.assertIn("Clase de prueba 1: Respuesta sintética inválida", self.messages)

    def test_quota_keeps_the_ordered_batch_and_says_when_it_can_continue(self):
        until = time.time() + 3600
        store = StateStore(self.s)
        for model in quota.active_ladder():
            store.put("gemini_quota", model, until=until)
        run = self.run_batch(self.items, GeminiDailyQuota("Se agotó la cuota gratuita diaria"))
        run.assert_called_once()
        ((held, resume_at),) = self.events["quota_paused"]
        self.assertEqual(held, self.items)
        self.assertAlmostEqual(resume_at, until, delta=5)
        self.assertEqual(self.finished(), [(0, "pending"), (1, "pending"), (2, "pending")])
        self.assertEqual(self.events["item_started"], [(0,)])
        self.assertEqual(self.events["all_done"], [(0, 0)])
        self.assertIn("cuota gratuita diaria", self.messages)

    def test_without_a_recorded_renewal_the_next_pacific_midnight_is_used(self):
        self.run_batch(self.items[:1], GeminiDailyQuota("Cuota"))
        ((_, resume_at),) = self.events["quota_paused"]
        self.assertGreater(resume_at, time.time())
        self.assertLess(resume_at, time.time() + 25 * 3600)

    def test_without_quota_a_finished_class_is_still_closed(self):
        ready = self.items[1]
        StateStore(self.s).put(
            "job", ready["job_key"], txt=str(self.txt), txt_hash=digest(self.txt)
        )

        def effect(*args, job_key, **kwargs):
            if job_key == ready["job_key"]:
                return self.txt
            raise GeminiDailyQuota("Cuota")

        run = self.run_batch(self.items, effect)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.finished(), [(0, "pending"), (1, "done"), (2, "pending")])
        ((held, _),) = self.events["quota_paused"]
        self.assertEqual(held, [self.items[0], self.items[2]])
        self.assertEqual(self.events["all_done"], [(1, 0)])

    def test_a_short_network_cut_retries_the_same_class(self):
        for error in (
            requests.ConnectionError("sin red"),
            GeminiUnavailable("Google no responde", offline=True),
            GeminiUnavailable("Google está saturado"),
        ):
            with self.subTest(error=str(error)):
                run = self.run_batch(self.items[:1], [error, error, self.txt])
                self.assertEqual(run.call_count, 3)
                self.assertEqual(self.finished(), [(0, "done")])
                self.assertEqual(self.events["waiting"][-1], (0, ""))
                Registry(self.s).restore(self.items[0]["job_key"])

    def test_a_long_outage_stops_the_batch_without_marking_failures(self):
        with patch.object(queue_worker, "MAX_WAIT", 0.03):
            run = self.run_batch(self.items, GeminiUnavailable("Servicio caído"))
        self.assertGreater(run.call_count, 1)
        self.assertEqual(self.finished(), [(0, "pending"), (1, "pending"), (2, "pending")])
        self.assertEqual(self.events["quota_paused"], [])
        self.assertEqual(self.events["all_done"], [(0, 0)])
        self.assertIn("La tanda se detiene", self.messages)

    def test_a_rejected_key_stops_before_the_second_class(self):
        run = self.run_batch(self.items, GeminiAuthError("Clave inválida"))
        run.assert_called_once()
        self.assertEqual(self.finished(), [(0, "failed"), (1, "pending"), (2, "pending")])
        self.assertEqual(self.events["all_done"], [(0, 1)])

    def test_an_expired_session_hands_back_the_classes_to_reconnect(self):
        run = self.run_batch(self.items, LoginNeeded("Tu sesión de Blackboard venció."))
        run.assert_called_once()
        self.assertEqual(self.events["login_needed"], [(self.items,)])
        self.assertEqual(self.events["all_done"], [(0, 0)])

    def test_pausing_during_a_class_is_not_a_failure(self):
        for outcome in ("vacío", "interrumpida"):
            with self.subTest(outcome=outcome):
                worker = QueueWorker(self.items, self.s)
                done, finished = observe(worker.all_done), observe(worker.item_finished)

                def stop(*args, worker=worker, outcome=outcome, **kwargs):
                    worker.cancel()
                    if outcome == "interrumpida":
                        raise InterruptedError("Pausa")

                with patch.object(queue_worker, "run_pipeline", side_effect=stop) as run:
                    worker.run()
                run.assert_called_once()
                self.assertEqual([state for _, state, _ in finished], ["pending"] * 3)
                self.assertEqual(done, [(0, 0)])

    def test_pausing_cuts_a_long_wait_short(self):
        worker = QueueWorker(self.items[:1], self.s)
        waiting, done = threading.Event(), observe(worker.all_done)
        worker.waiting.connect(lambda *_: waiting.set())
        with (
            patch.object(queue_worker, "OFFLINE_PAUSES", (600,)),
            patch.object(
                queue_worker, "run_pipeline", side_effect=requests.ConnectionError("sin red")
            ),
        ):
            thread = threading.Thread(target=worker.run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5
            while not waiting.is_set() and time.monotonic() < deadline:
                base.APP.processEvents()
                time.sleep(0.005)
            worker.cancel()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(done, [(0, 0)])

    def test_a_class_added_while_running_is_processed_before_the_end(self):
        worker = QueueWorker(self.items[:1], self.s)
        finished, done, accepted = observe(worker.item_finished), observe(worker.all_done), []

        def add(*args, job_key, **kwargs):
            if job_key == self.items[0]["job_key"]:
                accepted.append(worker.enqueue(self.items[1:]))
            return self.txt

        with patch.object(queue_worker, "run_pipeline", side_effect=add):
            worker.run()
        self.assertEqual(accepted, [True])
        self.assertEqual([index for index, _, _ in finished], [0, 1, 2])
        self.assertEqual(done, [(3, 0)])
        self.assertFalse(worker.enqueue([class_item(4)]))

    def test_a_class_added_again_after_failing_gets_another_try(self):
        """Por ejemplo, un enlace al que se le corrigió la contraseña."""
        link = {"job_key": "b" * 24, "name": "Enlace", "play_url": "https://zoom.us/rec/play/x"}
        worker = QueueWorker([link | {"password": "mal escrita"}, self.items[0]], self.s)
        finished, done = observe(worker.item_finished), observe(worker.all_done)

        def effect(url, password, *args, **kwargs):
            if password == "mal escrita":
                raise RuntimeError("Contraseña incorrecta")
            if not url:  # ya va por la segunda clase
                worker.enqueue([link | {"password": "corregida"}])
            return self.txt

        with patch.object(queue_worker, "run_pipeline", side_effect=effect):
            worker.run()
        self.assertEqual([state for _, state, _ in finished], ["failed", "done", "done"])
        self.assertEqual(done, [(2, 0)])

    def test_a_class_added_before_the_quota_ends_is_kept_too(self):
        worker = QueueWorker(self.items[:1], self.s)
        paused = observe(worker.quota_paused)

        def add_and_stop(*args, **kwargs):
            worker.enqueue(self.items[1:])
            raise GeminiDailyQuota("Cuota")

        with patch.object(queue_worker, "run_pipeline", side_effect=add_and_stop):
            worker.run()
        self.assertEqual([held for held, _ in paused], [self.items])

    def test_a_removed_class_never_starts(self):
        worker = QueueWorker(self.items, self.s)
        worker.skip(1)
        started = observe(worker.item_started)
        with patch.object(queue_worker, "run_pipeline", return_value=self.txt):
            worker.run()
        self.assertEqual(started, [(0,), (2,)])

    def test_a_class_already_registered_costs_nothing(self):
        item = self.items[0]
        Registry(self.s).mark_done(item["course_id"], item["meeting_id"], item["name"], self.txt)
        run = self.run_batch([item], RuntimeError("no debe llamarse"))
        run.assert_not_called()
        self.assertEqual(self.events["item_finished"], [(0, "done", str(self.txt))])

    def test_own_files_and_loose_links_do_not_go_through_blackboard(self):
        own = {"job_key": "a" * 24, "name": "Mi audio", "source": "local", "video": "D:/a.mp3"}
        link = {
            "job_key": "b" * 24,
            "name": "Enlace",
            "play_url": "https://zoom.us/rec/play/x",
            "password": "clave-sintética",
        }
        run = self.run_batch([own, link], lambda *a, **k: self.txt)
        first, second = run.call_args_list
        self.assertEqual((first.args[0], first.args[1]), ("", ""))
        self.assertEqual((second.args[0], second.args[1]), (link["play_url"], link["password"]))
        self.assertIsNone(first.kwargs["access"])
        self.assertIsNone(second.kwargs["access"])
        self.assertEqual(StateStore(self.s).get("job", own["job_key"])["source"], "local")
        self.assertEqual(Registry(self.s).records(), [])

    def test_an_unexpected_failure_still_ends_the_batch(self):
        with patch.object(queue_worker, "StateStore", side_effect=OSError("disco lleno")):
            self.run_batch(self.items, lambda *a, **k: self.txt)
        self.assertEqual(self.events["all_done"], [(0, 0)])
        self.assertIn("La cola se detuvo", self.messages)


if __name__ == "__main__":
    unittest.main()
