"""T23. Subida automática experimental a NotebookLM mediante CLI aislada (sin red ni procesos reales)."""

import ast
import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QCheckBox, QDialog, QLabel, QMessageBox, QPushButton

from zoom2txt import config
from zoom2txt import notebooklm_upload as nlm
from zoom2txt.core import pipeline
from zoom2txt.gui.settings_dialog import NotebookLMConnectionTestWorker, SettingsDialog
from zoom2txt.storage import StateStore, digest, safe_name

ROOT = Path(__file__).resolve().parents[1]


class FakeRunner:
    """Doble de subprocess.run que registra cada invocación y responde JSON simulado."""

    def __init__(self, handler=None):
        self.calls: list[dict] = []
        self.handler = handler or self._default_handler
        self._nb_seq = 0
        self._src_seq = 0

    def _default_handler(self, args, kwargs):
        sub = args[1] if len(args) > 1 else ""
        if sub == "list":
            payload = {"notebooks": [{"id": "nb-1", "title": "Curso A · Zoom2TXT"}], "count": 1}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        if sub == "create":
            self._nb_seq += 1
            payload = {"notebook": {"id": f"nb-{self._nb_seq}", "title": args[2]}}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        if sub == "source" and len(args) > 2 and args[2] == "add":
            self._src_seq += 1
            uploaded_path = Path(args[3])
            payload = {
                "source": {
                    "id": f"src-{self._src_seq}",
                    "title": uploaded_path.name,
                    "type": "file",
                    "url": "",
                }
            }
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="Comando no reconocido")

    def __call__(self, args, **kwargs):
        uploaded_copy = None
        uploaded_exists = False
        uploaded_text = ""
        if len(args) > 3 and args[1] == "source" and args[2] == "add":
            uploaded_copy = Path(args[3])
            uploaded_exists = uploaded_copy.is_file()
            if uploaded_exists:
                uploaded_text = uploaded_copy.read_text(encoding="utf-8")
        self.calls.append(
            {
                "args": list(args),
                "kwargs": dict(kwargs),
                "uploaded_copy": uploaded_copy,
                "uploaded_exists_during_call": uploaded_exists,
                "uploaded_text": uploaded_text,
            }
        )
        return self.handler(args, kwargs)


class BlockedNotebookLMWorker(NotebookLMConnectionTestWorker):
    """Hilo de prueba controlado para verificar cierre diferido del diálogo (H33)."""

    def __init__(self, parent=None):
        super().__init__("", "", parent)
        self.release = threading.Event()

    def run(self):
        self.release.wait(5)
        self.finished_test.emit(True, "Conectado: 2 cuadernos")


class NotebookLMUploadTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def _bridge_paths(self) -> tuple[str, str]:
        cli = self.root / "puente" / "venv" / "Scripts" / "notebooklm.exe"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_bytes(b"")
        home = self.root / "puente" / "sesion"
        home.mkdir(parents=True, exist_ok=True)
        return str(cli), str(home)

    def _add_job(
        self,
        store: StateStore,
        key: str,
        title: str,
        text: str,
        *,
        course_id: str = "c1",
        course_name: str = "Derecho Civil",
        status: str = "done",
        pending: bool = False,
    ) -> Path:
        txt = self.s.transcripts_dir / f"{key}.txt"
        txt.write_text(text, encoding="utf-8")
        extra = {"notebooklm_pending": True} if pending else {}
        store.put(
            "job",
            key,
            course_id=course_id,
            course_name=course_name,
            display_name=title,
            status=status,
            txt=str(txt),
            txt_hash=digest(txt),
            **extra,
        )
        return txt

    def test_module_has_no_network_or_unofficial_library_imports(self):
        path = ROOT / "zoom2txt" / "notebooklm_upload.py"
        self.assertTrue(path.is_file())
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module or "")
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        forbidden = (
            "requests",
            "httpx",
            "socket",
            "urllib.request",
            "google",
            "notebooklm",
            "playwright",
        )
        for name in modules:
            self.assertFalse(any(name == f or name.startswith(f + ".") for f in forbidden), name)

    def test_list_create_add_exact_args_env_timeouts_and_windows_flag(self):
        cli, home = self._bridge_paths()
        runner = FakeRunner()
        bridge = nlm.NotebookLMBridge(cli, home, runner=runner)

        notebooks = bridge.list_notebooks()
        self.assertEqual(len(notebooks), 1)
        nb_id = bridge.create_notebook("Derecho Penal · Zoom2TXT")
        self.assertEqual(nb_id, "nb-1")

        src_txt = self.root / "clase_raw_hash.txt"
        src_txt.write_text("Contenido verificado de la clase.", encoding="utf-8")
        title = "Semana 03: Teoría del delito / Parte 1"
        src_id = bridge.add_file(nb_id, src_txt, title)
        self.assertEqual(src_id, "src-1")

        self.assertEqual(len(runner.calls), 3)

        list_call, create_call, add_call = runner.calls
        self.assertEqual(list_call["args"], [cli, "list", "--json"])
        self.assertEqual(list_call["kwargs"]["timeout"], 60)

        self.assertEqual(create_call["args"], [cli, "create", "Derecho Penal · Zoom2TXT", "--json"])
        self.assertEqual(create_call["kwargs"]["timeout"], 60)

        temp_copy = add_call["uploaded_copy"]
        self.assertEqual(
            add_call["args"],
            [
                cli,
                "source",
                "add",
                str(temp_copy),
                "-n",
                "nb-1",
                "--type",
                "file",
                "--json",
                "--timeout",
                "120",
            ],
        )
        self.assertEqual(add_call["kwargs"]["timeout"], 180)
        self.assertEqual(temp_copy.name, f"{safe_name(title)}.txt")
        self.assertTrue(add_call["uploaded_exists_during_call"])
        self.assertEqual(add_call["uploaded_text"], "Contenido verificado de la clase.")
        self.assertFalse(temp_copy.exists())
        self.assertFalse(temp_copy.parent.exists())

        for call in runner.calls:
            kw = call["kwargs"]
            self.assertEqual(kw["env"]["NOTEBOOKLM_HOME"], home)
            self.assertFalse(kw.get("shell", False))
            self.assertEqual(kw["stdin"], subprocess.DEVNULL)
            self.assertTrue(kw["capture_output"])
            if sys.platform == "win32":
                self.assertEqual(kw["creationflags"], subprocess.CREATE_NO_WINDOW)

        # También verifica CREATE_NO_WINDOW explícitamente simulando win32 en cualquier plataforma.
        win_runner = FakeRunner()
        with (
            patch.object(nlm.sys, "platform", "win32"),
            patch.object(nlm.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
        ):
            nlm.NotebookLMBridge(cli, home, runner=win_runner).list_notebooks()
        self.assertEqual(win_runner.calls[0]["kwargs"]["creationflags"], 0x08000000)

    def test_add_file_cleans_temp_copy_even_on_failure(self):
        cli, home = self._bridge_paths()
        src_txt = self.root / "origen.txt"
        src_txt.write_text("Texto de prueba.", encoding="utf-8")

        def failing_handler(args, _kwargs):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="Error temporal")

        runner = FakeRunner(failing_handler)
        bridge = nlm.NotebookLMBridge(cli, home, runner=runner)
        with self.assertRaises(nlm.NotebookLMError):
            bridge.add_file("nb-1", src_txt, "Clase Fallida")
        self.assertEqual(len(runner.calls), 1)
        temp_copy = runner.calls[0]["uploaded_copy"]
        self.assertTrue(runner.calls[0]["uploaded_exists_during_call"])
        self.assertEqual(temp_copy.name, "Clase Fallida.txt")
        self.assertFalse(temp_copy.exists())
        self.assertFalse(temp_copy.parent.exists())

    def test_error_conditions_raise_sanitized_notebooklm_error(self):
        cli, home = self._bridge_paths()
        secret_session = str(Path(home) / "profiles" / "default" / "storage_state.json")

        # Código distinto de 0 con fuga de cookie y ruta de sesión -> saneado y recortado
        def code1_handler(args, _kwargs):
            msg = (
                f"Falló al leer {secret_session} con Cookie: SID=SECRETO_SUPER_PRIVADO "
                + ("x" * 400)
            )
            return subprocess.CompletedProcess(args, 1, stdout="", stderr=msg)

        bridge1 = nlm.NotebookLMBridge(cli, home, runner=FakeRunner(code1_handler))
        with self.assertRaises(nlm.NotebookLMError) as ctx:
            bridge1.list_notebooks()
        err_text = str(ctx.exception)
        self.assertNotIn("storage_state.json", err_text)
        self.assertNotIn(home, err_text)
        self.assertNotIn("SECRETO_SUPER_PRIVADO", err_text)
        self.assertLess(len(err_text), 320)

        # JSON inválido
        def bad_json_handler(args, _kwargs):
            return subprocess.CompletedProcess(args, 0, stdout="{no es json", stderr="")

        bridge2 = nlm.NotebookLMBridge(cli, home, runner=FakeRunner(bad_json_handler))
        with self.assertRaises(nlm.NotebookLMError):
            bridge2.list_notebooks()

        # Timeout
        def timeout_handler(args, kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        bridge3 = nlm.NotebookLMBridge(cli, home, runner=FakeRunner(timeout_handler))
        with self.assertRaises(nlm.NotebookLMError):
            bridge3.create_notebook("Prueba")

        # Ejecutable inexistente
        def missing_handler(_args, _kwargs):
            raise FileNotFoundError("no existe")

        bridge4 = nlm.NotebookLMBridge(cli, home, runner=FakeRunner(missing_handler))
        with self.assertRaises(nlm.NotebookLMError):
            bridge4.list_notebooks()

    def test_upload_class_disabled_or_missing_bridge_does_not_call_runner(self):
        store = StateStore(self.s)
        self._add_job(store, "k1", "Clase 1", "contenido de clase")
        runner = FakeRunner()
        logs: list[str] = []

        # Opción apagada
        self.s.notebooklm_upload = False
        self.assertFalse(nlm.upload_class(self.s, store, "k1", logs.append, runner=runner))
        self.assertEqual(runner.calls, [])

        # Opción encendida pero sin CLI/sesión detectada
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = ""
        self.s.notebooklm_home = ""
        fake_home = self.root / "empty_home"
        fake_home.mkdir()
        with patch.object(Path, "home", return_value=fake_home):
            self.assertFalse(nlm.upload_class(self.s, store, "k1", logs.append, runner=runner))
        self.assertEqual(runner.calls, [])

    def test_upload_class_creates_reuses_notebook_and_is_idempotent(self):
        cli, home = self._bridge_paths()
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        self._add_job(store, "k1", "Semana 1 · Introducción", "texto clase uno")
        self._add_job(store, "k2", "Semana 2 · Contratos", "texto clase dos")

        runner = FakeRunner()
        logs: list[str] = []

        # Primera clase: crea cuaderno + sube fuente
        self.assertTrue(nlm.upload_class(self.s, store, "k1", logs.append, runner=runner))
        self.assertEqual([c["args"][1] for c in runner.calls], ["create", "source"])
        self.assertEqual(runner.calls[0]["args"][2], "Derecho Civil · Zoom2TXT")
        row1 = store.get("job", "k1")
        self.assertEqual(row1["notebooklm_notebook_id"], "nb-1")
        self.assertEqual(row1["notebooklm_source_id"], "src-1")
        self.assertTrue(row1["notebooklm_uploaded_at"])
        self.assertFalse(row1.get("notebooklm_pending"))
        nb_stored = store.get("notebooklm_notebook", "c1")
        self.assertEqual(nb_stored["notebook_id"], "nb-1")

        # Idempotencia: segunda llamada sobre la misma clase no vuelve a invocar la CLI
        self.assertTrue(nlm.upload_class(self.s, store, "k1", logs.append, runner=runner))
        self.assertEqual(len(runner.calls), 2)

        # Segunda clase del mismo curso: reutiliza el cuaderno sin crear otro
        self.assertTrue(nlm.upload_class(self.s, store, "k2", logs.append, runner=runner))
        self.assertEqual(len(runner.calls), 3)
        self.assertEqual(runner.calls[2]["args"][1], "source")
        self.assertEqual(runner.calls[2]["args"][5], "nb-1")
        row2 = store.get("job", "k2")
        self.assertEqual(row2["notebooklm_notebook_id"], "nb-1")
        self.assertEqual(row2["notebooklm_source_id"], "src-2")

    def test_upload_class_recreates_missing_notebook_once(self):
        cli, home = self._bridge_paths()
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        store.put("notebooklm_notebook", "c1", notebook_id="nb-borrado", title="Derecho Civil · Zoom2TXT")
        self._add_job(store, "k1", "Clase 1", "texto uno")

        def missing_once_handler(args, _kwargs):
            if args[1] == "source" and args[5] == "nb-borrado":
                return subprocess.CompletedProcess(
                    args, 1, stdout="", stderr="Error: Notebook nb-borrado not found"
                )
            if args[1] == "create":
                return subprocess.CompletedProcess(
                    args, 0, stdout=json.dumps({"notebook": {"id": "nb-nuevo", "title": args[2]}}), stderr=""
                )
            if args[1] == "source" and args[5] == "nb-nuevo":
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=json.dumps({"source": {"id": "src-ok", "title": Path(args[3]).name, "type": "file", "url": ""}}),
                    stderr="",
                )
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="unexpected")

        runner = FakeRunner(missing_once_handler)
        logs: list[str] = []
        self.assertTrue(nlm.upload_class(self.s, store, "k1", logs.append, runner=runner))
        self.assertEqual([c["args"][1] for c in runner.calls], ["source", "create", "source"])
        self.assertEqual(store.get("notebooklm_notebook", "c1")["notebook_id"], "nb-nuevo")
        self.assertEqual(store.get("job", "k1")["notebooklm_notebook_id"], "nb-nuevo")
        self.assertEqual(store.get("job", "k1")["notebooklm_source_id"], "src-ok")

        # Si también falla con "not found" en el cuaderno recién creado, NO vuelve a recrear en bucle.
        self._add_job(store, "k2", "Clase 2", "texto dos")

        def always_missing_handler(args, _kwargs):
            if args[1] == "create":
                return subprocess.CompletedProcess(
                    args, 0, stdout=json.dumps({"notebook": {"id": "nb-otro", "title": args[2]}}), stderr=""
                )
            return subprocess.CompletedProcess(
                args, 1, stdout="", stderr="Error: Notebook not found"
            )

        runner2 = FakeRunner(always_missing_handler)
        self.assertFalse(nlm.upload_class(self.s, store, "k2", logs.append, runner=runner2))
        self.assertEqual([c["args"][1] for c in runner2.calls], ["source", "create", "source"])
        self.assertTrue(store.get("job", "k2").get("notebooklm_pending"))

    def test_upload_failure_marks_pending_logs_notebooklm_and_never_raises(self):
        cli, home = self._bridge_paths()
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        self._add_job(store, "k1", "Clase 1", "contenido verificado")

        def fail_handler(args, _kwargs):
            return subprocess.CompletedProcess(
                args,
                1,
                stdout="",
                stderr=f"Auth expired at {home}\\profiles\\default\\storage_state.json Authorization: Bearer TOKEN_SECRETO",
            )

        runner = FakeRunner(fail_handler)
        logs: list[str] = []
        result = nlm.upload_class(self.s, store, "k1", logs.append, runner=runner)
        self.assertFalse(result)
        row = store.get("job", "k1")
        self.assertTrue(row.get("notebooklm_pending"))
        self.assertFalse(row.get("notebooklm_source_id"))
        joined = "\n".join(logs)
        self.assertIn("NotebookLM", joined)
        self.assertNotIn("storage_state.json", joined)
        self.assertNotIn(home, joined)
        self.assertNotIn("TOKEN_SECRETO", joined)

    def test_retry_pending_uploads_uploads_intact_pending_and_respects_cancel(self):
        cli, home = self._bridge_paths()
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        self._add_job(store, "p1", "Pendiente 1", "texto uno", pending=True)
        self._add_job(store, "p2", "Pendiente 2", "texto dos", pending=True)
        bad_txt = self._add_job(store, "danada", "Dañada", "original", pending=True)
        bad_txt.write_text("alterado sin hash", encoding="utf-8")
        self._add_job(store, "normal", "Sin pendiente", "no tocar", pending=False)

        runner = FakeRunner()
        logs: list[str] = []
        cancel = threading.Event()
        count = nlm.retry_pending_uploads(self.s, store, logs.append, cancel, runner=runner)
        self.assertEqual(count, 2)
        self.assertTrue(store.get("job", "p1")["notebooklm_source_id"])
        self.assertFalse(store.get("job", "p1").get("notebooklm_pending"))
        self.assertTrue(store.get("job", "p2")["notebooklm_source_id"])
        self.assertFalse(store.get("job", "p2").get("notebooklm_pending"))
        self.assertFalse(store.get("job", "danada").get("notebooklm_source_id"))
        self.assertFalse(store.get("job", "normal").get("notebooklm_source_id"))

        # Con cancel activo no sube nada
        self._add_job(store, "p3", "Pendiente 3", "texto tres", pending=True)
        cancel.set()
        runner2 = FakeRunner()
        self.assertEqual(nlm.retry_pending_uploads(self.s, store, logs.append, cancel, runner=runner2), 0)
        self.assertEqual(runner2.calls, [])

    def test_settings_round_trip_and_old_settings_defaults(self):
        self.s.blackboard_url = "https://example.invalid"
        defaults = config.Settings()
        self.assertIs(defaults.notebooklm_upload, False)
        self.assertEqual(defaults.notebooklm_cli, "")
        self.assertEqual(defaults.notebooklm_home, "")

        # settings.json antiguo sin las nuevas claves -> valores por defecto
        config.SETTINGS_FILE.write_text(
            json.dumps({"blackboard_url": self.s.blackboard_url}), encoding="utf-8"
        )
        old_loaded = config.Settings.load()
        self.assertIs(old_loaded.notebooklm_upload, False)
        self.assertEqual(old_loaded.notebooklm_cli, "")
        self.assertEqual(old_loaded.notebooklm_home, "")

        # Round-trip completo
        cli, home = self._bridge_paths()
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        self.s.save()
        loaded = config.Settings.load()
        self.assertIs(loaded.notebooklm_upload, True)
        self.assertEqual(loaded.notebooklm_cli, cli)
        self.assertEqual(loaded.notebooklm_home, home)
        self.assertEqual(loaded.effective_notebooklm_bridge(), (cli, home))

    def test_detect_bridge_with_temporary_home(self):
        fake_home = self.root / "fake_user_home"
        fake_home.mkdir()
        with patch.object(Path, "home", return_value=fake_home):
            self.assertEqual(nlm.detect_bridge(), ("", ""))

            cli = fake_home / "Apps" / "notebooklm-puente" / "venv" / "Scripts" / "notebooklm.exe"
            cli.parent.mkdir(parents=True, exist_ok=True)
            cli.write_bytes(b"")
            # Falta carpeta sesion
            self.assertEqual(nlm.detect_bridge(), ("", ""))

            sesion = fake_home / "Apps" / "notebooklm-puente" / "sesion"
            sesion.mkdir(parents=True, exist_ok=True)
            self.assertEqual(nlm.detect_bridge(), (str(cli), str(sesion)))

            # Settings con ambos textos vacíos usa detect_bridge()
            empty_settings = config.Settings(notebooklm_cli="", notebooklm_home="")
            self.assertEqual(empty_settings.effective_notebooklm_bridge(), (str(cli), str(sesion)))

    def test_pipeline_calls_upload_and_tolerates_failure_and_retry_copies_runs_pending(self):
        cli, home = self._bridge_paths()
        drive = self.root / "copia"
        drive.mkdir()
        self.s.drive_dir = str(drive)
        self.s.notebooklm_upload = True
        self.s.notebooklm_cli = cli
        self.s.notebooklm_home = home
        store = StateStore(self.s)
        txt = self._add_job(store, "clase1", "Clase 1", "texto verificado", status="verifying")

        # Si la subida falla, la clase sigue terminando como 'done' con su TXT íntegro.
        def failing_runner(args, **_kwargs):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="sin sesión")

        with (
            patch.object(pipeline, "descargar_zoom") as download,
            patch.object(pipeline, "transcribir_con_gemini") as transcribe,
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
            patch.object(nlm.subprocess, "run", side_effect=failing_runner),
        ):
            result, _ = pipeline.run_pipeline(
                "",
                "",
                "Clase 1",
                self.s,
                lambda _: None,
                lambda _: None,
                threading.Event(),
                job_key="clase1",
            )
        self.assertEqual(result, txt)
        download.assert_not_called()
        transcribe.assert_not_called()
        job = store.get("job", "clase1")
        self.assertEqual(job["status"], "done")
        self.assertFalse(job.get("paused"))
        self.assertTrue(job.get("notebooklm_pending"))

        # retry_pending_copies reintenta las subidas pendientes al final
        runner = FakeRunner()
        with patch.object(nlm.subprocess, "run", side_effect=runner):
            pipeline.retry_pending_copies(self.s, lambda _: None, threading.Event())
        job_after = store.get("job", "clase1")
        self.assertEqual(job_after["notebooklm_source_id"], "src-1")
        self.assertFalse(job_after.get("notebooklm_pending"))

        # Con la opción apagada, run_pipeline y retry_pending_copies no invocan ningún proceso
        self.s.notebooklm_upload = False
        self._add_job(store, "clase2", "Clase 2", "otro texto", status="verifying", pending=True)
        with (
            patch.object(pipeline, "descargar_zoom"),
            patch.object(pipeline, "transcribir_con_gemini"),
            patch("zoom2txt.rag_engine.auto_ingest_transcript"),
            patch.object(nlm.subprocess, "run") as proc_run,
        ):
            pipeline.run_pipeline(
                "",
                "",
                "Clase 2",
                self.s,
                lambda _: None,
                lambda _: None,
                threading.Event(),
                job_key="clase2",
            )
            pipeline.retry_pending_copies(self.s, lambda _: None, threading.Event())
        proc_run.assert_not_called()

    def test_settings_dialog_notebooklm_section_saves_and_waits_for_worker_on_close(self):
        self.s.blackboard_url = "https://example.invalid"
        cli, home = self._bridge_paths()
        dialog = SettingsDialog(self.s)
        self.addCleanup(dialog.close)

        labels_text = "\n".join(lbl.text() for lbl in dialog.findChildren(QLabel))
        self.assertIn("NotebookLM (experimental, no oficial)", labels_text)
        self.assertIn("notebooklm-py", dialog.notebooklm_warning_lbl.text())
        self.assertIn("notebooklm login --browser msedge", dialog.notebooklm_warning_lbl.text())
        self.assertIn("NOTEBOOKLM_HOME", dialog.notebooklm_warning_lbl.text())

        checkboxes = [
            cb
            for cb in dialog.findChildren(QCheckBox)
            if cb.text() == "Subir cada clase a NotebookLM automáticamente"
        ]
        self.assertEqual(len(checkboxes), 1)
        self.assertFalse(checkboxes[0].isChecked())

        examinar_btns = [b for b in dialog.findChildren(QPushButton) if "Examinar" in b.text()]
        self.assertGreaterEqual(len(examinar_btns), 2)

        # Guardar ajustes de NotebookLM
        dialog.notebooklm_upload_chk.setChecked(True)
        dialog.notebooklm_cli_edit.setText(cli)
        dialog.notebooklm_home_edit.setText(home)
        with patch.object(QMessageBox, "warning") as warning:
            dialog._save()
        warning.assert_not_called()
        loaded = config.Settings.load()
        self.assertTrue(loaded.notebooklm_upload)
        self.assertEqual(loaded.notebooklm_cli, cli)
        self.assertEqual(loaded.notebooklm_home, home)

        # Probar conexión con test_notebooklm_connection simulado
        runner = FakeRunner()
        ok, msg = nlm.test_notebooklm_connection(cli, home, runner=runner)
        self.assertTrue(ok)
        self.assertEqual(msg, "Conectado: 1 cuadernos")

        # Cierre diferido mientras el hilo de prueba está vivo (H33)
        dialog2 = SettingsDialog(self.s)
        worker = BlockedNotebookLMWorker(dialog2)
        dialog2._notebooklm_test_worker = worker
        finished = []
        dialog2.finished.connect(finished.append)
        dialog2.show()
        worker.start()
        try:
            dialog2.reject()
            self.assertTrue(dialog2.isVisible())
            self.assertEqual(finished, [])
            worker.release.set()
            deadline = time.monotonic() + 3
            while dialog2.isVisible() and time.monotonic() < deadline:
                base.APP.processEvents()
                time.sleep(0.01)
            self.assertFalse(dialog2.isVisible())
            self.assertEqual(finished, [QDialog.DialogCode.Rejected])
        finally:
            worker.release.set()
            worker.wait(5000)
            dialog2.hide()

    def test_proposal_documents_notebooklm_py_experiment(self):
        doc = (ROOT / "docs" / "PROPUESTA_NOTEBOOKLM.md").read_text(encoding="utf-8-sig")
        self.assertIn("## Experimento con notebooklm-py (26-nov-2026)", doc)
        for expected in (
            "notebooklm-py[browser]==0.8.6",
            "msedge",
            "NOTEBOOKLM_HOME",
            "MCP",
            "Claude Code",
        ):
            self.assertIn(expected, doc)
