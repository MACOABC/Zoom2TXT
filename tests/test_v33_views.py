"""T14 · Trabajos reanudables y avisos visibles en el inventario."""

import json
import unittest
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QLabel
from v33_cache_fixtures import write_cache
from v33_ui_fixtures import class_item, save_inventory

from zoom2txt import work_items
from zoom2txt.core import pipeline
from zoom2txt.gui.backlog_view import BacklogView
from zoom2txt.gui.history_dialog import LABELS, HistoryDialog
from zoom2txt.gui.home_view import HomeView
from zoom2txt.storage import StateStore
from zoom2txt.workflow import DAILY_LIMIT


class ViewTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_status_labels_and_priority_of_confirmed_text(self):
        for job, label in (
            ({"paused": True}, "En pausa"),
            ({"status": "transcribing"}, "Tramos guardados"),
            ({"status": "verifying"}, "Verificando TXT"),
            ({"status": "done", "paused": True}, "TXT disponible"),
        ):
            with self.subTest(job=job):
                self.assertEqual(work_items.job_status(job), label)
        self.assertIn(str(DAILY_LIMIT), LABELS["daily_limit"])

    def test_history_presents_the_interval_and_hides_old_actions_on_both_tabs(self):
        warning = "tramo 0:40:00–1:00:00: salida escaso"
        StateStore(self.s).put(
            "job",
            class_item()["job_key"],
            paused=True,
            status="transcribing",
            error="Pausa solicitada",
            gemini_warnings=[warning],
        )
        history = HistoryDialog(self.s)
        self.addCleanup(history.close)
        history.show()
        for tab in (0, 1):
            with self.subTest(tab=tab):
                history.tabs.setCurrentIndex(tab)
                self.assertTrue(history.link_btn.isHidden())
                self.assertTrue(history.reset_upload_btn.isHidden())
        self.assertEqual(history.jobs.item(0, 1).text(), "En pausa")
        self.assertIn(warning, history.jobs.item(0, 2).text())
        self.assertIn("Pausa solicitada", history.jobs.item(0, 2).text())

    def test_pending_transcription_is_actionable_on_home_and_backlog(self):
        item = class_item()
        save_inventory(self.s, [item])
        StateStore(self.s).put("job", item["job_key"], status="transcribing")
        home = HomeView(self.s)
        backlog = BacklogView(self.s)
        self.addCleanup(home.close)
        self.addCleanup(backlog.close)
        home.refresh()
        backlog.refresh()
        self.assertFalse(home.continue_button.isHidden())
        self.assertIn("Tramos guardados", [w.text() for w in home.next_host.findChildren(QLabel)])
        self.assertEqual(backlog.pending_table.item(0, 3).text(), "Tramos guardados · reanudable")

    def test_continuation_accepts_saved_pieces_without_media_or_readable_url(self):
        key = class_item()["job_key"]
        store = StateStore(self.s)
        store.put("job", key, status="transcribing")
        write_cache(self.s, key, ["Texto conservado."])
        with patch.object(work_items, "DATA_DIR", self.root):
            self.assertEqual(work_items.continuation_data(self.s, key)["play_url"], "")
            private = self.root / "jobs" / store.namespace / f"{key}.json"
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("ilegible", encoding="utf-8")
            with patch.object(work_items, "read_private_json", side_effect=RuntimeError("DPAPI")):
                self.assertEqual(work_items.continuation_data(self.s, key)["play_url"], "")

    def test_first_saved_half_alone_is_recognized_after_restart(self):
        key = class_item()["job_key"]
        StateStore(self.s).put("job", key, status="transcribing")
        folder, manifest = write_cache(self.s, key, ["Texto de la primera mitad."])
        half = manifest["done"].pop("0")
        (folder / half["file"]).rename(folder / "tramo_01a.txt")
        half.update(file="tramo_01a.txt", start=0.0, end=600.0)
        manifest.update(
            duration=1200.0,
            chunk_seconds=1200,
            pieces=[[0, 1200, 1200, 1200]],
            splits={"0.000+1200.000": {"halves": [[0, 600], [600, 600]], "reason": "respaldo"}},
            spans={"0.000+600.000": half},
        )
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(pipeline.has_partial_transcription(self.s, key))
        with patch.object(work_items, "DATA_DIR", self.root):
            self.assertEqual(work_items.continuation_data(self.s, key)["play_url"], "")
        (folder / half["file"]).write_text("La mitad fue alterada.", encoding="utf-8")
        self.assertFalse(pipeline.has_partial_transcription(self.s, key))
