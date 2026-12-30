"""T16 · Recuperar desde la cola, el historial y el arranque con datos locales."""

import hashlib
import json
import os
import sys
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import DEFAULT, patch

import test_hardening as base
from PySide6 import QtWidgets
from PySide6.QtCore import QTimer
from v33_cache_fixtures import write_cache
from v33_ui_fixtures import class_item, save_inventory, window_for

import main as entrypoint
from zoom2txt import config, work_items
from zoom2txt.blackboard.registry import Registry
from zoom2txt.core import pipeline
from zoom2txt.gui import main_window, setup_wizard, workers
from zoom2txt.gui.health_view import HealthView
from zoom2txt.storage import StateStore
from zoom2txt.transcription import gemini_engine as ge

TEXTS = ["Primera parte de la clase sintética.", "Segunda parte con un ejemplo distinto."]


@contextmanager
def local_services():
    with (
        patch.object(
            pipeline, "descargar_zoom", side_effect=AssertionError("Descarga inesperada")
        ) as download,
        patch.object(
            pipeline, "transcribir_con_gemini", side_effect=AssertionError("Pedido inesperado")
        ) as transcribe,
        patch("zoom2txt.rag_engine.auto_ingest_transcript"),
    ):
        yield
        download.assert_not_called()
        transcribe.assert_not_called()


@contextmanager
def startup_event_loop(on_ready):
    # Reutiliza la QApplication de la suite, sin iniciar QtWebEngine ni un bucle bloqueante.
    with (
        patch.dict(
            sys.modules, {"PySide6.QtWebEngineWidgets": ModuleType("PySide6.QtWebEngineWidgets")}
        ),
        patch.object(sys, "argv", ["main.py"]),
        patch.object(
            QtWidgets, "QApplication", wraps=QtWidgets.QApplication, return_value=base.APP
        ),
        patch.object(base.APP, "exec", side_effect=on_ready) as event_loop,
        patch.object(entrypoint, "install_exception_handler"),
    ):
        yield event_loop


class LocalCloseTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def saved_class(self, number=1):
        item = class_item(number)
        source = hashlib.sha256(b"video sintetico ya retirado").hexdigest()
        StateStore(self.s).put(
            "job",
            item["job_key"],
            course_id=item["course_id"],
            meeting_id=item["meeting_id"],
            name=item["name"],
            display_name=item["name"],
            status="transcribing",
            video_hash=source,
        )
        folder, _ = write_cache(self.s, item["job_key"], TEXTS, source=source)
        return item, folder

    def assert_completed(self, item, folder):
        job = StateStore(self.s).get("job", item["job_key"])
        self.assertEqual(job["status"], "done", job.get("error"))
        text = Path(job["txt"]).read_text(encoding="utf-8")
        self.assertIn(TEXTS[0], text)
        self.assertIn(TEXTS[1], text)
        self.assertLess(text.index(TEXTS[0]), text.index(TEXTS[1]))
        self.assertTrue(Registry(self.s).is_processed(item["course_id"], item["meeting_id"]))
        self.assertFalse(folder.exists())

    def test_queue_finishes_a_cached_class_without_media_key_or_private_file(self):
        item, folder = self.saved_class()
        worker = workers.QueueWorker([item], "", self.s)
        results = []
        worker.all_done.connect(lambda ok, failed: results.append((ok, failed)))
        with local_services(), patch.object(pipeline, "load_gemini_api_key", return_value=""):
            worker.run()
        self.assertEqual(results, [(1, 0)])
        self.assert_completed(item, folder)

    def test_history_recovery_uses_the_same_local_completion(self):
        item, folder = self.saved_class()
        job = StateStore(self.s).get("job", item["job_key"])
        worker = workers.RecoveryWorker(self.s, job)
        results = []
        worker.result.connect(results.append)
        with (
            local_services(),
            patch.object(pipeline, "load_gemini_api_key", return_value=""),
            patch(
                "zoom2txt.auth.credentials.get_zoom_password",
                side_effect=AssertionError("El cierre no requiere el llavero"),
            ),
        ):
            worker.run()
        self.assertEqual(results, ["Transcripción recuperada."])
        self.assert_completed(item, folder)

    def test_local_selection_skips_credentials_and_health_checks(self):
        item, _ = self.saved_class()
        with (
            window_for(self.s) as window,
            patch.object(window, "_selected_for_queue", return_value=[(0, item)]),
            patch.object(window, "_ensure_credentials", side_effect=AssertionError("Credenciales")),
            patch.object(window, "_ensure_pipeline_health", side_effect=AssertionError("Estado")),
            patch.object(main_window, "SetupWizard", side_effect=AssertionError("Asistente")),
            patch.object(window, "_launch_queue") as launch,
        ):
            window._process_queue()
            launch.assert_called_once_with([item], "")

    def test_a_class_without_cache_still_checks_credentials(self):
        item = class_item()
        with (
            window_for(self.s) as window,
            patch.object(window, "_selected_for_queue", return_value=[(0, item)]),
            patch.object(window, "_ensure_credentials", return_value=None) as credentials,
            patch.object(window, "_launch_queue") as launch,
        ):
            window._process_queue()
            credentials.assert_called_once_with()
            launch.assert_not_called()

    def test_quota_in_a_mixed_batch_finishes_local_work_and_preserves_remote_order(self):
        local, folder = self.saved_class(2)
        first, last = class_item(1), class_item(3)
        for item in (first, last):
            item["play_url"] = f"https://campus.zoom.us/rec/play/{item['meeting_id']}"
        store = StateStore(self.s)
        for model in ge.active_ladder():
            store.put("gemini_quota", model, until=time.time() + 3600)
        worker = workers.QueueWorker([first, local, last], "", self.s)
        pending, done, finished = [], [], []
        worker.quota_paused.connect(lambda items, _: pending.append(items))
        worker.all_done.connect(lambda ok, failed: done.append((ok, failed)))
        worker.item_finished.connect(lambda index, txt: finished.append((index, txt)))
        with (
            local_services(),
            patch.object(pipeline, "load_gemini_api_key", return_value="clave-ficticia-123"),
        ):
            worker.run()
        self.assertEqual(done, [(1, 0)])
        self.assertEqual(pending, [[first, last]])
        self.assertCountEqual([i for i, _ in finished], [0, 1, 2])
        self.assertTrue(dict(finished)[1])
        self.assert_completed(local, folder)

    def test_configured_profile_reopens_and_completes_with_an_unreadable_private_file(self):
        self.s.blackboard_url = "https://example.invalid"
        self.s.wizard_done = True
        self.s.save()
        item, folder = self.saved_class()
        save_inventory(self.s, [item])
        store = StateStore(self.s)
        private = self.root / "jobs" / store.namespace / (item["job_key"] + ".json")
        private.parent.mkdir(parents=True, exist_ok=True)
        private.write_text(
            json.dumps({"zoom2txt_encrypted": 1, "payload": "AAAA"}), encoding="utf-8"
        )
        windows = []
        window_class = main_window.MainWindow
        startup_callbacks = []

        def schedule(delay_ms, callback):
            if delay_ms == 0:
                startup_callbacks.append(callback)

        def make_window(settings):
            window = window_class(settings)
            windows.append(window)
            return window

        def process_saved_selection():
            # La ventana y la tabla son las que creó main(), con Settings.load() y su SQLite.
            window = windows[0]
            self.assertTrue(window.isVisible())
            for callback in startup_callbacks.copy():
                callback()
            self.assertEqual(
                [i["job_key"] for _, i in window._selected_for_queue()], [item["job_key"]]
            )
            window.home.continue_button.click()
            self.assertTrue(window.process_btn.isVisible())
            self.assertTrue(window.process_btn.isEnabled())
            window.process_btn.click()
            return 0

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}),
            startup_event_loop(process_saved_selection) as event_loop,
            patch("zoom2txt.edition_import.import_classic_data", return_value=None),
            patch.object(main_window, "MainWindow", side_effect=make_window),
            patch.object(window_class, "_setup_tray"),
            patch.object(
                window_class, "_ensure_credentials", side_effect=AssertionError("Credenciales")
            ),
            patch.object(
                setup_wizard, "SetupWizard", side_effect=AssertionError("Asistente inicial")
            ) as wizard,
            patch.object(HealthView, "refresh"),
            patch.object(QTimer, "singleShot", side_effect=schedule),
            patch.multiple(
                QtWidgets.QMessageBox,
                critical=DEFAULT,
                information=DEFAULT,
                question=DEFAULT,
                warning=DEFAULT,
            ) as dialogs,
            patch.object(work_items, "DATA_DIR", self.root),
            patch.object(config, "DEBUG_DIR", self.root),
            patch.object(workers.QueueWorker, "start", workers.QueueWorker.run),
            local_services(),
        ):
            try:
                self.assertEqual(config.credentials_status(config.Settings.load()), ["gemini"])
                code = entrypoint.main()
                wizard.assert_not_called()
                self.assertEqual(code, 0, str(dialogs["critical"].call_args))
                event_loop.assert_called_once()
                for dialog in dialogs.values():
                    dialog.assert_not_called()
            finally:
                for window in windows:
                    window.close()
                    window.deleteLater()
                lock = getattr(base.APP, "_instance_lock", None)
                if lock:
                    lock.unlock()
        self.assert_completed(item, folder)
