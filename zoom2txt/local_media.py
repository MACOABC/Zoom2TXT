"""Audios y videos del estudiante: se transcriben igual que una clase de Zoom.

El archivo se usa desde donde está. La app nunca lo mueve, lo copia ni lo borra."""

from __future__ import annotations

import hashlib
from pathlib import Path

from zoom2txt.blackboard.registry import recording_key

MEDIA_SUFFIXES = (
    ".mp4 .m4a .mp3 .wav .mov .mkv .webm .ogg .opus .aac .flac .wma .avi .m4v .3gp .amr .aiff"
).split()
_EDGE = 1024 * 1024


def is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_SUFFIXES and path.is_file()


def fingerprint(path: Path) -> str:
    """Identifica un archivo por su tamaño y sus extremos, sin leerlo entero."""
    size = path.stat().st_size
    seal = hashlib.sha256(str(size).encode())
    with path.open("rb") as stream:
        seal.update(stream.read(_EDGE))
        if size > _EDGE:
            stream.seek(max(_EDGE, size - _EDGE))
            seal.update(stream.read(_EDGE))
    return seal.hexdigest()[:24]


def media_item(path: Path, name: str = "", course_id: str = "", course_name: str = "") -> dict:
    """La entrada de la cola para un archivo propio. El mismo archivo da siempre la misma
    clave, aunque cambie de carpeta, de nombre o de curso."""
    meeting_id = "local:" + fingerprint(path)
    return {
        "source": "local",
        "video": str(path.resolve()),
        "job_key": recording_key("local", meeting_id),
        "meeting_id": meeting_id,
        "name": name.strip() or path.stem,
        "course_id": course_id,
        "course_name": course_name,
        "play_url": "",
    }
