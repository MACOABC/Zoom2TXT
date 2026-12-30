"""Frontera de datos pura y sin red para una futura capa de sincronización móvil.

Este módulo define la identidad determinista y el esquema público permitido de los
metadatos de una clase cuando en fases posteriores se habilite la sincronización
desde el escritorio (véase ``docs/PROPUESTA_MOVIL_Y_SINCRONIZACION.md``).

Reglas de diseño:
- Funciones puras, sin dependencias de red ni SDK de nube.
- Lista blanca estricta de campos portables (``PORTABLE_FIELDS`` y
  ``PIECE_SPAN_FIELDS``): nunca salen rutas locales, URLs, cookies, tokens,
  claves ni datos privados.
- No se conecta a la interfaz gráfica ni modifica el flujo central de la app.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

# Lista blanca estricta de campos autorizados a cruzar la frontera de sincronización.
PORTABLE_FIELDS: tuple[str, ...] = (
    "class_uid",
    "uid_stable",
    "course_id",
    "course_name",
    "display_name",
    "txt_hash",
    "words",
    "piece_spans",
    "has_time_marks",
    "updated_utc",
)

# Lista blanca estricta para cada entrada de ``piece_spans``.
PIECE_SPAN_FIELDS: tuple[str, ...] = (
    "start",
    "duration",
    "words",
    "models",
)


def class_uid(campus_host: str, course_id: str, recording_id: str) -> str:
    """Devuelve el identificador estable (32 dígitos hex SHA-256) de una clase.

    Combina ``campus_host`` (sin espacios y en minúsculas), ``course_id`` y
    ``recording_id`` (sin espacios) separados por ``|``. Sirve como clave pública
    común entre el escritorio y una futura capa de sincronización móvil sin
    exponer enlaces de Zoom ni rutas del equipo
    (véase ``docs/PROPUESTA_MOVIL_Y_SINCRONIZACION.md``).
    """
    host = "" if campus_host is None else str(campus_host).strip().lower()
    course = "" if course_id is None else str(course_id).strip()
    recording = "" if recording_id is None else str(recording_id).strip()
    payload = f"{host}|{course}|{recording}".encode()
    return hashlib.sha256(payload).hexdigest()[:32]


def _clean_text(value: Any) -> str:
    """Convierte valores escalares simples a texto recortado; descarta estructuras."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value).strip()
    return ""


def _sanitize_piece_spans(raw_spans: Any) -> list[dict[str, Any]]:
    """Conserva solo los campos públicos admitidos en cada tramo de ``piece_spans``."""
    if not isinstance(raw_spans, (list, tuple)):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw_spans:
        if not isinstance(item, Mapping):
            continue
        span: dict[str, Any] = {}
        start = item.get("start")
        if isinstance(start, (int, float)) and not isinstance(start, bool):
            span["start"] = start
        duration = item.get("duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            span["duration"] = duration
        words = item.get("words")
        if isinstance(words, int) and not isinstance(words, bool):
            span["words"] = words
        models = item.get("models")
        if isinstance(models, (list, tuple)):
            span["models"] = [model for model in models if isinstance(model, str)]
        if span:
            cleaned.append({key: span[key] for key in PIECE_SPAN_FIELDS if key in span})
    return cleaned


def _format_updated_utc(job: Mapping[str, Any]) -> str:
    """Obtiene una marca temporal ISO-8601 en UTC sin propagar texto libre arbitrario."""
    raw_iso = job.get("updated_utc")
    if isinstance(raw_iso, str) and raw_iso.strip():
        try:
            parsed = datetime.fromisoformat(raw_iso.strip())
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        except ValueError:
            pass
    raw_ts = job.get("updated")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        try:
            return (
                datetime.fromtimestamp(float(raw_ts), tz=UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def portable_class_record(
    job: Mapping[str, Any], *, campus_host: str, job_key: str
) -> dict[str, Any]:
    """Construye el registro portable y saneado de una clase para sincronización futura.

    Aplica una lista blanca estricta (``PORTABLE_FIELDS``) sobre un diccionario de
    trabajo local para asegurar la frontera de datos definida en
    ``docs/PROPUESTA_MOVIL_Y_SINCRONIZACION.md``:

    - Identifica la grabación con ``recording_id``, luego ``meeting_id`` y, como
      último recurso efímero, ``job_key`` (en cuyo caso añade ``uid_stable: False``).
    - Incluye únicamente metadatos públicos: ``class_uid``, ``course_id``,
      ``course_name``, ``display_name``, ``txt_hash``, ``words``, ``piece_spans``
      (saneados, solo si existen en ``gemini_stats``), ``has_time_marks`` y
      ``updated_utc``.
    - Excluye por construcción rutas locales, URLs, cookies, tokens, claves y
      cualquier campo desconocido o privado.
    """
    data = job if isinstance(job, Mapping) else {}
    stats = data.get("gemini_stats")
    if not isinstance(stats, Mapping):
        stats = {}

    course_id = _clean_text(data.get("course_id"))
    rec_id = _clean_text(data.get("recording_id"))
    mtg_id = _clean_text(data.get("meeting_id"))
    fallback_key = _clean_text(job_key)

    if rec_id:
        effective_recording_id = rec_id
        uid_from_fallback = False
    elif mtg_id:
        effective_recording_id = mtg_id
        uid_from_fallback = False
    else:
        effective_recording_id = fallback_key
        uid_from_fallback = True

    raw_words = stats.get("words", 0)
    words = (
        raw_words
        if isinstance(raw_words, int) and not isinstance(raw_words, bool) and raw_words >= 0
        else 0
    )

    if "has_time_marks" in data:
        has_time_marks = bool(data.get("has_time_marks"))
    elif "has_time_marks" in stats:
        has_time_marks = bool(stats.get("has_time_marks"))
    elif "time_marks" in stats:
        has_time_marks = bool(stats.get("time_marks"))
    else:
        has_time_marks = bool(data.get("time_marks", False))

    record: dict[str, Any] = {
        "class_uid": class_uid(campus_host, course_id, effective_recording_id),
        "course_id": course_id,
        "course_name": _clean_text(data.get("course_name")),
        "display_name": _clean_text(data.get("display_name")),
        "txt_hash": _clean_text(data.get("txt_hash")),
        "words": words,
        "has_time_marks": has_time_marks,
        "updated_utc": _format_updated_utc(data),
    }
    if uid_from_fallback:
        record["uid_stable"] = False

    spans = _sanitize_piece_spans(stats.get("piece_spans"))
    if spans:
        record["piece_spans"] = spans

    return {field: record[field] for field in PORTABLE_FIELDS if field in record}
