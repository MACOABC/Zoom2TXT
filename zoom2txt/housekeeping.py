"""Archivos temporales privados: cookies para yt-dlp y restos de cierres bruscos."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from zoom2txt import config

MAX_AGE = 6 * 3600.0


def _is_link(path: Path) -> bool:
    """Enlace simbólico o unión de Windows: apunta a otro lugar y nunca se recorre."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def private_temp_dir() -> Path:
    """Carpeta temporal dentro de los datos de la app, siempre en su propio disco."""
    folder = Path(config.DATA_DIR) / "tmp"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _is_link(folder):
        raise RuntimeError("La carpeta temporal de la app es un enlace a otra ubicación.")
    return folder


@contextmanager
def session_cookies(cookie_text: str) -> Iterator[Path | None]:
    """Escribe las cookies para yt-dlp en una carpeta privada y la borra al terminar."""
    if not cookie_text:
        yield None
        return
    folder = Path(tempfile.mkdtemp(prefix=".session-", dir=private_temp_dir()))
    try:
        target = folder / "cookies.txt"
        target.write_text(cookie_text, encoding="utf-8", newline="\n")
        yield target
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _folders(parent: Path) -> list[Path]:
    try:
        return [child for child in parent.iterdir() if child.is_dir() and not _is_link(child)]
    except OSError:
        return []


def _leftovers(settings) -> Iterator[Path]:
    data = Path(config.DATA_DIR)
    if not _is_link(data / "tmp"):
        yield from (data / "tmp").glob(".session-*")
        yield from (data / "tmp").glob("zoom2txt-nlm-*")
    for profile in _folders(data / "sessions"):
        yield from profile.glob(".cookies-*")
    # Las versiones antiguas dejaban las cookies junto al video de cada clase.
    videos = getattr(settings, "videos_dir", None)
    for profile in _folders(Path(videos)) if videos else ():
        for recording in _folders(profile):
            yield from recording.glob(".session-*")


def sweep_stale_secrets(settings, now: float | None = None, max_age: float = MAX_AGE) -> int:
    """Borra sesiones y copias temporales que dejó un cierre brusco; devuelve cuántas."""
    cutoff = (time.time() if now is None else now) - max_age
    removed = 0
    for path in list(_leftovers(settings)):
        try:
            if _is_link(path) or path.lstat().st_mtime >= cutoff:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                os.unlink(path)
            removed += 1
        except OSError:
            continue  # en uso por otro proceso: se intentará en el próximo arranque
    return removed
