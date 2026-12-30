"""Las clases como entradas de la cola: pendientes del inventario y trabajos a medias."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from zoom2txt.config import credentials_status
from zoom2txt.storage import StateStore
from zoom2txt.workflow import WorkLedger

_SETUP = {"blackboard": "tu cuenta de Blackboard", "gemini": "tu clave de Gemini"}


def setup_notice(missing: list[str]) -> str:
    """Lo que falta configurar, dicho en una frase."""
    return f"Falta {' y '.join(_SETUP[name] for name in missing)}."


def missing_setup(settings, items: Iterable[dict]) -> list[str]:
    """Qué falta configurar para transcribir estas entradas. Un archivo propio o un enlace no
    pasan por Blackboard."""
    from_campus = any(item.get("meeting_id") for item in items)
    return [name for name in credentials_status(settings) if name != "blackboard" or from_campus]


def pending_items(settings, ranges=(), *, course_id: str | None = None) -> list[dict]:
    """Clases del inventario guardado que faltan transcribir, por fecha.

    ``ranges`` son pares de fechas ``AAAA-MM-DD``; sin ellos se incluye todo el ciclo."""
    items = []
    for record in WorkLedger(settings).pending():
        day = record["start_time"][:10]
        if course_id is not None and record["course_id"] != course_id:
            continue
        if ranges and not any(start <= day <= end for start, end in ranges):
            continue
        items.append(
            {
                "job_key": record["id"],
                "name": record["name"],
                "course_id": record["course_id"],
                "course_name": record["course_name"],
                "meeting_id": record["meeting_id"],
                "start_time": record["start_time"],
            }
        )
    return items


def item_from_job(job: dict) -> dict:
    """La entrada de la cola que retoma un trabajo del Historial."""
    return {
        "job_key": job["id"],
        "name": job.get("display_name") or job.get("name") or "Clase",
        **{
            name: job[name]
            for name in ("course_id", "course_name", "meeting_id", "source")
            if job.get(name)
        },
    }


def saved_on_disk(settings, store: StateStore, job: dict) -> bool:
    """¿Hay algo ya hecho en esta PC (video, tramos o TXT) que se aproveche al continuar?"""
    from zoom2txt.core.pipeline import has_partial_transcription

    return any(
        job.get(name) and Path(job[name]).is_file() for name in ("video", "txt")
    ) or has_partial_transcription(settings, job.get("id", ""), store=store)


# (texto, tono) de cada estado guardado; el tono es un color del tema.
_STATUS = {
    "done": ("TXT listo", "success"),
    "transcribed": ("TXT listo", "success"),
    "sync_pending": ("Copia pendiente", "warning"),
    "verifying": ("Verificando el TXT", "info"),
    "transcribing": ("Transcripción a medias", "info"),
    "downloaded": ("Video en esta PC", "info"),
    "downloading": ("Descarga a medias", "info"),
}


def job_status(job: dict) -> tuple[str, str]:
    """Cómo se muestra un trabajo guardado: (texto, tono)."""
    status = job.get("status")
    if status in ("done", "transcribed", "sync_pending"):
        return _STATUS[status]
    if job.get("error"):
        return "Por resolver", "error"
    if job.get("paused"):
        return "En pausa", "warning"
    return _STATUS.get(status, ("Por transcribir", "neutral"))
