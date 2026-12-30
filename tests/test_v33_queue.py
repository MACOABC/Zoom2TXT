"""T13 · Admisión concurrente, final de la tanda y recuperación sin red."""

import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_hardening as base
from PySide6.QtCore import Qt
from v33_ui_fixtures import class_item

from zoom2txt.blackboard.client import BlackboardClient
from zoom2txt.gui import workers
from zoom2txt.storage import StateStore
from zoom2txt.transcription import gemini_client, quota


def observe(signal):
    events = []
    # También captura las emisiones de run() desde el hilo de la carrera.
    signal.connect(lambda *args: events.append(args), Qt.ConnectionType.DirectConnection)
    return events


class QueueTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_quota_closes_each_index_once_and_emits_the_ordered_batch(self):
        items = [class_item(i) for i in (1, 2, 3)]
        worker = workers.QueueWorker(items, "", self.s)
        paused = observe(worker.quota_paused)
        finished = observe(worker.item_finished)
        done = observe(worker.all_done)
        with patch.object(workers, "run_pipeline", side_effect=quota.GeminiDailyQuota("Cuota")) as run:
            worker.run()
        run.assert_called_once()
        self.assertEqual(len(paused), 1)
        self.assertEqual(paused[0][0], items)
        self.assertIsInstance(paused[0][1], float)
        self.assertGreater(paused[0][1], time.time())
        self.assertCountEqual(finished, [(0, ""), (1, ""), (2, "")])
        self.assertEqual(done, [(0, 0)])

    def test_quota_uses_recorded_renewal_for_the_two_models(self):
        until = time.time() + 3600
        store = StateStore(self.s)
        for model in quota.active_ladder():
            store.put("gemini_quota", model, until=until)
        worker = workers.QueueWorker([class_item()], "", self.s)
        paused = observe(worker.quota_paused)
        with patch.object(workers, "run_pipeline", side_effect=quota.GeminiDailyQuota("Cuota")):
            worker.run()
        self.assertEqual(len(paused), 1)
        self.assertAlmostEqual(paused[0][1], until, delta=5)

    def test_interrupt_auth_and_unavailability_stop_before_the_second_class(self):
        for error, failures in (
            (InterruptedError("Pausa"), 0),
            (gemini_client.GeminiAuthError("Clave inválida"), 1),
            (gemini_client.GeminiUnavailable("Servicio caído"), 0),
        ):
            with self.subTest(error=type(error).__name__):
                worker = workers.QueueWorker([class_item(1), class_item(2)], "", self.s)
                done = observe(worker.all_done)
                logs = observe(worker.log)
                with patch.object(workers, "run_pipeline", side_effect=error) as run:
                    worker.run()
                run.assert_called_once()
                self.assertEqual(done, [(0, failures)])
                if isinstance(error, gemini_client.GeminiUnavailable):
                    self.assertIn("La tanda se detiene", "\n".join(msg for (msg,) in logs))

    def test_cancel_during_pipeline_does_not_count_as_a_failure(self):
        worker = workers.QueueWorker([class_item(1), class_item(2)], "", self.s)
        done = observe(worker.all_done)

        def cancel(*args, **kwargs):
            worker.cancel()
            return None, None

        with patch.object(workers, "run_pipeline", side_effect=cancel) as run:
            worker.run()
        run.assert_called_once()
        self.assertEqual(done, [(0, 0)])

    def test_accepted_class_runs_before_all_done_and_late_enqueue_is_rejected(self):
        items = [class_item(1), class_item(2)]
        worker = workers.QueueWorker(items[:1], "", self.s)
        finished = observe(worker.item_finished)
        enqueued = observe(worker.item_enqueued)
        events = []
        accepted = []
        worker.all_done.connect(lambda ok, failed: events.append((ok, failed)))
        txt = self.root / "clase.txt"
        txt.write_text("Texto sintético.", encoding="utf-8")

        def add_during_run(*args, job_key, **kwargs):
            events.append(job_key)
            if job_key == items[0]["job_key"]:
                accepted.append(worker.enqueue(items[1:], 1))
            return txt, None

        with patch.object(workers, "run_pipeline", side_effect=add_during_run):
            worker.run()
        self.assertEqual(accepted, [1])
        self.assertEqual(events, [items[0]["job_key"], items[1]["job_key"], (2, 0)])
        self.assertCountEqual(finished, [(0, str(txt)), (1, str(txt))])
        self.assertEqual(worker.enqueue([class_item(3)], 2), 0)
        self.assertEqual(enqueued, [(1, items[1]["name"])])

    def test_accepted_class_is_retained_if_quota_fails_in_the_first_class(self):
        items = [class_item(1), class_item(2)]
        worker = workers.QueueWorker(items[:1], "", self.s)
        paused = observe(worker.quota_paused)
        finished = observe(worker.item_finished)
        accepted = []

        def add_and_stop(*args, **kwargs):
            accepted.append(worker.enqueue(items[1:], 1))
            raise quota.GeminiDailyQuota("Cuota")

        with patch.object(workers, "run_pipeline", side_effect=add_and_stop):
            worker.run()
        self.assertEqual(accepted, [1])
        self.assertEqual([pending for pending, _ in paused], [items])
        self.assertCountEqual(finished, [(0, ""), (1, "")])

    def test_racing_admission_and_quota_agree_on_items_and_signals(self):
        items = [class_item(1), class_item(2)]
        worker = workers.QueueWorker(items[:1], "", self.s)
        paused = observe(worker.quota_paused)
        finished = observe(worker.item_finished)
        enqueued = observe(worker.item_enqueued)
        started = observe(worker.item_started)
        done = observe(worker.all_done)
        barrier = threading.Barrier(2, timeout=5)

        def quota_at_barrier(*args, **kwargs):
            barrier.wait()
            raise quota.GeminiDailyQuota("Cuota")

        with patch.object(workers, "run_pipeline", side_effect=quota_at_barrier):
            thread = threading.Thread(target=worker.run, daemon=True)
            thread.start()
            try:
                barrier.wait()
                accepted = worker.enqueue(items[1:], 1)
            finally:
                thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertIn(accepted, (0, 1))
        expected = items[: 1 + accepted]
        self.assertEqual([pending for pending, _ in paused], [expected])
        self.assertEqual(enqueued, [(1, items[1]["name"])] if accepted else [])
        self.assertEqual(started, [(0, items[0]["name"])])
        self.assertCountEqual(finished, [(i, "") for i in range(len(expected))])
        self.assertEqual(done, [(0, 0)])

    def test_recovery_without_a_private_file_passes_an_empty_url(self):
        item = class_item()
        job = StateStore(self.s).put("job", item["job_key"], name=item["name"])
        worker = workers.RecoveryWorker(self.s, job)
        results = observe(worker.result)
        with (
            patch.object(workers, "run_pipeline", return_value=(None, None)) as run,
            patch("zoom2txt.auth.credentials.get_zoom_password", return_value=""),
        ):
            worker.run()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "")
        self.assertEqual(results, [("Trabajo pendiente; consulta Historial para continuar.",)])

    def test_material_download_closes_the_client_session(self):
        with patch("zoom2txt.blackboard.client.BlackboardClient", spec=BlackboardClient) as client:
            worker = workers.MaterialDownloadWorker(self.s, [])
            session = client.return_value.session = Mock()
            worker.run()
        session.close.assert_called_once_with()
