"""Subida automática opcional y experimental de clases a NotebookLM.

Usa la CLI comunitaria no oficial ``notebooklm-py`` como proceso externo
aislado (``subprocess.run`` sin ``shell=True``). La aplicación nunca importa
``notebooklm-py`` ni ``playwright``, no agrega dependencias y nunca lee, copia
ni registra las cookies ni el contenido de ``storage_state.json``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from zoom2txt import config
from zoom2txt.security import redact
from zoom2txt.storage import file_ok, resolve_course_name, safe_name

LIST_TIMEOUT = 60
CREATE_TIMEOUT = 60
ADD_FILE_TIMEOUT = 180
CLI_ADD_TIMEOUT = 120
MAX_CLI_DETAIL = 240

_MINIMAL_ENV_KEYS: tuple[str, ...] = (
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
)
_MINIMAL_ENV_KEYS_UPPER = frozenset(_MINIMAL_ENV_KEYS)

_STORAGE_STATE_PATH_RE = re.compile(r"""(?i)(?:[a-z]:)?[^\s"'<>]*storage_state\.json""")


def _minimal_cli_env(home: str) -> dict[str, str]:
    """Construye un entorno mínimo para la CLI externa sin claves ni secretos de la app."""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key.upper() in _MINIMAL_ENV_KEYS_UPPER:
            env[key] = value
    env["NOTEBOOKLM_HOME"] = home
    return env


class NotebookLMError(RuntimeError):
    """Error al invocar la CLI externa de NotebookLM, siempre con mensaje saneado."""


def _sanitize_cli_text(text: object, home: str = "", limit: int = MAX_CLI_DETAIL) -> str:
    """Sanea y recorta cualquier texto proveniente de la CLI antes de mostrarlo o registrarlo.

    Elimina la ruta de la carpeta de sesión y cualquier referencia a ``storage_state.json``,
    pasa el resultado por ``redact()`` y recorta su longitud.
    """
    raw = str(text or "")
    if home:
        variants: set[str] = {home, home.replace("\\", "/"), home.replace("/", "\\")}
        with suppress(OSError, ValueError):
            resolved = str(Path(home).resolve())
            variants.update(
                {resolved, resolved.replace("\\", "/"), resolved.replace("/", "\\")}
            )
        for variant in sorted((v for v in variants if v), key=len, reverse=True):
            raw = re.sub(re.escape(variant), "[carpeta de sesión]", raw, flags=re.IGNORECASE)
    raw = _STORAGE_STATE_PATH_RE.sub("[archivo de sesión]", raw)
    cleaned = " ".join(redact(raw).split())
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _decode_output(value: object) -> str:
    """Convierte la salida capturada del proceso (str o bytes) a texto UTF-8."""
    if value is None:
        return ""
    if isinstance(value, bytes | bytearray):
        return value.decode("utf-8", errors="replace")
    return str(value)


def detect_bridge(user_home: Path | None = None) -> tuple[str, str]:
    """Detecta la instalación aislada de ``notebooklm-py`` en la carpeta del usuario.

    Si existen ``<home>/Apps/notebooklm-puente/venv/Scripts/notebooklm.exe`` y la
    carpeta ``sesion`` a su lado, devuelve ``(ruta_cli, ruta_sesion)``; si no, ``('', '')``.
    """
    root = Path(user_home) if user_home is not None else Path.home()
    base = root / "Apps" / "notebooklm-puente"
    cli = base / "venv" / "Scripts" / "notebooklm.exe"
    home = base / "sesion"
    try:
        if cli.is_file() and home.is_dir():
            return str(cli), str(home)
    except OSError:
        return "", ""
    return "", ""


def resolve_bridge_paths(settings) -> tuple[str, str]:
    """Devuelve ``(cli, home)`` desde ``settings``, o ``detect_bridge()`` si ambos están vacíos."""
    cli = str(getattr(settings, "notebooklm_cli", "") or "").strip()
    home = str(getattr(settings, "notebooklm_home", "") or "").strip()
    if not cli and not home:
        return detect_bridge()
    return cli, home


def _is_notebook_missing_error(exc: NotebookLMError) -> bool:
    """Indica si el error de la CLI sugiere que el cuaderno remoto ya no existe."""
    low = str(exc).lower()
    if "no such file" in low or "file not found" in low or "no se encontró el archivo" in low:
        return False
    markers = (
        "notebook not found",
        "cuaderno no encontrado",
        "cuaderno no existe",
        "does not exist",
        "not_found",
        "not found",
        "no existe",
        "404",
    )
    return any(marker in low for marker in markers)


class NotebookLMBridge:
    """Puente aislado hacia la CLI externa ``notebooklm`` mediante ``subprocess.run``."""

    def __init__(self, cli: str, home: str, runner=subprocess.run) -> None:
        self.cli = str(cli or "").strip()
        self.home = str(home or "").strip()
        self._runner = runner

    def _run(self, args: list[str], *, timeout: int) -> dict:
        """Ejecuta la CLI con ``NOTEBOOKLM_HOME``, sin shell y devolviendo el JSON parseado."""
        if not self.cli:
            raise NotebookLMError("Falta la ruta del ejecutable de NotebookLM.")
        if not self.home:
            raise NotebookLMError("Falta la carpeta de sesión de NotebookLM.")

        env = _minimal_cli_env(self.home)
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "env": env,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        cmd = [self.cli, *args]
        try:
            result = self._runner(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise NotebookLMError(
                f"La CLI de NotebookLM tardó más de {timeout} s y se canceló."
            ) from exc
        except FileNotFoundError as exc:
            raise NotebookLMError(
                "No se encontró el ejecutable de notebooklm-py. Revisa la ruta en Ajustes."
            ) from exc
        except OSError as exc:
            detail = _sanitize_cli_text(exc, self.home)
            raise NotebookLMError(
                f"No se pudo ejecutar la CLI de NotebookLM: {detail}"
            ) from exc

        stdout = _decode_output(getattr(result, "stdout", ""))
        stderr = _decode_output(getattr(result, "stderr", ""))
        returncode = getattr(result, "returncode", 1)
        if returncode != 0:
            detail = _sanitize_cli_text(stderr.strip() or stdout.strip(), self.home)
            if detail:
                raise NotebookLMError(
                    f"La CLI de NotebookLM falló (código {returncode}): {detail}"
                )
            raise NotebookLMError(
                f"La CLI de NotebookLM falló (código {returncode}). "
                "Verifica que la sesión siga activa."
            )

        try:
            parsed = json.loads(stdout)
        except (ValueError, TypeError) as exc:
            raise NotebookLMError(
                "La CLI de NotebookLM devolvió una respuesta JSON inválida."
            ) from exc
        if not isinstance(parsed, dict):
            raise NotebookLMError(
                "La CLI de NotebookLM devolvió un formato inesperado."
            )
        return parsed

    def list_notebooks(self) -> list[dict]:
        """Lista los cuadernos disponibles en la sesión configurada."""
        data = self._run(["list", "--json"], timeout=LIST_TIMEOUT)
        notebooks = data.get("notebooks")
        if not isinstance(notebooks, list) or not all(isinstance(n, dict) for n in notebooks):
            raise NotebookLMError(
                "La CLI de NotebookLM no devolvió una lista válida de cuadernos."
            )
        return notebooks

    def create_notebook(self, title: str) -> str:
        """Crea un cuaderno nuevo en NotebookLM y devuelve su identificador."""
        clean_title = str(title or "").strip() or "Zoom2TXT"
        data = self._run(["create", clean_title, "--json"], timeout=CREATE_TIMEOUT)
        notebook = data.get("notebook")
        notebook_id = (
            str(notebook.get("id") or "").strip() if isinstance(notebook, dict) else ""
        )
        if not notebook_id:
            raise NotebookLMError(
                "La CLI de NotebookLM no devolvió el identificador del cuaderno creado."
            )
        return notebook_id

    def add_file(self, notebook_id: str, path: Path | str, title: str) -> str:
        """Sube un archivo TXT a un cuaderno usando una copia temporal nombrada con el título.

        La CLI toma el nombre del archivo como título de la fuente; por eso se copia
        a una carpeta temporal como ``f'{safe_name(title)}.txt'`` y se elimina al
        terminar incluso si la subida falla.
        """
        clean_notebook = str(notebook_id or "").strip()
        if not clean_notebook:
            raise NotebookLMError("Falta el identificador del cuaderno de NotebookLM.")
        source_path = Path(path)
        if not source_path.is_file():
            raise NotebookLMError(
                "No se encontró el archivo de transcripción para subir a NotebookLM."
            )

        private_tmp = Path(config.DATA_DIR) / "tmp"
        private_tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp_name = f"{safe_name(title)}.txt"
        with tempfile.TemporaryDirectory(prefix="zoom2txt-nlm-", dir=str(private_tmp)) as temp_dir:
            temp_file = Path(temp_dir) / temp_name
            shutil.copyfile(source_path, temp_file)
            data = self._run(
                [
                    "source",
                    "add",
                    str(temp_file),
                    "-n",
                    clean_notebook,
                    "--type",
                    "file",
                    "--json",
                    "--timeout",
                    str(CLI_ADD_TIMEOUT),
                ],
                timeout=ADD_FILE_TIMEOUT,
            )

        source = data.get("source")
        source_id = str(source.get("id") or "").strip() if isinstance(source, dict) else ""
        if not source_id:
            raise NotebookLMError(
                "La CLI de NotebookLM no devolvió el identificador de la fuente subida."
            )
        return source_id


def test_notebooklm_connection(
    cli: str = "",
    home: str = "",
    *,
    runner=None,
) -> tuple[bool, str]:
    """Comprueba la sesión de NotebookLM llamando a ``list_notebooks``."""
    resolved_cli = str(cli or "").strip()
    resolved_home = str(home or "").strip()
    if not resolved_cli and not resolved_home:
        resolved_cli, resolved_home = detect_bridge()
    if not resolved_cli or not resolved_home:
        return (
            False,
            "No se encontró notebooklm-py ni la carpeta de sesión. "
            "Indica ambas rutas o instala el puente primero.",
        )
    try:
        bridge = NotebookLMBridge(
            resolved_cli, resolved_home, runner=runner or subprocess.run
        )
        notebooks = bridge.list_notebooks()
    except NotebookLMError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — frontera de interfaz
        return False, _sanitize_cli_text(exc, resolved_home)
    return True, f"Conectado: {len(notebooks)} cuadernos"


def upload_class(
    settings,
    store,
    job_key: str,
    log: Callable[[str], None] | None,
    *,
    runner=None,
    cancel: threading.Event | None = None,
) -> bool:
    """Sube una clase verificada al cuaderno de su curso en NotebookLM.

    Es idempotente, nunca lanza excepciones y, ante cualquier fallo, registra un
    aviso saneado con ``NotebookLM``, marca ``notebooklm_pending=True`` y devuelve ``False``.
    """
    home = ""
    try:
        if cancel is not None and cancel.is_set():
            return False
        if not getattr(settings, "notebooklm_upload", False):
            return False
        cli, home = resolve_bridge_paths(settings)
        if not cli or not home:
            return False

        row = store.get("job", job_key)
        if not isinstance(row, dict) or not row:
            return False
        if str(row.get("notebooklm_source_id") or "").strip():
            if row.get("notebooklm_pending"):
                with suppress(Exception):
                    store.put("job", job_key, notebooklm_pending=False)
            return True

        txt_raw = str(row.get("txt") or "").strip()
        txt_hash = str(row.get("txt_hash") or "").strip()
        if not (txt_raw and file_ok(txt_raw, txt_hash)):
            return False

        raw_course_id = str(row.get("course_id") or "").strip()
        course_id = raw_course_id or "_sin_curso"
        resolved_name = resolve_course_name(
            store,
            raw_course_id,
            job_key,
            course_name=str(row.get("course_name") or "").strip(),
        )
        course_name = resolved_name or ("Sin curso" if course_id == "_sin_curso" else course_id)
        title = str(
            row.get("display_name") or row.get("name") or Path(txt_raw).stem or job_key
        ).strip()
        notebook_title = f"{course_name} · Zoom2TXT"

        bridge = NotebookLMBridge(cli, home, runner=runner or subprocess.run)
        nb_record = store.get("notebooklm_notebook", course_id)
        notebook_id = (
            str(nb_record.get("notebook_id") or "").strip()
            if isinstance(nb_record, dict)
            else ""
        )
        created_now = False
        if not notebook_id:
            if cancel is not None and cancel.is_set():
                return False
            notebook_id = bridge.create_notebook(notebook_title)
            store.put(
                "notebooklm_notebook",
                course_id,
                notebook_id=notebook_id,
                title=notebook_title,
                course_name=course_name,
            )
            created_now = True

        if cancel is not None and cancel.is_set():
            return False
        try:
            source_id = bridge.add_file(notebook_id, Path(txt_raw), title)
        except NotebookLMError as exc:
            if not created_now and _is_notebook_missing_error(exc):
                if cancel is not None and cancel.is_set():
                    return False
                notebook_id = bridge.create_notebook(notebook_title)
                store.put(
                    "notebooklm_notebook",
                    course_id,
                    notebook_id=notebook_id,
                    title=notebook_title,
                    course_name=course_name,
                )
                if cancel is not None and cancel.is_set():
                    return False
                source_id = bridge.add_file(notebook_id, Path(txt_raw), title)
            else:
                raise

        job_updates: dict = {
            "notebooklm_source_id": source_id,
            "notebooklm_notebook_id": notebook_id,
            "notebooklm_uploaded_at": datetime.now(UTC).isoformat(),
            "notebooklm_pending": False,
        }
        if resolved_name and not str(row.get("course_name") or "").strip():
            job_updates["course_name"] = resolved_name
        store.put("job", job_key, **job_updates)
        if callable(log):
            with suppress(Exception):
                log(f"[+] NotebookLM: clase subida ({_sanitize_cli_text(title, home)}).")
        return True
    except Exception as exc:  # noqa: BLE001 — un fallo de NotebookLM nunca afecta a la clase
        with suppress(Exception):
            store.put("job", job_key, notebooklm_pending=True)
        if callable(log):
            with suppress(Exception):
                log(
                    "[!] NotebookLM: no se pudo subir la clase: "
                    + _sanitize_cli_text(exc, home)
                )
        return False


def has_pending_uploads(settings, store) -> bool:
    """Indica si hay clases marcadas con ``notebooklm_pending`` listas para reintentar."""
    if not getattr(settings, "notebooklm_upload", False):
        return False
    cli, home = resolve_bridge_paths(settings)
    if not cli or not home:
        return False
    for row in store.list("job"):
        if not isinstance(row, dict) or not row.get("notebooklm_pending"):
            continue
        if not str(row.get("id") or "").strip():
            continue
        if str(row.get("notebooklm_source_id") or "").strip():
            continue
        txt_raw = str(row.get("txt") or "").strip()
        txt_hash = str(row.get("txt_hash") or "").strip()
        if txt_raw and file_ok(txt_raw, txt_hash):
            return True
    return False


def retry_pending_uploads(
    settings,
    store,
    log: Callable[[str], None] | None,
    cancel: threading.Event | None,
    *,
    runner=None,
) -> int:
    """Reintenta las clases marcadas con ``notebooklm_pending`` cuyo TXT siga íntegro.

    Devuelve cuántas clases logró subir y nunca propaga excepciones.
    """
    home = ""
    try:
        if not getattr(settings, "notebooklm_upload", False):
            return 0
        cli, home = resolve_bridge_paths(settings)
        if not cli or not home:
            return 0

        uploaded = 0
        for row in store.list("job"):
            if cancel is not None and cancel.is_set():
                break
            if not isinstance(row, dict) or not row.get("notebooklm_pending"):
                continue
            key = str(row.get("id") or "").strip()
            if not key:
                continue
            if str(row.get("notebooklm_source_id") or "").strip():
                with suppress(Exception):
                    store.put("job", key, notebooklm_pending=False)
                continue
            txt_raw = str(row.get("txt") or "").strip()
            txt_hash = str(row.get("txt_hash") or "").strip()
            if not (txt_raw and file_ok(txt_raw, txt_hash)):
                continue
            if upload_class(settings, store, key, log, runner=runner, cancel=cancel):
                uploaded += 1
        return uploaded
    except Exception as exc:  # noqa: BLE001 — nunca afecta a las copias
        if callable(log):
            with suppress(Exception):
                log(
                    "[!] NotebookLM: no se pudieron reintentar las subidas pendientes: "
                    + _sanitize_cli_text(exc, home)
                )
        return 0
