"""Integración de course_name entre cola Blackboard, pipeline, T22, T23, T09 y T19."""

import json
import subprocess
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import test_hardening as base

from zoom2txt import backup, config
from zoom2txt import notebooklm_bridge as bridge
from zoom2txt import notebooklm_upload as nlm
from zoom2txt.blackboard.registry import recording_key
from zoom2txt.core import pipeline
from zoom2txt.gui import workers
from zoom2txt.storage import StateStore, digest
from zoom2txt.sync_contract import portable_class_record
from zoom2txt.workflow import WorkLedger


class _FakeNotebookLMRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._nb = 0
        self._src = 0

    def __call__(self, args, **_kwargs):
        self.calls.append(list(args))
        sub = args[1] if len(args) > 1 else ""
        if sub == "create":
            self._nb += 1
            payload = {"notebook": {"id": f"nb-{self._nb}", "title": args[2]}}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        if sub == "source" and len(args) > 2 and args[2] == "add":
            self._src += 1
            payload = {
                "source": {
                    "id": f"src-{self._src}",
                    "title": Path(args[3]).name,
                    "type": "file",
                    "url": "",
                }
            }
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="unexpected")


class CourseNameIntegrationTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def _enable_notebooklm(self) -> tuple[Path, str, str]:
        drive = self.root / "copia"
        drive.mkdir(exist_ok=True)
        cli = self.root / "puente" / "venv" / "Scripts" / "notebooklm.exe"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_bytes(b"")
        home = self.root / "puente" / "sesion"
        home.mkdir(parents=True, exist_ok=True)
        self.s.drive_dir = str(drive)
        self.s.notebooklm_compendium = True
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = str(cli)
        self.s.notebooklm_home = str(home)
        return drive, str(cli), str(home)

    def _seed_verified_txt(self, store: StateStore, key: str, *, course_id: str = "", status: str = "verifying", **extra) -> Path:
        txt = self.s.transcripts_dir / f"{key}.txt"
        txt.write_text("Contenido verificado de la clase.", encoding="utf-8")
        fields = {
            "display_name": "Calculo_Semana01_2026-09-01_" + key[:8],
            "name": "Calculo_Semana01_2026-09-01_" + key[:8],
            "status": status,
            "txt": str(txt),
            "txt_hash": digest(txt),
            **extra,
        }
        if course_id:
            fields["course_id"] = course_id
        store.put("job", key, **fields)
        return txt

    def test_queue_worker_propagates_course_name_to_job_t22_t23_t19_and_t09(self):
        drive, cli, _ = self._enable_notebooklm()
        store = StateStore(self.s)
        cid = "_98765_1"
        cname = "Cálculo Multivariable"
        mid = "meeting-01"
        key = recording_key(cid, mid)
        class_name = f"Calculo_Semana01_2026-09-01_{key[:8]}"

        WorkLedger(self.s, store).remember_course(
            cid,
            cname,
            [{"meeting_id": mid, "start_time": "2026-09-01 09:00:00", "duration": 60, "name": class_name}],
        )
        self._seed_verified_txt(store, key, status="verifying")

        item = {
            "course_id": cid,
            "course_name": cname,
            "meeting_id": mid,
            "name": class_name,
            "job_key": key,
            "play_url": "",
        }
        runner = _FakeNotebookLMRunner()
        with (
            patch.object(pipeline, "descargar_zoom") as download,
            patch.object(pipeline, "transcribir_con_gemini") as transcribe,
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
            patch.object(nlm.subprocess, "run", side_effect=runner),
        ):
            workers.QueueWorker([item], "", self.s).run()

        download.assert_not_called()
        transcribe.assert_not_called()

        # (1) Fila 'job' persiste course_name
        job = store.get("job", key)
        self.assertEqual(job.get("course_name"), cname)
        self.assertEqual(job.get("status"), "done")

        # (2) T22 escribe el compendio con el nombre legible del curso, no el ID crudo
        compendium = drive / "NotebookLM" / f"NotebookLM_{cname}.txt"
        raw_compendium = drive / "NotebookLM" / f"NotebookLM_{cid}.txt"
        self.assertTrue(compendium.is_file())
        self.assertFalse(raw_compendium.exists())
        self.assertTrue(
            compendium.read_text(encoding="utf-8").startswith(
                f"# {cname} — compendio para NotebookLM"
            )
        )

        # (3) T23 crea cuaderno con nombre legible del curso y lo registra en 'notebooklm_notebook'
        self.assertEqual(runner.calls[0], [cli, "create", f"{cname} · Zoom2TXT", "--json"])
        nb = store.get("notebooklm_notebook", cid)
        self.assertEqual(nb.get("title"), f"{cname} · Zoom2TXT")
        self.assertEqual(nb.get("course_name"), cname)

        # (4) T19 contrato portátil recibe el nombre del curso directamente desde 'job'
        portable = portable_class_record(job, campus_host="example.invalid", job_key=key)
        self.assertEqual(portable["course_name"], cname)

        # (5) T09 respaldo ZIP conserva course_name en 'job' al exportar y restaurar
        archive = backup.export_history(self.s, self.root / "respaldo.zip")
        dest_settings = replace(self.s, zoom_user="restaurado")
        backup.restore_history(dest_settings, archive)
        restored_job = StateStore(dest_settings).get("job", key)
        self.assertEqual(restored_job.get("course_name"), cname)

    def test_queue_worker_resolves_course_name_from_store_when_item_omits_it(self):
        drive, cli, _ = self._enable_notebooklm()
        store = StateStore(self.s)
        cid = "_11223_1"
        cname = "Álgebra Lineal"
        mid = "meeting-02"
        key = recording_key(cid, mid)
        class_name = f"Algebra_Semana01_2026-09-02_{key[:8]}"

        WorkLedger(self.s, store).remember_course(
            cid,
            cname,
            [{"meeting_id": mid, "start_time": "2026-09-02 10:00:00", "duration": 60, "name": class_name}],
        )
        self._seed_verified_txt(store, key, status="verifying")

        item = {
            "course_id": cid,
            "meeting_id": mid,
            "name": class_name,
            "job_key": key,
            "play_url": "",
        }
        runner = _FakeNotebookLMRunner()
        with (
            patch.object(pipeline, "descargar_zoom"),
            patch.object(pipeline, "transcribir_con_gemini"),
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
            patch.object(nlm.subprocess, "run", side_effect=runner),
        ):
            workers.QueueWorker([item], "", self.s).run()

        self.assertEqual(store.get("job", key).get("course_name"), cname)
        self.assertTrue((drive / "NotebookLM" / f"NotebookLM_{cname}.txt").is_file())
        self.assertEqual(runner.calls[0], [cli, "create", f"{cname} · Zoom2TXT", "--json"])

    def test_recovery_worker_backfills_course_name_from_catalog_or_course(self):
        drive, cli, _ = self._enable_notebooklm()
        store = StateStore(self.s)
        cid = "_55443_1"
        cname = "Física Moderna"
        mid = "meeting-03"
        key = recording_key(cid, mid)
        class_name = f"Fisica_Semana02_2026-09-08_{key[:8]}"

        # Solo existe en catalog (sin fila 'course' ni 'course_name' en 'job')
        store.put(
            "catalog",
            key,
            course_id=cid,
            course_name=cname,
            meeting_id=mid,
            start_time="2026-09-08 10:00:00",
            name=class_name,
            available=True,
        )
        self._seed_verified_txt(store, key, course_id=cid, meeting_id=mid, status="verifying")

        runner = _FakeNotebookLMRunner()
        job = store.get("job", key)
        self.assertNotIn("course_name", job)
        with (
            patch.object(pipeline, "descargar_zoom"),
            patch.object(pipeline, "transcribir_con_gemini"),
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
            patch.object(nlm.subprocess, "run", side_effect=runner),
        ):
            workers.RecoveryWorker(self.s, job).run()

        self.assertEqual(store.get("job", key).get("course_name"), cname)
        self.assertTrue((drive / "NotebookLM" / f"NotebookLM_{cname}.txt").is_file())
        self.assertEqual(runner.calls[0], [cli, "create", f"{cname} · Zoom2TXT", "--json"])

    def test_legacy_jobs_without_course_name_resolve_in_t22_t23_and_retry_copies(self):
        drive, cli, _ = self._enable_notebooklm()
        store = StateStore(self.s)

        # Caso A: solo 'course' conoce el nombre (sin 'course_name' en 'job')
        cid_a = "_10001_1"
        cname_a = "Química Orgánica"
        key_a = recording_key(cid_a, "m-a")
        store.put("course", cid_a, name=cname_a)
        self._seed_verified_txt(store, key_a, course_id=cid_a, status="sync_pending")

        # Caso B: solo 'catalog' conoce el nombre (sin 'course' ni 'course_name' en 'job')
        cid_b = "_10002_1"
        cname_b = "Economía Internacional"
        key_b = recording_key(cid_b, "m-b")
        store.put("catalog", key_b, course_id=cid_b, course_name=cname_b, meeting_id="m-b")
        self._seed_verified_txt(store, key_b, course_id=cid_b, status="done")

        # T22 directo sobre fila legacy resuelta por 'catalog'
        written_b = bridge.update_course_compendium(self.s, store, cid_b, lambda _: None)
        self.assertEqual(written_b, [drive / "NotebookLM" / f"NotebookLM_{cname_b}.txt"])

        # T23 directo sobre fila legacy resuelta por 'catalog'
        runner_b = _FakeNotebookLMRunner()
        self.assertTrue(nlm.upload_class(self.s, store, key_b, lambda _: None, runner=runner_b))
        self.assertEqual(runner_b.calls[0], [cli, "create", f"{cname_b} · Zoom2TXT", "--json"])
        self.assertEqual(store.get("notebooklm_notebook", cid_b).get("course_name"), cname_b)
        self.assertEqual(store.get("job", key_b).get("course_name"), cname_b)

        # retry_pending_copies sobre fila legacy 'sync_pending' resuelta por 'course'
        store.put("job", key_a, notebooklm_pending=True)
        runner_a = _FakeNotebookLMRunner()
        with patch.object(nlm.subprocess, "run", side_effect=runner_a):
            pipeline.retry_pending_copies(self.s, lambda _: None, threading.Event())

        self.assertEqual(store.get("job", key_a).get("status"), "done")
        self.assertEqual(store.get("job", key_a).get("course_name"), cname_a)
        self.assertTrue((drive / "NotebookLM" / f"NotebookLM_{cname_a}.txt").is_file())
        self.assertEqual(runner_a.calls[0], [cli, "create", f"{cname_a} · Zoom2TXT", "--json"])

    def test_upload_class_manual_and_unknown_course_fallbacks_do_not_pollute_job(self):
        _, cli, _ = self._enable_notebooklm()
        store = StateStore(self.s)

        # Sin course_id -> "Sin curso · Zoom2TXT" y no escribe course_name en 'job'
        key_manual = "manual1234567890abcdef12"
        self._seed_verified_txt(store, key_manual, status="done")
        runner_manual = _FakeNotebookLMRunner()
        self.assertTrue(
            nlm.upload_class(self.s, store, key_manual, lambda _: None, runner=runner_manual)
        )
        self.assertEqual(runner_manual.calls[0], [cli, "create", "Sin curso · Zoom2TXT", "--json"])
        self.assertNotIn("course_name", store.get("job", key_manual))

        # Con course_id sin nombre en ninguna tabla -> cae al course_id pero no lo graba como course_name
        cid_unknown = "_99999_1"
        key_unknown = recording_key(cid_unknown, "m-u")
        self._seed_verified_txt(store, key_unknown, course_id=cid_unknown, status="done")
        runner_unknown = _FakeNotebookLMRunner()
        self.assertTrue(
            nlm.upload_class(self.s, store, key_unknown, lambda _: None, runner=runner_unknown)
        )
        self.assertEqual(
            runner_unknown.calls[0], [cli, "create", f"{cid_unknown} · Zoom2TXT", "--json"]
        )
        self.assertNotIn("course_name", store.get("job", key_unknown))

    def test_backup_preserves_and_sanitizes_job_course_name(self):
        payload = {
            "id": "abc012345678abc012345678",
            "course_id": "_98765_1",
            "course_name": "Derecho Penal https://campus.invalid/secreto?token=ABC123",
            "status": "done",
        }
        cleaned = backup.portable_payload("job", payload["id"], payload)
        self.assertIsNotNone(cleaned)
        self.assertIn("Derecho Penal", cleaned["course_name"])
        self.assertNotIn("ABC123", cleaned["course_name"])
        self.assertNotIn("https://", cleaned["course_name"])
        self.assertEqual(config.Settings().notebooklm_upload, False)
