"""Primer arranque de la edición Gemini: clona los datos de la edición clásica.

Copia una sola vez, desde ``%LOCALAPPDATA%\\Zoom2TXT``, todo lo necesario para
seguir trabajando sin configurar nada otra vez: ajustes, sesión de Blackboard,
clave de Gemini, historial de clases (base de datos), enlaces guardados de las
grabaciones y la biblioteca del asistente. No copia nada de YouTube.

A partir de ahí cada edición sigue por su cuenta: lo que haga una no cambia
los datos de la otra. Los videos nuevos van a una carpeta propia de esta
edición, para que limpiarlos nunca toque los de la edición clásica.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

from platformdirs import user_data_dir

from zoom2txt import CLASSIC_APP_NAME
from zoom2txt.config import DATA_DIR, DEFAULT_VIDEOS_DIR
from zoom2txt.security import read_private_json, write_private_json
from zoom2txt.storage import atomic_write

MARKER = "importado_de_zoom2txt.json"
FILES = ("bb_cookies.json", "processed.json")
FOLDERS = ("jobs", "sessions", "cache")
# Estados que solo existen por YouTube; en esta edición la clase se transcribe
# desde el video local.
YOUTUBE_STATES = {"uploading", "uploaded", "upload_unknown", "waiting_captions", "cleanup_pending"}


def classic_data_dir() -> Path:
    return Path(user_data_dir(CLASSIC_APP_NAME, appauthor=False)).resolve()


def should_import(source: Path | None = None, target: Path = DATA_DIR) -> bool:
    source = source or classic_data_dir()
    if os.environ.get("ZOOM2TXT_DATA_DIR") and target == DATA_DIR and source == classic_data_dir():
        return False  # pruebas y autodiagnóstico: nunca leer los datos reales
    return (
        source.is_dir()
        and source.resolve() != target.resolve()
        and (source / "settings.json").is_file()
        and not (target / "settings.json").exists()
        and not (target / MARKER).exists()
    )


def _copy_tree(source: Path, target: Path) -> int:
    """Copia tolerante: un archivo bloqueado (perfil del navegador abierto) se omite."""
    copied = 0
    for path in source.rglob("*"):
        if path.is_dir():
            continue
        destination = target / path.relative_to(source)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
            copied += 1
        except OSError:
            continue
    return copied


def _has_records_table(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone()
    )


def _copy_database(source: Path, target: Path) -> int:
    """Instantánea coherente aunque la edición clásica esté abierta (WAL)."""
    origin = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        destination = sqlite3.connect(str(target))
        try:
            origin.backup(destination)
            if not _has_records_table(destination):
                return 0
            rows = destination.execute(
                "SELECT namespace, id, payload FROM records WHERE kind='job'"
            ).fetchall()
            for namespace, key, payload in rows:
                data = json.loads(payload)
                changed = False
                if data.get("cleanup_pending"):
                    data["cleanup_pending"] = False
                    changed = True
                if data.get("error"):
                    data["error"] = ""  # de un intento con la otra edición: aquí confunde
                    changed = True
                if data.get("status") in YOUTUBE_STATES and not data.get("txt"):
                    data["status"] = "downloaded" if data.get("video") else "pending"
                    changed = True
                if changed:
                    destination.execute(
                        "UPDATE records SET payload=? WHERE namespace=? AND kind='job' AND id=?",
                        (json.dumps(data), namespace, key),
                    )
            # Cupo diario propio: lo usado hoy por YouTube no cuenta aquí.
            destination.execute("DELETE FROM records WHERE kind='daily_admissions'")
            destination.commit()
            return len(rows)
        finally:
            destination.close()
    finally:
        origin.close()


def _import_gemini_key(source: Path, target: Path, classic_settings: dict) -> str:
    """Importa la clave de Gemini sin escribir nunca texto plano ni tocar la carpeta clásica."""
    dest_key = target / "gemini_key.json"
    if dest_key.is_file():
        try:
            raw_dest = json.loads(dest_key.read_text(encoding="utf-8"))
            if isinstance(raw_dest, dict) and raw_dest.get("zoom2txt_encrypted") == 1:
                decrypted = read_private_json(dest_key, migrate=False)
                if (
                    isinstance(decrypted, dict)
                    and isinstance(decrypted.get("api_key"), str)
                    and decrypted["api_key"].strip()
                ):
                    return "conservada"
        except (OSError, ValueError, RuntimeError):
            pass

    src_key = source / "gemini_key.json"
    plain_key = ""
    if src_key.is_file():
        try:
            raw_src = json.loads(src_key.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_src = None
        if isinstance(raw_src, dict):
            if raw_src.get("zoom2txt_encrypted") == 1:
                shutil.copy2(src_key, dest_key)
                return "importada"
            raw_api = raw_src.get("api_key")
            if isinstance(raw_api, str):
                plain_key = raw_api.strip()

    if not plain_key:
        raw_legacy = classic_settings.get("gemini_api_key")
        if isinstance(raw_legacy, str):
            plain_key = raw_legacy.strip()

    if not plain_key:
        return "sin_clave"

    try:
        write_private_json(dest_key, {"api_key": plain_key})
    except RuntimeError:
        return "no_importada"
    return "importada"


def import_classic_data(source: Path | None = None, target: Path = DATA_DIR) -> dict | None:
    """Importa una vez. Devuelve un resumen o None si no correspondía."""
    source = source or classic_data_dir()
    if not should_import(source, target):
        return None
    target.mkdir(parents=True, exist_ok=True)
    summary = {"from": str(source), "at": time.time(), "files": 0, "jobs": 0}
    for name in FILES:
        if (source / name).is_file():
            shutil.copy2(source / name, target / name)
            summary["files"] += 1
    for folder in FOLDERS:
        if (source / folder).is_dir():
            summary["files"] += _copy_tree(source / folder, target / folder)
    database = source / "state.sqlite3"
    if database.is_file():
        summary["jobs"] = _copy_database(database, target / "state.sqlite3")
    raw_settings = json.loads((source / "settings.json").read_text(encoding="utf-8"))
    classic_settings = raw_settings if isinstance(raw_settings, dict) else {}
    summary["gemini_key"] = _import_gemini_key(source, target, classic_settings)
    if summary["gemini_key"] == "importada":
        summary["files"] += 1
    settings = dict(classic_settings)
    # Videos nuevos en una carpeta propia: la limpieza de esta edición nunca
    # borra los videos que la clásica todavía necesita.
    settings["videos_dir"] = str(DEFAULT_VIDEOS_DIR)
    settings.pop("auto_delete_youtube", None)
    settings.pop("youtube_private", None)
    settings.pop("gemini_api_key", None)
    atomic_write(target / "settings.json", json.dumps(settings, ensure_ascii=False, indent=2))
    atomic_write(target / MARKER, json.dumps(summary, ensure_ascii=False, indent=2))
    return summary
