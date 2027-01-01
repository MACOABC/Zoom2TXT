"""El documento por curso para NotebookLM: se arma en esta PC, sin red."""

import ast
import json
import os
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import test_hardening as base

from zoom2txt import config
from zoom2txt.core import pipeline
from zoom2txt.gui.settings_dialog import SettingsDialog
from zoom2txt.storage import StateStore, digest

ROOT = Path(__file__).resolve().parents[1]
COURSE = "Curso X"


def body_words(part):
    return " ".join(line for line in part.splitlines() if not line.startswith("#")).split()


class NotebookLMTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_one_source_preserves_class_order_titles_and_text(self):
        from zoom2txt.notebooklm_bridge import build_compendium

        entries = [
            ("Semana 1 · 01/09/2026", "uno dos tres"),
            ("Semana 2 · 08/09/2026", "cuatro cinco"),
        ]
        self.assertEqual(build_compendium(COURSE, []), [])
        parts = build_compendium(COURSE, entries)
        self.assertEqual(len(parts), 1)
        text = parts[0]
        self.assertTrue(text.startswith("# Curso X"))
        first = text.index("## " + entries[0][0])
        second = text.index("## " + entries[1][0])
        self.assertIn(entries[0][1], text[first:second])
        self.assertIn(entries[1][1], text[second:])

    def test_part_limit_preserves_whole_short_classes(self):
        from zoom2txt.notebooklm_bridge import build_compendium

        entries = [(f"Clase {i}", f"texto número {i}") for i in range(1, 4)]
        parts = build_compendium(COURSE, entries, max_words=5)
        self.assertEqual(len(parts), 3)
        for i, (part, (title, body)) in enumerate(zip(parts, entries, strict=True), 1):
            self.assertIn(f"(parte {i} de 3)", part.splitlines()[0])
            self.assertEqual(
                [line for line in part.splitlines() if line.startswith("## ")], ["## " + title]
            )
            self.assertEqual(body_words(part), body.split())

    def test_oversized_class_splits_without_losing_or_reordering_words(self):
        from zoom2txt.notebooklm_bridge import build_compendium

        paragraphs = ("uno dos tres cuatro", "cinco seis siete ocho", "nueve diez once doce")
        parts = build_compendium(COURSE, [("Clase extensa", "\n\n".join(paragraphs))], max_words=5)
        self.assertEqual(len(parts), 3)
        self.assertEqual([body_words(part) for part in parts], [p.split() for p in paragraphs])

    def test_even_a_single_long_paragraph_fits_the_limit_and_keeps_every_word(self):
        from zoom2txt.notebooklm_bridge import COMPENDIUM_MAX_WORDS, build_compendium

        self.assertEqual(COMPENDIUM_MAX_WORDS, 450_000)
        words = [f"término{i}" for i in range(13)]
        parts = build_compendium(COURSE, [("Clase", " ".join(words))], max_words=5)
        bodies = [body_words(part) for part in parts]
        self.assertTrue(all(0 < len(body) <= 5 for body in bodies))
        self.assertEqual([word for body in bodies for word in body], words)

    def test_writes_utf8_skips_identical_content_and_only_removes_obsolete_parts(self):
        from zoom2txt.notebooklm_bridge import write_compendium

        folder = self.root / "salida"
        folder.mkdir()
        self.assertEqual(write_compendium(folder, COURSE, []), [])
        self.assertEqual(list(folder.iterdir()), [])
        for name in (
            "otra.txt",
            "NotebookLM_Otro curso.txt",
            "NotebookLM_Curso X ampliado_parte_01.txt",
        ):
            (folder / name).write_bytes(b"testigo")
        witnesses = list(folder.iterdir())
        single = folder / "NotebookLM_Curso X.txt"
        self.assertEqual(write_compendium(folder, COURSE, ["a"]), [single])
        self.assertEqual(single.read_bytes(), b"a")
        os.utime(single, (1_650_000_000, 1_650_000_000))
        before = single.stat().st_mtime_ns
        write_compendium(folder, COURSE, ["a"])
        self.assertEqual(single.stat().st_mtime_ns, before)
        split = [folder / f"NotebookLM_Curso X_parte_{i:02}.txt" for i in (1, 2)]
        self.assertEqual(write_compendium(folder, COURSE, ["día", "dos"]), split)
        self.assertFalse(single.exists())
        self.assertEqual([p.read_bytes() for p in split], ["día".encode(), b"dos"])
        self.assertEqual(write_compendium(folder, COURSE, ["resumen"]), [single])
        self.assertEqual(single.read_bytes(), b"resumen")
        self.assertTrue(all(not p.exists() for p in split))
        self.assertTrue(all(p.read_bytes() == b"testigo" for p in witnesses))

    def test_preference_is_opt_in_and_editable_in_settings(self):
        self.s.blackboard_url = "https://example.invalid"
        self.assertIs(config.Settings().notebooklm_compendium, False)
        config.SETTINGS_FILE.write_text(
            json.dumps({"blackboard_url": self.s.blackboard_url}), encoding="utf-8"
        )
        self.assertIs(config.Settings.load().notebooklm_compendium, False)
        dialog = SettingsDialog(self.s)
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.compendium_chk.isChecked())
        dialog.compendium_chk.setChecked(True)
        dialog._save()
        self.assertIs(config.Settings.load().notebooklm_compendium, True)

    def test_disabled_or_unavailable_destination_writes_nothing(self):
        from zoom2txt.notebooklm_bridge import update_course_compendium

        store = StateStore(self.s)
        messages = []
        self.s.drive_dir = str(self.root)
        self.assertEqual(update_course_compendium(self.s, store, "c1", messages.append), [])
        self.assertFalse((self.root / "NotebookLM").exists())
        self.s.notebooklm_compendium = True
        for path in ("", str(self.root / "desconectado")):
            with self.subTest(path=path):
                messages.clear()
                self.s.drive_dir = path
                self.assertEqual(update_course_compendium(self.s, store, "c1", messages.append), [])
                self.assertIn("NotebookLM", "\n".join(messages))
        self.assertFalse((self.root / "desconectado").exists())

    def add_job(self, store, key, title, text, *, course="c1", status="done"):
        txt = self.s.transcripts_dir / (key + ".txt")
        txt.write_text(text, encoding="utf-8")
        store.put(
            "job",
            key,
            course_id=course,
            course_name=COURSE,
            display_name=title,
            status=status,
            txt=str(txt),
            txt_hash=digest(txt),
        )
        return txt

    def test_two_courses_with_the_same_name_keep_separate_files(self):
        from zoom2txt.notebooklm_bridge import update_course_compendium

        self.s.notebooklm_compendium = True
        self.s.drive_dir = str(self.root)
        store = StateStore(self.s)
        names = {}
        for course, text in (("_900_1", "ciclo anterior"), ("_1200_1", "ciclo nuevo")):
            store.put("course", course, name=COURSE)
            self.add_job(store, course, "Clase", text, course=course)
            (names[course],) = update_course_compendium(self.s, store, course, lambda _: None)
        self.assertEqual(names["_900_1"].name, "NotebookLM_Curso X.txt")
        self.assertEqual(names["_1200_1"].name, "NotebookLM_Curso X _1200_1.txt")
        self.assertIn("ciclo anterior", names["_900_1"].read_text(encoding="utf-8"))

    def test_a_course_keeps_its_file_even_if_an_older_one_appears(self):
        from zoom2txt.notebooklm_bridge import update_course_compendium

        self.s.notebooklm_compendium = True
        self.s.drive_dir = str(self.root)
        store = StateStore(self.s)
        for course, text in (("_1200_1", "este ciclo"), ("_900_1", "hace dos ciclos")):
            store.put("course", course, name=COURSE)
            self.add_job(store, course, "Clase", text, course=course)
            update_course_compendium(self.s, store, course, lambda _: None)
        first = self.root / "NotebookLM" / "NotebookLM_Curso X.txt"
        self.assertIn("este ciclo", first.read_text(encoding="utf-8"))

    def test_course_update_reads_the_finished_txts_of_the_active_profile(self):
        from zoom2txt.notebooklm_bridge import update_course_compendium

        self.s.notebooklm_compendium = True
        self.s.drive_dir = str(self.root)
        store = StateStore(self.s)
        self.add_job(store, "dos", "Curso_Semana02_2026-09-08_bbbb", "después del examen")
        self.add_job(store, "uno", "Curso_Semana01_2026-09-01_aaaa", "antes del examen")
        self.add_job(store, "final", "Sin fecha", "apéndice válido", status="sync_pending")
        self.add_job(store, "otro", "Curso diferente", "curso excluido", course="c2")
        self.add_job(store, "borrado", "Ausente", "ausente").unlink()
        edited = self.add_job(store, "editada", "Curso_Semana03_2026-09-15_cccc", "versión inicial")
        edited.write_text("nombres corregidos", encoding="utf-8")
        self.add_job(store, "espera", "En proceso", "trabajo pendiente", status="transcribing")
        self.add_job(
            StateStore(replace(self.s, zoom_user="otro")), "ajeno", "Otro perfil", "texto ajeno"
        )
        files = update_course_compendium(self.s, store, "c1", lambda _: None)
        self.assertEqual(files, [self.root / "NotebookLM" / "NotebookLM_Curso X.txt"])
        words = body_words(files[0].read_text(encoding="utf-8"))
        self.assertEqual(
            words,
            "antes del examen después del examen nombres corregidos apéndice válido".split(),
        )

    def test_storage_failure_does_not_propagate_from_the_compendium(self):
        from zoom2txt.notebooklm_bridge import update_course_compendium

        self.s.notebooklm_compendium = True
        self.s.drive_dir = str(self.root)
        store = StateStore(self.s)
        with patch.object(store, "list", side_effect=RuntimeError("base no disponible")):
            self.assertEqual(update_course_compendium(self.s, store, "c1", lambda _: None), [])

    def test_verified_class_updates_compendium_through_normal_pipeline(self):
        self.s.notebooklm_compendium = True
        drive = self.root / "copia"
        drive.mkdir()
        self.s.drive_dir = str(drive)
        store = StateStore(self.s)
        self.add_job(store, "registrada", "Clase 1", "texto final verificado", status="verifying")
        with (
            patch.object(pipeline, "descargar_zoom") as download,
            patch.object(pipeline, "transcribir_con_gemini") as transcribe,
            patch("zoom2txt.core.pipeline.ingest_file"),
        ):
            pipeline.run_pipeline(
                "",
                "",
                "Clase 1",
                self.s,
                lambda _: None,
                lambda _: None,
                threading.Event(),
                job_key="registrada",
            )
        download.assert_not_called()
        transcribe.assert_not_called()
        self.assertEqual(store.get("job", "registrada")["status"], "done")
        compendium = drive / "NotebookLM" / "NotebookLM_Curso X.txt"
        self.assertIn("texto final verificado", compendium.read_text(encoding="utf-8"))

    def test_bridge_has_no_network_imports(self):
        path = ROOT / "zoom2txt" / "notebooklm_bridge.py"
        self.assertTrue(path.is_file(), "Falta el módulo del compendio")
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module or "")
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        forbidden = ("requests", "httpx", "socket", "urllib.request", "google")
        for name in modules:
            self.assertFalse(any(name == f or name.startswith(f + ".") for f in forbidden), name)

    def test_compendium_write_failure_still_leaves_the_class_and_its_copy_verified(self):
        self.s.notebooklm_compendium = True
        drive = self.root / "copia"
        drive.mkdir()
        # La copia individual puede escribirse. La subcarpeta del compendio, en cambio, está ocupada.
        (drive / "NotebookLM").write_bytes(b"archivo existente")
        self.s.drive_dir = str(drive)
        store = StateStore(self.s)
        txt = self.add_job(
            store, "registrada", "Clase 1", "texto final verificado", status="verifying"
        )
        with (
            patch.object(pipeline, "descargar_zoom") as download,
            patch.object(pipeline, "transcribir_con_gemini") as transcribe,
            patch("zoom2txt.core.pipeline.ingest_file"),
        ):
            result = pipeline.run_pipeline(
                "",
                "",
                "Clase 1",
                self.s,
                lambda _: None,
                lambda _: None,
                threading.Event(),
                job_key="registrada",
            )
        self.assertEqual(result, txt)
        self.assertEqual(digest(drive / txt.name), store.get("job", "registrada")["txt_hash"])
        self.assertEqual(store.get("job", "registrada")["status"], "done")
        self.assertEqual((drive / "NotebookLM").read_bytes(), b"archivo existente")
        download.assert_not_called()
        transcribe.assert_not_called()
