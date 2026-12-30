"""Acceso a la grabación de una clase, pedido a Blackboard justo antes de descargarla.

Los enlaces y las cookies de Zoom vencen. Pedirlos en el momento permite dejar muchas
clases en cola, o retomar una días después, sin volver a buscarlas."""

from __future__ import annotations

from pathlib import Path

from zoom2txt import config
from zoom2txt.blackboard.client import BlackboardClient, BlackboardError, Log
from zoom2txt.storage import StateStore


class LoginNeeded(BlackboardError):
    """La sesión de Blackboard venció: solo el estudiante puede iniciarla de nuevo."""


def cookies_path(store: StateStore, key: str) -> Path:
    """Archivo cifrado con las cookies de Zoom de una clase."""
    return config.DATA_DIR / "sessions" / store.namespace / f"{key}.json"


def zoom_access(settings, course_id: str, meeting_id: str, key: str, log: Log) -> tuple[str, Path]:
    """Entra al módulo de Zoom del curso y devuelve (enlace, cookies) de la grabación."""
    client = BlackboardClient(settings.blackboard_url, log)
    try:
        if not client.is_logged_in():
            raise LoginNeeded("Tu sesión de Blackboard venció. Inicia sesión para continuar.")
        content_id = client.find_zoom_content(course_id)
        if not content_id:
            raise BlackboardError("El curso ya no muestra su módulo de Zoom en Blackboard.")
        portal = client.open_zoom_portal(course_id, content_id)
        recording = next(
            (r for r in client.list_recordings(*portal, course_id, "") if r.meeting_id == meeting_id),
            None,
        )
        if recording is None:
            raise BlackboardError(
                "Esta grabación ya no aparece en Zoom. Es posible que el profesor la haya retirado."
            )
        client.recording_detail(*portal, recording)
        cookies = cookies_path(StateStore(settings), key)
        client.export_cookies(cookies)
        return recording.play_url, cookies
    finally:
        client.session.close()
