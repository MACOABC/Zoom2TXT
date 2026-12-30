"""Portable, credential-free history backups for a Zoom2TXT profile."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from zoom2txt import APP_NAME, __version__
from zoom2txt.security import redact
from zoom2txt.storage import StateStore

FORMAT_VERSION = 1
_ALLOWED = {"manifest.json", "state.sqlite3"}
_MAX_UNCOMPRESSED = 100 * 1024 * 1024

PORTABLE_KINDS = ("job", "recording", "catalog", "course", "weekly_plan", "meta")
PORTABLE_META_IDS = ("current_courses", "legacy_imported")

_SENSITIVE_KEY_PARTS = ("url", "cookie", "token", "password", "secret", "api_key")
_JOB_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)),
}


def _is_safe_job_key(key: str) -> bool:
    if not isinstance(key, str) or not _JOB_KEY_RE.fullmatch(key):
        return False
    if key in (".", "..") or ".." in key or key.startswith(".") or key.endswith("."):
        return False
    return key.split(".")[0].upper() not in _WINDOWS_RESERVED


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _sanitize_text(value: str) -> str:
    return redact(_URL_RE.sub("[URL]", value))


def _sanitize_path(value: object) -> str | None:
    if not isinstance(value, str) or "://" in value:
        return None
    return redact(value)


def _filter_gemini_stats(stats: object) -> dict | None:
    if not isinstance(stats, dict):
        return None
    cleaned: dict = {}
    for field in ("pieces", "words", "recovered_words", "splits"):
        if field in stats and _is_int(stats[field]):
            cleaned[field] = stats[field]
    for field in ("no_speech", "quality_known", "has_time_marks", "time_marks", "exact_times"):
        if field in stats and isinstance(stats[field], bool):
            cleaned[field] = stats[field]
    models = stats.get("models")
    if isinstance(models, dict):
        cleaned["models"] = {
            _sanitize_text(k): v
            for k, v in models.items()
            if isinstance(k, str) and _is_int(v)
        }
    piece_spans = stats.get("piece_spans")
    if isinstance(piece_spans, list):
        spans: list[dict] = []
        for span in piece_spans:
            if not isinstance(span, dict):
                continue
            item: dict = {}
            for field in ("start", "duration"):
                if field in span and _is_number(span[field]):
                    item[field] = span[field]
            if "words" in span and _is_int(span["words"]):
                item["words"] = span["words"]
            if isinstance(span.get("models"), list):
                item["models"] = [
                    _sanitize_text(m) for m in span["models"] if isinstance(m, str)
                ]
            if item:
                spans.append(item)
        cleaned["piece_spans"] = spans
    return cleaned


def _filter_choices(choices: object) -> list[dict] | None:
    if not isinstance(choices, list):
        return None
    cleaned: list[dict] = []
    for entry in choices:
        if not isinstance(entry, dict):
            continue
        item: dict[str, str] = {}
        for field in ("id", "name"):
            value = entry.get(field)
            if isinstance(value, str):
                item[field] = _sanitize_text(value)
        if item:
            cleaned.append(item)
    return cleaned


def _copy_fields(
    payload: dict,
    *,
    str_fields: tuple[str, ...] = (),
    path_fields: tuple[str, ...] = (),
    num_fields: tuple[str, ...] = (),
    int_fields: tuple[str, ...] = (),
    bool_fields: tuple[str, ...] = (),
) -> dict:
    cleaned: dict = {}
    for field in str_fields:
        value = payload.get(field)
        if isinstance(value, str):
            cleaned[field] = _sanitize_text(value)
    for field in path_fields:
        if field in payload:
            value = _sanitize_path(payload[field])
            if value is not None:
                cleaned[field] = value
    for field in num_fields:
        if field in payload and _is_number(payload[field]):
            cleaned[field] = payload[field]
    for field in int_fields:
        if field in payload and _is_int(payload[field]):
            cleaned[field] = payload[field]
    for field in bool_fields:
        if field in payload and isinstance(payload[field], bool):
            cleaned[field] = payload[field]
    return cleaned


def portable_payload(kind: str, key: str, payload: dict) -> dict | None:
    """Devuelve una copia saneada con lista blanca para tipos portátiles, o None."""

    if not isinstance(kind, str) or kind not in PORTABLE_KINDS:
        return None
    if not isinstance(key, str) or not key or not isinstance(payload, dict):
        return None
    if kind == "meta" and key not in PORTABLE_META_IDS:
        return None
    if kind == "job" and not _is_safe_job_key(key):
        return None

    if kind == "job":
        cleaned = _copy_fields(
            payload,
            str_fields=(
                "id",
                "name",
                "display_name",
                "course_id",
                "course_name",
                "meeting_id",
                "status",
                "engine",
                "txt_hash",
                "txt_hash_original",
                "video_hash",
                "deferred_until",
                "video_id",
            ),
            path_fields=("txt",),
            num_fields=("updated",),
            bool_fields=(
                "sync_local",
                "paused",
                "txt_edited",
                "quality_known",
                "retry_authorized",
                "cleanup_pending",
            ),
        )
        if "gemini_stats" in payload:
            stats = _filter_gemini_stats(payload["gemini_stats"])
            if stats is not None:
                cleaned["gemini_stats"] = stats
        if isinstance(payload.get("gemini_warnings"), list):
            cleaned["gemini_warnings"] = [
                _sanitize_text(w) for w in payload["gemini_warnings"] if isinstance(w, str)
            ]
    elif kind == "recording":
        cleaned = _copy_fields(
            payload,
            str_fields=("id", "course_id", "meeting_id", "name", "status", "checksum"),
            path_fields=("path",),
            num_fields=("updated",),
        )
    elif kind == "catalog":
        cleaned = _copy_fields(
            payload,
            str_fields=(
                "id",
                "course_id",
                "course_name",
                "meeting_id",
                "start_time",
                "name",
                "term_start",
            ),
            num_fields=("updated", "duration"),
            bool_fields=("available",),
        )
    elif kind == "course":
        cleaned = _copy_fields(
            payload,
            str_fields=("id", "name", "term_start"),
            num_fields=("updated", "scanned_at"),
        )
    elif kind == "weekly_plan":
        cleaned = _copy_fields(
            payload,
            str_fields=("id", "course_id", "term_start"),
            int_fields=("count",),
            num_fields=("updated",),
        )
    elif kind == "meta" and key == "current_courses":
        cleaned = _copy_fields(
            payload,
            str_fields=("id", "term_start"),
            num_fields=("updated",),
        )
        if isinstance(payload.get("ids"), list):
            cleaned["ids"] = [_sanitize_text(cid) for cid in payload["ids"] if isinstance(cid, str)]
        if "choices" in payload:
            choices = _filter_choices(payload["choices"])
            if choices is not None:
                cleaned["choices"] = choices
    else:  # meta / legacy_imported
        cleaned = _copy_fields(
            payload,
            str_fields=("id",),
            num_fields=("updated",),
            bool_fields=("complete", "imported"),
        )

    if "id" in cleaned:
        cleaned["id"] = key if kind == "job" else _sanitize_text(key)

    return {
        field: value
        for field, value in cleaned.items()
        if not any(part in field.lower() for part in _SENSITIVE_KEY_PARTS)
    }


def export_history(settings, destination: Path) -> Path:
    """Export current profile state; credentials and cookies are never included."""

    destination = Path(destination)
    if destination.suffix.lower() != ".zip":
        destination = destination.with_suffix(".zip")
    destination.parent.mkdir(parents=True, exist_ok=True)
    state = StateStore(settings)
    with state.connect() as source:
        rows = source.execute(
            "SELECT kind, id, payload, updated FROM records WHERE namespace=?",
            (state.namespace,),
        ).fetchall()
    export_rows: list[tuple[str, str, str, str, float]] = []
    for kind, key, raw_payload, updated in rows:
        if not all(isinstance(value, str) and value for value in (kind, key, raw_payload)):
            continue
        try:
            parsed = json.loads(raw_payload)
            timestamp = float(updated)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        filtered = portable_payload(kind, key, parsed)
        if filtered is None or timestamp < 0:
            continue
        export_rows.append(
            (state.namespace, kind, key, json.dumps(filtered, ensure_ascii=False), timestamp)
        )
    with tempfile.TemporaryDirectory(prefix="zoom2txt-backup-") as temp:
        snapshot = Path(temp) / "state.sqlite3"
        with closing(sqlite3.connect(snapshot)) as target, target:
            target.execute(
                "CREATE TABLE records (namespace TEXT, kind TEXT, id TEXT, payload TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(namespace,kind,id))"
            )
            target.executemany(
                "INSERT INTO records (namespace, kind, id, payload, updated) VALUES (?,?,?,?,?)",
                export_rows,
            )
        manifest = {
            "app": APP_NAME,
            "app_version": __version__,
            "format_version": FORMAT_VERSION,
            "created_utc": datetime.now(UTC).isoformat(),
            "source_namespace": state.namespace,
            "contains": ["historial", "cola", "planificación", "estado de trabajos"],
            "excluded": [
                "contraseñas",
                "tokens OAuth",
                "cookies",
                "client_secrets",
                "contadores diarios",
                "conversaciones",
                "fragmentos de fuentes",
                "mazos de estudio",
                "contadores de uso",
            ],
        }
        fd, temporary_name = tempfile.mkstemp(
            prefix=".zoom2txt-history-", suffix=".zip", dir=destination.parent
        )
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                )
                archive.write(snapshot, "state.sqlite3")
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination


def _inspect(source: Path) -> tuple[dict, bytes]:
    source = Path(source)
    try:
        with zipfile.ZipFile(source, "r") as archive:
            names = [item.filename for item in archive.infolist()]
            if len(names) != len(set(names)) or set(names) != _ALLOWED:
                raise ValueError("El ZIP no tiene la estructura de un respaldo Zoom2TXT.")
            if sum(item.file_size for item in archive.infolist()) > _MAX_UNCOMPRESSED:
                raise ValueError("El respaldo supera el tamaño de seguridad permitido.")
            manifest = json.loads(archive.read("manifest.json"))
            database = archive.read("state.sqlite3")
    except (OSError, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        raise ValueError("El respaldo no es un ZIP válido de Zoom2TXT.") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("app") != APP_NAME
        or manifest.get("format_version") != FORMAT_VERSION
        or not isinstance(manifest.get("source_namespace"), str)
    ):
        raise ValueError("El respaldo pertenece a otra aplicación o versión de formato.")
    return manifest, database


# Lo terminado nunca retrocede, aunque la otra copia sea más reciente.
_FINISHED = {"done": 2, "omitted": 1}


def _merge_records(local: dict, local_updated: float, incoming: dict, updated: float) -> dict | None:
    """Combina un registro local con el del respaldo; None si el local ya es el mejor."""
    ours = _FINISHED.get(str(local.get("status")), 0)
    theirs = _FINISHED.get(str(incoming.get("status")), 0)
    if theirs < ours or (theirs == ours and updated <= local_updated):
        return None
    # El respaldo no lleva enlaces ni otros campos privados: se conservan los locales.
    merged = {**local, **incoming}
    if theirs > ours and "error" in merged:
        merged["error"] = ""
    return merged


def restore_history(settings, source: Path) -> tuple[int, Path]:
    """Combina un respaldo con el perfil actual sin pisar lo que aquí esté más avanzado.
    Devuelve cuántos registros se añadieron o actualizaron y la copia de seguridad."""

    manifest, database = _inspect(Path(source))
    current = StateStore(settings)
    safety_copy = current.backup()
    with tempfile.TemporaryDirectory(prefix="zoom2txt-restore-") as temp:
        imported = Path(temp) / "state.sqlite3"
        imported.write_bytes(database)
        try:
            with closing(sqlite3.connect(imported)) as source_db:
                rows = source_db.execute(
                    "SELECT kind,id,payload,updated FROM records WHERE namespace=?",
                    (manifest["source_namespace"],),
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError("La base interna del respaldo está dañada.") from exc
    validated: list[tuple[str, str, str, float]] = []
    try:
        for kind, key, payload, updated in rows:
            if not all(isinstance(value, str) and value for value in (kind, key, payload)):
                raise ValueError
            parsed = json.loads(payload)
            timestamp = float(updated)
            if not isinstance(parsed, dict) or timestamp < 0:
                raise ValueError
            filtered = portable_payload(kind, key, parsed)
            if filtered is not None:
                validated.append((kind, key, json.dumps(filtered, ensure_ascii=False), timestamp))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("El historial del respaldo contiene datos inválidos.") from exc
    changed = 0
    try:
        with current.connect() as target:
            target.execute("BEGIN IMMEDIATE")
            for kind, key, payload, updated in validated:
                where = (current.namespace, kind, key)
                row = target.execute(
                    "SELECT payload, updated FROM records WHERE namespace=? AND kind=? AND id=?", where
                ).fetchone()
                if row is not None:
                    merged = _merge_records(json.loads(row[0]), row[1], json.loads(payload), updated)
                    if merged is None:
                        continue
                    payload = json.dumps(merged, ensure_ascii=False)
                target.execute(
                    "INSERT OR REPLACE INTO records VALUES(?,?,?,?,?)", (*where, payload, updated)
                )
                changed += 1
    except (sqlite3.DatabaseError, ValueError) as exc:
        raise ValueError("El historial del respaldo contiene datos inválidos.") from exc
    return changed, safety_copy
