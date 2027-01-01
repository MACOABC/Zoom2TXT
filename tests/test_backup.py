"""Ajustes dañados, exportar el historial sin secretos y restaurarlo sin pisar avances."""

from __future__ import annotations

import json
import os
import unittest
import zipfile
from unittest.mock import patch

import test_hardening as base

from zoom2txt import backup, config
from zoom2txt.blackboard.registry import Registry, recording_key
from zoom2txt.storage import StateStore, atomic_write


class SettingsTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_one_bad_value_does_not_reset_the_rest(self):
        videos = self.root / "mis videos"
        good = {
            "zoom_user": "20201234",
            "videos_dir": str(videos),
            "wizard_done": True,
            "theme": "light",
            "blackboard_url": "https://campus.example.edu",
            "term_start": "2026-08-24",
            "batch_size": 3,
        }
        bad = {
            "blackboard_url": "ftp://campus",
            "batch_size": "muchas",
            "term_start": "24/08/2026",
            "videos_dir": 7,
            "gemini_model": ["x"],
            "notebooklm_cli": None,
        }
        defaults = {
            "blackboard_url": "",
            "batch_size": 6,
            "term_start": "",
            "videos_dir": config.DEFAULT_VIDEOS_DIR,
            "gemini_model": config.DEFAULT_GEMINI_MODEL,
            "notebooklm_cli": "",
        }
        for name, value in bad.items():
            with self.subTest(campo=name):
                atomic_write(config.SETTINGS_FILE, json.dumps({**good, name: value}))
                loaded = config.Settings.load()
                self.assertEqual(getattr(loaded, name), defaults[name])
                for other in good.keys() - {name}:
                    expected = videos if other == "videos_dir" else good[other]
                    self.assertEqual(getattr(loaded, other), expected, other)

    def test_an_unreadable_file_is_kept_aside_without_the_key(self):
        secret = "AIza" + "x" * 35  # gitleaks:allow (clave ficticia)
        atomic_write(config.SETTINGS_FILE, '{"zoom_user": "ana", "gemini_api_key": "' + secret + '", ')
        self.assertFalse(config.Settings.load().wizard_done)
        copy = config.SETTINGS_FILE.with_name("settings-ilegible.json").read_text(encoding="utf-8")
        self.assertIn('"ana"', copy)
        self.assertNotIn(secret, copy)

    def test_a_file_saved_by_notepad_with_bom_is_read(self):
        config.SETTINGS_FILE.write_text(json.dumps({"zoom_user": "ana"}), encoding="utf-8-sig")
        self.assertEqual(config.Settings.load().zoom_user, "ana")

    def test_writing_waits_for_a_file_held_by_another_program(self):
        real, calls = os.replace, []

        def busy(source, target):
            calls.append(target)
            if len(calls) < 3:
                raise PermissionError("en uso")
            return real(source, target)

        with patch("zoom2txt.storage.os.replace", side_effect=busy):
            atomic_write(self.root / "clase.txt", "hola")
        self.assertEqual((self.root / "clase.txt").read_text(encoding="utf-8"), "hola")
        self.assertEqual(list(self.root.glob(".clase*")), [])


class RestoreTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_restore_never_undoes_newer_or_finished_work(self):
        store = StateStore(self.s)
        store.put("job", "vieja", status="failed", name="A", error="se cortó")
        store.put("job", "pendiente", status="downloaded", name="B")
        store.put("catalog", "vieja", name="Nombre anterior")
        archive = backup.export_history(self.s, self.root / "respaldo.zip")

        store.put("job", "vieja", status="done", txt="clase.txt", error="")
        store.put("job", "pendiente", status="uploaded", video_url="https://example.com/privado")
        store.put("catalog", "vieja", name="Nombre nuevo")
        count, _ = backup.restore_history(self.s, archive)
        self.assertEqual(count, 0)
        self.assertEqual(store.get("job", "vieja")["status"], "done")
        self.assertEqual(store.get("job", "pendiente")["status"], "uploaded")
        self.assertEqual(store.get("catalog", "vieja")["name"], "Nombre nuevo")

    def test_an_old_backup_does_not_undo_what_was_decided_later(self):
        store, registry = StateStore(self.s), Registry(self.s)
        store.put("job", "copia", status="done", txt="vieja.txt", txt_hash="a", sync_local=True)
        for meeting in ("recuperada", "omitida"):
            registry.mark_skipped("c", meeting, "Omitida")
        registry.restore(recording_key("c", "omitida"))
        archive = backup.export_history(self.s, self.root / "respaldo.zip")

        store.put("job", "copia", status="sync_pending", txt="nueva.txt", sync_local=False)
        registry.restore(recording_key("c", "recuperada"))
        registry.mark_skipped("c", "omitida", "Omitida")
        backup.restore_history(self.s, archive)
        job = store.get("job", "copia")  # su copia a la nube sigue pendiente
        self.assertEqual((job["status"], job["txt"]), ("sync_pending", "nueva.txt"))
        states = [store.get("recording", recording_key("c", m))["status"] for m in ("recuperada", "omitida")]
        self.assertEqual(states, ["pending", "omitted"])

    def test_finished_work_from_another_computer_is_brought_in(self):
        store = StateStore(self.s)
        store.put("job", "una", status="done", name="A", txt="clase.txt")
        store.put("job", "otra", status="done", name="B", txt="otra.txt")
        archive = backup.export_history(self.s, self.root / "respaldo.zip")
        with store.connect() as db:
            db.execute("DELETE FROM records WHERE id='otra'")
        store.put("job", "una", status="failed", error="sin cuota", video_url="https://example.com/x")
        count, _ = backup.restore_history(self.s, archive)
        self.assertEqual(count, 2)
        merged = store.get("job", "una")
        self.assertEqual((merged["status"], merged["error"]), ("done", ""))
        self.assertEqual(merged["video_url"], "https://example.com/x")  # lo privado sigue aquí
        self.assertEqual(store.get("job", "otra")["txt"], "otra.txt")

    def test_history_backup_excludes_secrets_and_restores_profile(self):
        state = StateStore(self.s)
        state.put("job", "class-one", status="done", name="Original")
        state.put("quota", "today", used=9000)
        state.put("daily_admissions", "2026-09-04", jobs=["local-class"])
        destination = self.root / "history.zip"
        backup.export_history(self.s, destination)
        with zipfile.ZipFile(destination) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "state.sqlite3"})
            raw = archive.read("state.sqlite3")
            for secret_name in (b"token.json", b"client_secrets", b"cookies"):
                self.assertNotIn(secret_name, raw)

        state.put("job", "class-one", status="failed", name="Changed")
        state.put("quota", "today", used=1)
        state.put("daily_admissions", "2026-09-04", jobs=["current-class"])
        count, safety_copy = backup.restore_history(self.s, destination)
        self.assertGreaterEqual(count, 1)
        self.assertTrue(safety_copy.is_file())
        self.assertEqual(state.get("job", "class-one")["status"], "done")
        self.assertEqual(state.get("quota", "today")["used"], 1)
        self.assertEqual(state.get("daily_admissions", "2026-09-04")["jobs"], ["current-class"])

    def test_invalid_backup_is_rejected_before_merge(self):
        source = self.root / "foreign.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("../token.json", "secret")
        with self.assertRaisesRegex(ValueError, "respaldo"):
            backup.restore_history(self.s, source)


if __name__ == "__main__":
    unittest.main()
