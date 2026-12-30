"""F103 · Reintento automático de NotebookLM, entorno mínimo, temporal privado y marcas en sync_contract."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_hardening as base
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMessageBox
from v33_cache_fixtures import write_cache
from v33_ui_fixtures import window_for

from zoom2txt import backup, config
from zoom2txt import notebooklm_upload as nlm
from zoom2txt.core import pipeline
from zoom2txt.gui.workers import CleanupWorker
from zoom2txt.housekeeping import sweep_stale_secrets
from zoom2txt.storage import StateStore, digest
from zoom2txt.sync_contract import portable_class_record
from zoom2txt.transcription import gemini_engine as ge


class FakeNotebookLMRunner:
    """Doble determinista de subprocess.run que registra args, env y ruta temporal."""

    def __init__(self, handler=None):
        self.calls: list[dict] = []
        self.handler = handler or self._default_handler
        self._nb_seq = 0
        self._src_seq = 0

    def _default_handler(self, args, _kwargs):
        sub = args[1] if len(args) > 1 else ""
        if sub == "list":
            payload = {"notebooks": [{"id": "nb-1", "title": "Curso · Zoom2TXT"}], "count": 1}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        if sub == "create":
            self._nb_seq += 1
            payload = {"notebook": {"id": f"nb-{self._nb_seq}", "title": args[2]}}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        if sub == "source" and len(args) > 2 and args[2] == "add":
            self._src_seq += 1
            uploaded = Path(args[3])
            payload = {
                "source": {
                    "id": f"src-{self._src_seq}",
                    "title": uploaded.name,
                    "type": "file",
                    "url": "",
                }
            }
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="Comando no reconocido")

    def __call__(self, args, **kwargs):
        uploaded_copy = None
        uploaded_exists = False
        if len(args) > 3 and args[1] == "source" and args[2] == "add":
            uploaded_copy = Path(args[3])
            uploaded_exists = uploaded_copy.is_file()
        self.calls.append(
            {
                "args": list(args),
                "env": dict(kwargs.get("env") or {}),
                "kwargs": dict(kwargs),
                "uploaded_copy": uploaded_copy,
                "uploaded_exists_during_call": uploaded_exists,
            }
        )
        return self.handler(args, kwargs)


class NotebookLMHardeningTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def _bridge_paths(self) -> tuple[str, str]:
        cli = self.root / "puente" / "venv" / "Scripts" / "notebooklm.exe"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_bytes(b"")
        home = self.root / "puente" / "sesion"
        home.mkdir(parents=True, exist_ok=True)
        return str(cli), str(home)

    def _add_pending_job(self, store: StateStore, key: str, title: str, text: str) -> Path:
        txt = self.s.transcripts_dir / f"{key}.txt"
        txt.write_text(text, encoding="utf-8")
        store.put(
            "job",
            key,
            course_id="c1",
            course_name="Derecho Constitucional",
            display_name=title,
            status="done",
            txt=str(txt),
            txt_hash=digest(txt),
            notebooklm_pending=True,
        )
        return txt

    def _wait_worker(self, worker, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while worker is not None and worker.isRunning() and time.monotonic() < deadline:
            base.APP.processEvents()
            time.sleep(0.01)
        if worker is not None:
            self.assertTrue(worker.wait(5000))
        base.APP.processEvents()

    def test_cli_receives_minimal_env_without_api_keys_tokens_or_secrets(self):
        cli, home = self._bridge_paths()
        src_txt = self.root / "clase.txt"
        src_txt.write_text("Contenido verificado de prueba.", encoding="utf-8")

        injected_env = {
            "SYSTEMROOT": r"C:\Windows",
            "WINDIR": r"C:\Windows",
            "PATH": r"C:\Windows\System32",
            "PATHEXT": ".COM;.EXE;.BAT",
            "TEMP": str(self.root / "sys_temp"),
            "TMP": str(self.root / "sys_temp"),
            "USERPROFILE": str(self.root / "user"),
            "HOMEDRIVE": "C:",
            "HOMEPATH": r"\Users\example",
            "APPDATA": str(self.root / "appdata"),
            "LOCALAPPDATA": str(self.root / "localappdata"),
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
            "PROCESSOR_ARCHITECTURE": "AMD64",
            "NUMBER_OF_PROCESSORS": "8",
            "GEMINI_API_KEY": "AIza-secreto-gemini",
            "GOOGLE_API_KEY": "AIza-secreto-google",
            "OTHER_API_KEY": "clave-extra",
            "OAUTH_TOKEN": "tok-privado",
            "SESSION_TOKEN_V2": "tok-sesion",
            "CLIENT_SECRET": "sec-cliente",
            "APP_SECRET_KEY": "sec-app",
            "ZOOM_PASSWORD": "clave-zoom",
            "UNRELATED_ENV": "no-debe-pasar",
        }
        allowed = {
            "SYSTEMROOT",
            "WINDIR",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
            "APPDATA",
            "LOCALAPPDATA",
            "COMSPEC",
            "PROCESSOR_ARCHITECTURE",
            "NUMBER_OF_PROCESSORS",
            "NOTEBOOKLM_HOME",
        }

        runner = FakeNotebookLMRunner()
        bridge = nlm.NotebookLMBridge(cli, home, runner=runner)
        with patch.dict(os.environ, injected_env, clear=True):
            bridge.list_notebooks()
            nb_id = bridge.create_notebook("Curso · Zoom2TXT")
            bridge.add_file(nb_id, src_txt, "Clase 1")

        self.assertEqual(len(runner.calls), 3)
        for call in runner.calls:
            env = call["env"]
            self.assertEqual(env["NOTEBOOKLM_HOME"], home)
            self.assertEqual({k.upper() for k in env}, allowed)
            for key in env:
                upper = key.upper()
                self.assertFalse(upper.endswith("_API_KEY"), key)
                self.assertNotIn("TOKEN", upper)
                self.assertNotIn("SECRET", upper)

    def test_temp_copy_uses_private_data_dir_tmp_and_cleans_on_success_and_failure(self):
        cli, home = self._bridge_paths()
        src_txt = self.root / "clase_con_alumnos.txt"
        src_txt.write_text("Participación de estudiante sintético.", encoding="utf-8")
        private_tmp = (Path(config.DATA_DIR) / "tmp").resolve()
        system_tmp = Path(tempfile.gettempdir()).resolve()
        self.assertNotEqual(private_tmp, system_tmp)

        # Caso exitoso
        ok_runner = FakeNotebookLMRunner()
        bridge_ok = nlm.NotebookLMBridge(cli, home, runner=ok_runner)
        bridge_ok.add_file("nb-1", src_txt, "Grupo Ana y Luis · Semana 4")
        copy_ok = ok_runner.calls[0]["uploaded_copy"]
        self.assertTrue(ok_runner.calls[0]["uploaded_exists_during_call"])
        self.assertTrue(copy_ok.resolve().is_relative_to(private_tmp))
        self.assertFalse(copy_ok.exists())
        self.assertFalse(copy_ok.parent.exists())

        # Caso con fallo en la CLI: también crea dentro de DATA_DIR/tmp y siempre limpia
        def fail_handler(args, _kwargs):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="fallo de prueba")

        fail_runner = FakeNotebookLMRunner(fail_handler)
        bridge_fail = nlm.NotebookLMBridge(cli, home, runner=fail_runner)
        with self.assertRaises(nlm.NotebookLMError):
            bridge_fail.add_file("nb-1", src_txt, "Grupo Ana y Luis · Fallo")
        copy_fail = fail_runner.calls[0]["uploaded_copy"]
        self.assertTrue(fail_runner.calls[0]["uploaded_exists_during_call"])
        self.assertTrue(copy_fail.resolve().is_relative_to(private_tmp))
        self.assertFalse(copy_fail.exists())
        self.assertFalse(copy_fail.parent.exists())

        # sweep_stale_secrets también barre restos antiguos zoom2txt-nlm-* en DATA_DIR/tmp
        now = 1_800_000_000
        stale = private_tmp / "zoom2txt-nlm-antiguo"
        recent = private_tmp / "zoom2txt-nlm-reciente"
        for folder, stamp in ((stale, now - 86_400), (recent, now - 1)):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "Alumno.txt").write_text("resto", encoding="utf-8")
            os.utime(folder, (stamp, stamp))
        self.assertEqual(sweep_stale_secrets(self.s, now=now), 1)
        self.assertFalse(stale.exists())
        self.assertTrue(recent.exists())

    def test_main_window_periodic_timer_retries_pending_only_when_enabled(self):
        cli, home = self._bridge_paths()
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        self._add_pending_job(store, "p1", "Semana 1 · Pendiente", "texto clase uno")

        # Opción desactivada: el temporizador periódico no lanza worker ni invoca CLI
        self.s.notebooklm_upload = False
        runner_off = FakeNotebookLMRunner()
        with (
            window_for(self.s) as window,
            patch.object(nlm.subprocess, "run", side_effect=runner_off),
        ):
            self.assertFalse(hasattr(window, "_cleanup_timer"))
            window._backlog_timer.timeout.emit()
            base.APP.processEvents()
            self.assertIsNone(window.cleanup_worker)
            self.assertEqual(runner_off.calls, [])

        # Opción activa: el temporizador periódico lanza CleanupWorker en segundo plano y sube
        self.s.notebooklm_upload = True
        runner_on = FakeNotebookLMRunner()
        with (
            window_for(self.s) as window,
            patch.object(nlm.subprocess, "run", side_effect=runner_on),
        ):
            window._backlog_timer.timeout.emit()
            self.assertIsNotNone(window.cleanup_worker)
            self._wait_worker(window.cleanup_worker)
            row = store.get("job", "p1")
            self.assertEqual(row["notebooklm_source_id"], "src-1")
            self.assertFalse(row.get("notebooklm_pending"))
            self.assertEqual([c["args"][1] for c in runner_on.calls], ["create", "source"])

            # En el siguiente ciclo ya no hay pendientes: no crea un segundo worker
            prev_worker = window.cleanup_worker
            window._backlog_timer.timeout.emit()
            base.APP.processEvents()
            self.assertIs(window.cleanup_worker, prev_worker)
            self.assertEqual(len(runner_on.calls), 2)

    def test_periodic_worker_respects_cancel_without_blocking_ui(self):
        cli, home = self._bridge_paths()
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        self._add_pending_job(store, "p1", "Pendiente 1", "texto uno")
        self._add_pending_job(store, "p2", "Pendiente 2", "texto dos")

        started_first = threading.Event()
        release_first = threading.Event()
        base_runner = FakeNotebookLMRunner()

        def blocking_handler(args, kwargs):
            if len(args) > 2 and args[1] == "source" and args[2] == "add":
                started_first.set()
                release_first.wait(5)
            return base_runner._default_handler(args, kwargs)

        runner = FakeNotebookLMRunner(blocking_handler)

        with (
            window_for(self.s) as window,
            patch.object(nlm.subprocess, "run", side_effect=runner),
        ):
            window._backlog_timer.timeout.emit()
            worker = window.cleanup_worker
            self.assertIsNotNone(worker)
            # La señal retornó sin bloquear la interfaz mientras el hilo espera
            self.assertTrue(started_first.wait(5))
            self.assertTrue(worker.isRunning())

            # Cancelar al cerrar la ventana usa el mismo cancel_event del worker
            event = QCloseEvent()
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                window.closeEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertTrue(worker.cancel_event.is_set())

            release_first.set()
            self._wait_worker(worker)

            # La segunda clase pendiente no llegó a subirse tras la cancelación
            add_calls = [c for c in runner.calls if len(c["args"]) > 2 and c["args"][1] == "source"]
            self.assertEqual(len(add_calls), 1)
            uploaded = [
                k for k in ("p1", "p2") if store.get("job", k).get("notebooklm_source_id")
            ]
            remaining = [k for k in ("p1", "p2") if store.get("job", k).get("notebooklm_pending")]
            self.assertEqual(len(uploaded), 1)
            self.assertEqual(len(remaining), 1)

        # Un CleanupWorker ya cancelado antes de arrancar no invoca el runner
        cancelled_runner = FakeNotebookLMRunner()
        pre_cancelled = CleanupWorker(self.s, runner=cancelled_runner)
        pre_cancelled.cancel()
        pre_cancelled.run()
        self.assertEqual(cancelled_runner.calls, [])

    def test_sync_contract_reflects_time_marks_from_confirmed_transcript(self):
        store = StateStore(self.s)

        # 1) Cierre desde caché (assemble_cached -> _confirm_transcript)
        for index, enabled in enumerate((True, False), start=1):
            with self.subTest(path="cache", txt_time_marks=enabled):
                key = f"{index}" * 24
                self.s.txt_time_marks = enabled
                source = f"aa{index:02d}" * 16
                store.put(
                    "job",
                    key,
                    course_id="c1",
                    course_name="Derecho Civil",
                    recording_id=f"rec-{index}",
                    status="transcribing",
                    video_hash=source,
                )
                write_cache(self.s, key, ["Primera frase de clase.", "Segunda frase final."], source=source)
                with (
                    patch.object(pipeline, "load_gemini_api_key", return_value=""),
                    patch("zoom2txt.rag_engine.auto_ingest_transcript"),
                ):
                    pipeline.run_pipeline(
                        "",
                        "",
                        f"Clase {index}",
                        self.s,
                        lambda _: None,
                        lambda _: None,
                        threading.Event(),
                        job_key=key,
                    )
                row = store.get("job", key)
                self.assertIs(row["gemini_stats"]["has_time_marks"], enabled)
                portable = portable_class_record(row, campus_host="example.invalid", job_key=key)
                self.assertIs(portable["has_time_marks"], enabled)

        # 2) Transcripción normal (transcribir_con_gemini -> _confirm_transcript), incluso si stats omite la clave
        for index, enabled in enumerate((True, False), start=3):
            with self.subTest(path="normal", txt_time_marks=enabled):
                key = f"{index}" * 24
                self.s.txt_time_marks = enabled
                store.put(
                    "job",
                    key,
                    course_id="c1",
                    course_name="Derecho Civil",
                    recording_id=f"rec-{index}",
                )

                def fake_download(*args, **_kwargs):
                    target = Path(args[3]) / "clase.mp4"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"\x00\x00\x00\x18ftypmp42video")
                    return target

                def fake_transcribe(_media, name, folder, *_args, time_marks=False, **_kwargs):
                    folder.mkdir(parents=True, exist_ok=True)
                    path = folder / f"{name}_Para_NotebookLM.txt"
                    path.write_text(
                        "[~0:00] Texto de prueba.\n" if time_marks else "Texto de prueba.\n",
                        encoding="utf-8",
                    )
                    return path, {
                        "pieces": 1,
                        "words": 3,
                        "models": {ge.MODEL: 1},
                        "warnings": [],
                        "quality_known": True,
                    }

                with (
                    patch.object(pipeline, "load_gemini_api_key", return_value="clave-ficticia-123"),
                    patch.object(pipeline, "descargar_zoom", side_effect=fake_download),
                    patch.object(pipeline, "transcribir_con_gemini", side_effect=fake_transcribe),
                    patch("zoom2txt.rag_engine.auto_ingest_transcript"),
                ):
                    pipeline.run_pipeline(
                        "https://campus.zoom.us/rec/play/sintetico",
                        "",
                        f"Clase {index}",
                        self.s,
                        lambda _: None,
                        lambda _: None,
                        threading.Event(),
                        job_key=key,
                    )
                row = store.get("job", key)
                self.assertIs(row["gemini_stats"]["has_time_marks"], enabled)
                portable = portable_class_record(row, campus_host="example.invalid", job_key=key)
                self.assertIs(portable["has_time_marks"], enabled)

        # 3) Respaldo portátil preserva has_time_marks en gemini_stats
        archive = backup.export_history(self.s, self.root / "respaldo.zip")
        restored_dir = self.root / "restaurado"
        restored_dir.mkdir()
        with patch.object(config, "DATA_DIR", restored_dir):
            backup.restore_history(self.s, archive)
            restored = StateStore(self.s).get("job", "1" * 24)
            self.assertIs(restored["gemini_stats"]["has_time_marks"], True)
            self.assertIs(
                portable_class_record(restored, campus_host="example.invalid", job_key="1" * 24)[
                    "has_time_marks"
                ],
                True,
            )


if __name__ == "__main__":
    unittest.main()
