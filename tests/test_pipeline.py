"""Cierre local, confirmación durable y conservación del material original."""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import test_hardening as base
from cache_fixtures import save_manifest, write_cache

from zoom2txt.ai_gateway import AIError
from zoom2txt.blackboard.access import cookies_path
from zoom2txt.core import pipeline
from zoom2txt.download.zoom_downloader import ZoomUnreachable
from zoom2txt.security import write_private_json
from zoom2txt.storage import StateStore, digest
from zoom2txt.transcription import gemini_engine as ge
from zoom2txt.transcription import quota
from zoom2txt.work_items import job_status

KEY = "a" * 24
SOURCE = "ab" * 32


class PipelineTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def run_pipe(
        self, key=KEY, *, zoom_url="https://campus.zoom.us/rec/play/x", cancel=None, access=None
    ):
        stages, log = [], []
        result = pipeline.run_pipeline(
            zoom_url,
            "",
            "Curso_Semana01_2026-04-01",
            self.s,
            log.append,
            stages.append,
            cancel if cancel is not None else threading.Event(),
            job_key=key,
            access=access,
        )
        return result, stages, log

    def fake_download(self, *args, **kwargs):
        target = Path(args[3]) / "clase.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00\x00\x00\x18ftypmp42video")
        return target

    def fake_transcribe(self, media, name, folder, workspace, key, log, cancel=None, **kw):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}_Para_NotebookLM.txt"
        path.write_text("Texto de Gemini.\n", encoding="utf-8")
        return path, {
            "pieces": 1,
            "words": 3,
            "models": {quota.MODEL: 1},
            "warnings": [],
            "quality_known": True,
        }

    @contextmanager
    def normal(self, transcribe=None):
        with (
            patch.object(pipeline, "load_gemini_api_key", return_value="clave-ficticia-123"),
            patch.object(pipeline, "descargar_zoom", side_effect=self.fake_download),
            patch.object(
                pipeline, "transcribir_con_gemini", side_effect=transcribe or self.fake_transcribe
            ) as tr,
            patch("zoom2txt.core.pipeline.ingest_file"),
        ):
            yield tr

    @contextmanager
    def local(self):
        with ExitStack() as stack:
            load_key = stack.enter_context(
                patch.object(pipeline, "load_gemini_api_key", return_value="")
            )
            stack.enter_context(patch("zoom2txt.core.pipeline.ingest_file"))
            for target in (
                "zoom2txt.core.pipeline.descargar_zoom",
                "zoom2txt.core.pipeline.transcribir_con_gemini",
                "zoom2txt.core.pipeline.quota_available",
            ):
                stack.enter_context(
                    patch(target, side_effect=AssertionError(f"Cierre local llamó a {target}"))
                )
            yield
            load_key.assert_not_called()

    def cached_job(self, key=KEY, texts=("primera clase", "repaso final"), **options):
        StateStore(self.s).put("job", key, status="transcribing", video_hash=SOURCE)
        return write_cache(self.s, key, texts, source=SOURCE, **options)

    def test_each_finished_class_gets_its_card(self):
        seen = []

        def make_card(ai, source, *, cancel):
            row = ai.store.get("job", KEY)
            seen.append((source["title"], row["status"]))  # primero se da por hecha la clase
            raise AIError("Google está ocupado.")

        def transcribe(media, name, folder, *args, **kw):
            path, stats = self.fake_transcribe(media, name, folder, *args, **kw)
            path.write_text("palabra " * 200, encoding="utf-8")
            return path, stats

        with (
            patch.object(pipeline, "load_gemini_api_key", return_value="clave-ficticia-123"),
            patch.object(pipeline, "descargar_zoom", side_effect=self.fake_download),
            patch.object(pipeline, "transcribir_con_gemini", side_effect=transcribe),
            patch.object(pipeline.Assistant, "ready", return_value=True),
            patch.object(pipeline.Assistant, "make_card", make_card),
        ):
            txt, _, log = self.run_pipe()
            self.assertEqual(seen, [("Curso_Semana01_2026-04-01", "done")])
            self.assertTrue(txt.is_file())
            self.assertIn("La ficha de esta clase queda pendiente: Google está ocupado.", log[-1])
            self.s.class_cards = False
            self.run_pipe("b" * 24)
        self.assertEqual(len(seen), 1)

    def test_edit_adopted_once_and_original_hash_retained(self):
        with self.normal() as tr:
            txt, _, _ = self.run_pipe()
            original = digest(txt)
            txt.write_text("Edición hecha después de clase.\n", encoding="utf-8")
            again, _, log = self.run_pipe()
        self.assertEqual(tr.call_count, 1)
        self.assertEqual(again, txt)
        self.assertEqual(txt.read_text(encoding="utf-8"), "Edición hecha después de clase.\n")
        row = StateStore(self.s).get("job", KEY)
        self.assertTrue(row["txt_edited"])
        self.assertEqual((row["txt_hash"], row["txt_hash_original"]), (digest(txt), original))
        self.assertFalse(any("TXT existente verificado" in line for line in log))

    def test_local_close_verifies_before_cleanup(self):
        warning = "tramo 0:00:00–0:10:00: salida escaso"
        workspace, _ = self.cached_job(warnings=[[warning], []])
        store = StateStore(self.s)
        private = self.root / "jobs" / store.namespace / (KEY + ".json")
        self.assertFalse(private.exists())
        original_cleanup = ge.cleanup_workspace

        def check_cleanup(path):
            row = store.get("job", KEY)
            self.assertEqual(row["txt_hash"], digest(Path(row["txt"])))
            self.assertEqual(row["gemini_warnings"], [warning])
            self.assertTrue(row["quality_known"])
            self.assertNotIn("warnings", row["gemini_stats"])
            self.assertEqual(path, workspace)
            original_cleanup(path)

        with (
            self.local(),
            patch.object(ge, "cleanup_workspace", side_effect=check_cleanup) as cleanup,
            patch.object(pipeline, "cleanup_workspace", cleanup, create=True),
        ):
            txt, _, log = self.run_pipe(zoom_url="")
        cleanup.assert_called_once()
        text = txt.read_text(encoding="utf-8")
        self.assertIn("primera clase", text)
        self.assertIn("repaso final", text)
        self.assertEqual(store.get("job", KEY)["status"], "done")
        self.assertFalse(workspace.exists())
        self.assertFalse(any("TXT existente verificado" in line for line in log))

    def test_unreadable_private_file_allows_local_close(self):
        for index, exc in enumerate((OSError, ValueError, RuntimeError), start=1):
            with self.subTest(error=exc):
                key = str(index) * 24
                workspace, _ = self.cached_job(key)
                store = StateStore(self.s)
                private = self.root / "jobs" / store.namespace / (key + ".json")
                private.parent.mkdir(parents=True, exist_ok=True)
                private.write_bytes(b"ilegible")
                with (
                    self.local(),
                    patch.object(pipeline, "read_private_json", side_effect=exc("ilegible")),
                ):
                    txt, _, _ = self.run_pipe(key, zoom_url="")
                self.assertTrue(txt.is_file())
                self.assertEqual(store.get("job", key)["status"], "done")
                self.assertFalse(workspace.exists())

    def test_verified_txt_cleans_only_the_current_jobs_cache(self):
        store = StateStore(self.s)
        txt = self.s.transcripts_dir / "Confirmado.txt"
        txt.write_text("Texto ya confirmado.", encoding="utf-8")
        valid, _ = self.cached_job()
        allowed_root = valid.parent.resolve()
        witness = allowed_root.parent / "testigo-otro-perfil"
        witness.mkdir()
        marker = witness / "testigo.txt"
        marker.write_bytes(b"testigo")
        invalid_key = "../" + witness.name
        for key in (KEY, invalid_key):
            store.put("job", key, status="verifying", txt=str(txt), txt_hash=digest(txt))

        real_rmtree = shutil.rmtree
        attempts = []

        def guarded_rmtree(path, *args, **kwargs):
            resolved = Path(path).resolve()
            attempts.append(resolved)
            if resolved == allowed_root or not resolved.is_relative_to(allowed_root):
                raise AssertionError(
                    "La limpieza solicitó una carpeta fuera de la caché del trabajo"
                )
            return real_rmtree(path, *args, **kwargs)

        with self.local(), patch.object(shutil, "rmtree", side_effect=guarded_rmtree):
            self.run_pipe(zoom_url="")
            self.assertFalse(valid.exists())
            try:
                self.run_pipe(invalid_key, zoom_url="")
            except (ValueError, OSError, RuntimeError):
                pass  # Un identificador inválido puede rechazarse antes del cierre.
        self.assertNotIn(witness.resolve(), attempts)
        self.assertEqual(marker.read_bytes(), b"testigo")

    def test_failed_confirmation_retains_cache_and_second_run_finishes_without_remote_work(self):
        workspace, _ = self.cached_job()
        original_put = StateStore.put

        def fail_confirm(store, kind, key, **values):
            if kind == "job" and values.get("status") == "verifying":
                raise sqlite3.OperationalError("fallo simulado de confirmación")
            return original_put(store, kind, key, **values)

        with self.local():
            with (
                patch.object(StateStore, "put", fail_confirm),
                self.assertRaises(sqlite3.OperationalError),
            ):
                self.run_pipe(zoom_url="")
            self.assertTrue((workspace / "manifest.json").is_file())
            outputs = list(self.s.transcripts_dir.rglob("*.txt"))
            self.assertEqual(len(outputs), 1)
            original = outputs[0].read_bytes()
            txt, _, _ = self.run_pipe(zoom_url="")
        self.assertEqual(txt.read_bytes(), original)
        self.assertEqual(StateStore(self.s).get("job", KEY)["status"], "done")
        self.assertFalse(workspace.exists())

    def test_cached_silence_records_reason_and_writes_no_empty_txt(self):
        self.cached_job(texts=("", ""), sent=[False, False])
        with self.local(), self.assertRaisesRegex(RuntimeError, "No se detectó voz"):
            self.run_pipe(zoom_url="")
        self.assertEqual(list(self.s.transcripts_dir.rglob("*.txt")), [])
        row = StateStore(self.s).get("job", KEY)
        self.assertIn("No se detectó voz", row["error"])
        self.assertFalse(row["paused"])

    def test_normal_transcription_defers_cleanup_and_honors_marks_setting(self):
        for index, marks in enumerate((True, False), start=1):
            with self.subTest(marks=marks):
                self.s.txt_time_marks = marks
                with self.normal() as tr:
                    self.run_pipe(str(index) * 24)
                tr.assert_called_once()
                self.assertIs(tr.call_args.kwargs["cleanup"], False)
                self.assertIs(tr.call_args.kwargs["time_marks"], marks)

    def test_interrupted_error_is_reraised_and_leaves_no_error_message(self):
        with self.normal(InterruptedError("pausa simulada")), self.assertRaises(InterruptedError):
            self.run_pipe()
        row = StateStore(self.s).get("job", KEY)
        self.assertIs(row["paused"], True)
        self.assertEqual(row["error"], "")

    def test_cancellation_and_paused_transcriber_leave_job_paused(self):
        cancel = threading.Event()
        cancel.set()
        with self.local():
            result, _, _ = self.run_pipe(zoom_url="", cancel=cancel)
        self.assertIsNone(result)
        self.assertTrue(StateStore(self.s).get("job", KEY)["paused"])
        key = "b" * 24
        with self.normal(lambda *args, **kwargs: (None, {})):
            result, _, _ = self.run_pipe(key)
        self.assertIsNone(result)
        self.assertTrue(StateStore(self.s).get("job", key)["paused"])

    def test_subtitles_go_with_the_video_that_is_kept(self):
        with self.normal() as tr:
            self.run_pipe()
            self.s.delete_local_video = True
            self.run_pipe("b" * 24)
        kept, dropped = (call.kwargs["subtitles"] for call in tr.call_args_list)
        video = Path(StateStore(self.s).get("job", KEY)["video"])
        self.assertEqual((kept, dropped), (video.with_suffix(".srt"), None))
        # Si después se elige borrar los videos, sus subtítulos no quedan sueltos.
        kept.write_text("1", encoding="utf-8")
        self.run_pipe()
        self.assertFalse(video.exists() or kept.exists())

    def test_auto_delete_requires_positive_quality_and_matching_video(self):
        self.s.delete_local_video = True
        store = StateStore(self.s)
        for index, condition in enumerate(
            ("clean", "warning", "legacy_cache", "changed_video"), start=1
        ):
            with self.subTest(condition=condition):
                key = str(index) * 24
                video = self.s.videos_dir / f"{key}.mp4"
                video.write_bytes(b"video sintetico")
                source = digest(video)
                store.put("job", key, status="transcribing", video=str(video), video_hash=source)
                warning = ["aviso de calidad"] if condition == "warning" else []
                workspace, manifest = write_cache(
                    self.s, key, ["texto local"], source=source, warnings=[warning]
                )
                if condition == "legacy_cache":
                    del manifest["done"]["0"]["warnings"]
                    save_manifest(workspace, manifest)
                if condition == "changed_video":
                    video.write_bytes(b"otro video")
                with self.local():
                    self.run_pipe(key, zoom_url="")
                self.assertEqual(video.exists(), condition != "clean")
                if condition == "legacy_cache":
                    self.assertIs(store.get("job", key)["quality_known"], False)

    def test_a_class_whose_text_was_deleted_starts_again(self):
        with self.normal():
            self.run_pipe()[0].unlink()
        store = StateStore(self.s)
        with self.normal(), patch.object(pipeline, "load_gemini_api_key", return_value=""):
            with self.assertRaises(Exception):  # noqa: B017 — falla antes de bajar nada
                self.run_pipe()
        self.assertEqual(job_status(store.get("job", KEY)), ("Por resolver", "error"))
        with self.normal() as transcribed:
            self.run_pipe()
        self.assertEqual(transcribed.call_count, 1)
        self.assertEqual(job_status(store.get("job", KEY)), ("TXT listo", "success"))

    def test_a_resumed_download_uses_the_saved_permission(self):
        """Sin él, una clase en pausa volvía a recorrer Blackboard o pedía iniciar sesión."""
        permission = cookies_path(StateStore(self.s), KEY)
        asked, used = [], []

        def access():
            asked.append(True)
            write_private_json(permission, {"netscape": "# Netscape HTTP Cookie File\n"})
            return "https://campus.zoom.us/rec/play/x", permission

        def download(url, password, name, folder, log, cookies, cancel=None):
            used.append(cookies)
            if len(used) == 1:
                raise ZoomUnreachable("Sin conexión.")
            return self.fake_download(url, password, name, folder)

        with self.normal(), patch.object(pipeline, "descargar_zoom", side_effect=download):
            with self.assertRaises(ZoomUnreachable):
                self.run_pipe(zoom_url="", access=access)
            self.run_pipe(zoom_url="", access=access)
        self.assertEqual(len(asked), 1)
        self.assertEqual(used, [permission, permission])
        self.assertFalse(permission.exists())  # con el video en la PC ya no hace falta

    def test_a_copy_waits_for_the_program_that_uploads_it(self):
        drive = self.root / "Drive"
        drive.mkdir()
        self.s.drive_dir = str(drive)
        replace, busy = os.replace, [True, True]

        def locked(source, target):
            if Path(target).parent == drive and busy:
                busy.pop()
                raise PermissionError("OneDrive tiene abierto el archivo")
            replace(source, target)

        with self.normal(), patch("os.replace", side_effect=locked):
            txt, _, _ = self.run_pipe()
        self.assertEqual(StateStore(self.s).get("job", KEY)["status"], "done")
        self.assertEqual((drive / txt.name).read_bytes(), txt.read_bytes())

    def test_truncated_edit_preserves_video_and_an_intact_copy_in_drive(self):
        drive = self.root / "Drive"
        drive.mkdir()
        self.s.drive_dir = str(drive)
        with self.normal() as tr:
            txt, _, _ = self.run_pipe()
            old = txt.read_bytes()
            self.assertEqual((drive / txt.name).read_bytes(), old)
            video = Path(StateStore(self.s).get("job", KEY)["video"])
            txt.write_bytes(b"x")
            self.s.delete_local_video = True
            self.run_pipe()
        self.assertEqual(tr.call_count, 1)
        self.assertEqual(txt.read_bytes(), b"x")
        self.assertTrue(video.is_file())
        self.assertTrue(any(p.read_bytes() == old for p in drive.rglob("*") if p.is_file()))

    def test_previously_verified_legacy_job_never_deletes_video_in_either_completion_path(self):
        self.s.delete_local_video = True
        store = StateStore(self.s)
        for index, retry in enumerate((False, True), start=1):
            with self.subTest(retrying_copy=retry):
                key = str(index) * 24
                video = self.s.videos_dir / f"{key}.mp4"
                video.write_bytes(b"video sintetico")
                txt = self.s.transcripts_dir / f"{key}.txt"
                txt.write_text("Texto ya confirmado.", encoding="utf-8")
                store.put(
                    "job",
                    key,
                    txt=str(txt),
                    txt_hash=digest(txt),
                    video=str(video),
                    video_hash=digest(video),
                    status="sync_pending",
                    gemini_warnings=[],
                )
                with self.local():
                    if retry:
                        pipeline.retry_pending_copies(self.s, lambda _: None, threading.Event())
                    else:
                        self.run_pipe(key, zoom_url="")
                self.assertEqual(store.get("job", key)["status"], "done")
                self.assertTrue(video.is_file())

    def test_local_completion_ready_checks_registered_text_or_complete_cache(self):
        self.assertFalse(pipeline.local_completion_ready(self.s, KEY))
        workspace, _ = self.cached_job()
        self.assertTrue(pipeline.local_completion_ready(self.s, KEY))
        (workspace / "tramo_02.txt").unlink()
        self.assertFalse(pipeline.local_completion_ready(self.s, KEY))
        txt = self.s.transcripts_dir / "Clase.txt"
        txt.write_text("Texto íntegro.", encoding="utf-8")
        self.assertFalse(pipeline.local_completion_ready(self.s, KEY))
        StateStore(self.s).put("job", KEY, txt=str(txt), txt_hash=digest(txt))
        self.assertTrue(pipeline.local_completion_ready(self.s, KEY))
        txt.write_text("Texto editado.", encoding="utf-8")
        self.assertTrue(pipeline.local_completion_ready(self.s, KEY))
        txt.write_bytes(b"")
        self.assertFalse(pipeline.local_completion_ready(self.s, KEY))
