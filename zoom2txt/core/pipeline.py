"""Flujo recuperable de la edición Gemini.

Igual que Zoom2TXT en todo lo que rodea a la transcripción —Blackboard,
descarga de Zoom, registro, copias, biblioteca y asistente—, pero el texto lo
produce Gemini Transcribe 1 a partir del audio del video, sin subirlo a
YouTube ni esperar subtítulos.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from zoom2txt.config import DATA_DIR, Settings, load_gemini_api_key
from zoom2txt.download.zoom_downloader import descargar_zoom
from zoom2txt.security import read_private_json, redact, write_private_json
from zoom2txt.storage import StateStore, digest, file_ok, resolve_course_name, safe_name
from zoom2txt.transcription.gemini_engine import (
    GeminiAuthError,
    GeminiDailyQuota,
    assemble_cached,
    cleanup_workspace,
    finish_class,
    transcribir_con_gemini,
)

Log = Callable[[str], None]
Stage = Callable[[int], None]
STAGES = [
    "Descarga de Zoom",
    "Preparando el audio",
    "Transcribiendo con Gemini",
    "Verificando texto y limpieza",
]


def _validate_job_key(key: str) -> str:
    """Exige un identificador de un solo componente de ruta, sin saltos de carpeta."""
    if not isinstance(key, str) or not key:
        raise ValueError("Identificador de trabajo inválido.")
    if key in (".", "..") or "/" in key or "\\" in key or "\x00" in key:
        raise ValueError("Identificador de trabajo inválido.")
    part = Path(key)
    if part.is_absolute() or part.drive or part.parts != (key,) or part.name != key:
        raise ValueError("Identificador de trabajo inválido.")
    return key


def _cache_root(store: StateStore) -> Path:
    return (DATA_DIR / "cache" / "gemini" / store.namespace).resolve()


def gemini_workspace(store: StateStore, key: str) -> Path:
    valid_key = _validate_job_key(key)
    base = DATA_DIR / "cache" / "gemini" / store.namespace
    root = base.resolve()
    workspace = base / valid_key
    resolved = workspace.resolve()
    if resolved == root or not resolved.is_relative_to(root) or resolved.parent != root:
        raise ValueError("La carpeta de trabajo está fuera de la caché permitida.")
    return workspace


def _cleanup_job_workspace(store: StateStore, workspace: Path) -> None:
    """Limpia solo carpetas estrictamente contenidas en la caché Gemini del perfil activo."""
    root = _cache_root(store)
    resolved = Path(workspace).resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError("La carpeta de trabajo está fuera de la caché permitida.")
    cleanup_workspace(workspace)


def _read_private_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = read_private_json(path)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RuntimeError):
        return {}


def _should_keep_video(job: dict) -> bool:
    """Exige evidencia positiva de calidad antes de permitir el borrado automático del MP4."""
    return bool(
        job.get("gemini_warnings")
        or job.get("txt_edited")
        or job.get("quality_known") is not True
    )


def _confirm_transcript(
    store: StateStore,
    key: str,
    txt: Path,
    stats: dict,
    workspace: Path,
    *,
    has_time_marks: bool | None = None,
) -> None:
    """Confirma TXT, huella y avisos en SQLite; solo entonces borra la caché."""
    stats_dict = stats if isinstance(stats, dict) else {}
    gemini_stats = {k: v for k, v in stats_dict.items() if k != "warnings"}
    if "has_time_marks" in gemini_stats:
        gemini_stats["has_time_marks"] = bool(gemini_stats["has_time_marks"])
    elif "time_marks" in gemini_stats:
        gemini_stats["has_time_marks"] = bool(gemini_stats["time_marks"])
    elif has_time_marks is not None:
        gemini_stats["has_time_marks"] = bool(has_time_marks)
    txt_hash = digest(txt)
    store.put(
        "job",
        key,
        status="verifying",
        txt=str(txt),
        txt_hash=txt_hash,
        engine="gemini",
        gemini_stats=gemini_stats,
        gemini_warnings=list(stats_dict.get("warnings", [])),
        quality_known=bool(stats_dict.get("quality_known", True)),
        txt_edited=False,
        paused=False,
        error="",
    )
    saved = store.get("job", key)
    saved_hash = saved.get("txt_hash", "")
    if not saved_hash or saved.get("txt") != str(txt) or not file_ok(txt, saved_hash):
        raise ValueError("No hay un TXT íntegro verificado. Se conserva el video.")
    _cleanup_job_workspace(store, workspace)


def run_pipeline(
    zoom_url: str,
    zoom_password: str,
    nombre_clase: str,
    settings: Settings,
    log: Log,
    on_stage: Stage,
    cancel: threading.Event,
    cookies_file=None,
    job_key=None,
    auto_recover=False,
    _restarted=False,
    defer_captions=False,
    caption_attempts=105,
):
    """Descarga (si hace falta), transcribe con Gemini y entrega el TXT.

    Devuelve (txt, None). Los argumentos de YouTube se aceptan por
    compatibilidad con la cola y se ignoran."""
    del auto_recover, _restarted, defer_captions, caption_attempts
    store = StateStore(settings)
    key = _validate_job_key(job_key or hashlib.sha256(zoom_url.encode()).hexdigest()[:24])
    row = store.get("job", key)
    name = row.get("name") or safe_name(nombre_clase, 105) + (
        "" if nombre_clase.endswith(key[:8]) else "_" + key[:8]
    )
    job_updates: dict = {
        "name": name,
        "display_name": nombre_clase,
        "status": row.get("status", "pending"),
        "paused": False,
    }
    course_id = str(row.get("course_id") or "").strip()
    if not course_id:
        cat_row = store.get("catalog", key)
        if isinstance(cat_row, dict) and cat_row.get("course_id"):
            course_id = str(cat_row.get("course_id") or "").strip()
            if course_id:
                job_updates["course_id"] = course_id
    resolved_course_name = resolve_course_name(
        store,
        course_id,
        key,
        course_name=str(row.get("course_name") or "").strip(),
    )
    if resolved_course_name and row.get("course_name") != resolved_course_name:
        job_updates["course_name"] = resolved_course_name
    store.put("job", key, **job_updates)
    txt = Path(row["txt"]) if row.get("txt") else None
    mp4 = Path(row["video"]) if row.get("video") else None
    workspace = gemini_workspace(store, key)
    verified_at_start = bool(txt and file_ok(txt, row.get("txt_hash", "")))
    try:
        if not verified_at_start:
            if cancel.is_set():
                store.put("job", key, paused=True)
                return None, None
            use_time_marks = bool(getattr(settings, "txt_time_marks", True))
            if txt and row.get("txt_hash") and file_ok(txt):
                new_hash = digest(txt)
                store.put(
                    "job",
                    key,
                    txt_hash=new_hash,
                    txt_hash_original=row.get("txt_hash_original") or row["txt_hash"],
                    txt_edited=True,
                    error="",
                )
                log(
                    "[i] El TXT de esta clase cambió desde que se transcribió (¿lo editaste?). "
                    "Se conserva tal cual y no se gasta cuota. Para una transcripción nueva, "
                    "borra o mueve ese TXT y vuelve a procesar la clase."
                )
            else:
                assembled = assemble_cached(
                    workspace,
                    expected_source=str(row.get("video_hash", "") or ""),
                    time_marks=use_time_marks,
                )
                if assembled is not None:
                    txt = finish_class(
                        assembled, name, settings.transcripts_dir / store.namespace, log
                    )
                    _confirm_transcript(
                        store,
                        key,
                        txt,
                        assembled.stats,
                        workspace,
                        has_time_marks=use_time_marks,
                    )
                    log(
                        "[+] Se completó la clase con los tramos ya guardados: "
                        "sin descargar ni pedir a Gemini."
                    )
                else:
                    from zoom2txt.workflow import (
                        DAILY_LIMIT,
                        LOCAL_ZONE,
                        DailyLimitReached,
                        WorkLedger,
                    )

                    api_key = load_gemini_api_key()
                    if not api_key:
                        raise GeminiAuthError(
                            "Falta tu clave de Gemini. Agrégala en Ajustes → Asistente IA; sin ella no se puede transcribir."
                        )
                    from zoom2txt.transcription.gemini_engine import (
                        QUOTA_MESSAGE,
                        quota_available,
                        quota_resume_time,
                    )

                    use_fallback = bool(getattr(settings, "transcribe_fallback", True))
                    if not quota_available(store, use_fallback, api_key=api_key):
                        import datetime as _dt

                        resume = quota_resume_time(store, use_fallback, api_key=api_key)
                        when = (
                            _dt.datetime.fromtimestamp(resume, tz=_dt.UTC)
                            .astimezone(LOCAL_ZONE)
                            .strftime("%H:%M")
                            if resume
                            else ""
                        )
                        raise GeminiDailyQuota(
                            QUOTA_MESSAGE + (f" Se renueva a las {when} (Lima)." if when else "")
                        )
                    ledger = WorkLedger(settings, store)
                    # Una clase con tramos ya transcritos continúa sin ocupar otra plaza.
                    resuming = (workspace / "manifest.json").is_file()
                    if not resuming and not ledger.admit(key):
                        next_day = ledger.daily()["next_day"]
                        store.put("job", key, status="daily_limit", deferred_until=next_day)
                        raise DailyLimitReached(
                            f"Alcanzaste las {DAILY_LIMIT} clases nuevas de hoy. Esta clase queda pendiente para "
                            f"{next_day}, a partir de las 00:00 de Lima."
                        )
                    on_stage(0)
                    if not (mp4 and file_ok(mp4, row.get("video_hash", ""))):
                        private_state = DATA_DIR / "jobs" / store.namespace / (key + ".json")
                        if zoom_url:
                            private = _read_private_state(private_state)
                            private["zoom_url"] = zoom_url
                            write_private_json(private_state, private)
                        else:
                            zoom_url = str(_read_private_state(private_state).get("zoom_url", "") or "")
                        if not zoom_url:
                            raise RuntimeError(
                                "Falta el video local y su enlace guardado. Pulsa Buscar clases nuevas para recuperar el acceso a Zoom."
                            )
                        store.put("job", key, status="downloading")
                        mp4 = descargar_zoom(
                            zoom_url,
                            zoom_password,
                            name,
                            settings.videos_dir / store.namespace / key,
                            log,
                            cookies_file,
                            cancel=cancel,
                        )
                        store.put(
                            "job",
                            key,
                            status="downloaded",
                            video=str(mp4),
                            video_hash=digest(mp4),
                        )
                    else:
                        log("[+] Video local verificado. Se reutiliza la descarga guardada.")
                    if cancel.is_set():
                        store.put("job", key, paused=True)
                        return None, None
                    on_stage(1)
                    store.put("job", key, status="transcribing", engine="gemini", error="")
                    stage_seen = {"transcribing": False}

                    def staged_log(text):
                        # El primer tramo enviado marca el paso «Transcribiendo con Gemini».
                        if not stage_seen["transcribing"] and text.startswith(
                            "[*] Transcripción con Gemini"
                        ):
                            stage_seen["transcribing"] = True
                            on_stage(2)
                        log(text)

                    from zoom2txt.transcription.gemini_engine import course_vocabulary

                    vocabulary = course_vocabulary(
                        store, str(store.get("job", key).get("course_id", ""))
                    )
                    if vocabulary:
                        log(
                            f"[i] Vocabulario del curso para Gemini: {len(vocabulary)} términos del material."
                        )
                    if hasattr(log, "progress"):
                        staged_log.progress = log.progress  # type: ignore[attr-defined]
                    txt, stats = transcribir_con_gemini(
                        mp4,
                        name,
                        settings.transcripts_dir / store.namespace,
                        workspace,
                        api_key,
                        staged_log,
                        cancel,
                        source_id=store.get("job", key).get("video_hash", "") or digest(mp4),
                        store=store,
                        use_fallback=use_fallback,
                        vocabulary=vocabulary,
                        time_marks=use_time_marks,
                        cleanup=False,
                    )
                    if txt is None:
                        store.put("job", key, status="transcribing", paused=True)
                        return None, None
                    _confirm_transcript(
                        store,
                        key,
                        txt,
                        stats,
                        workspace,
                        has_time_marks=use_time_marks,
                    )
        on_stage(3)
        job_info = store.get("job", key)
        if not (txt and file_ok(txt, job_info.get("txt_hash", ""))):
            raise ValueError("No hay un TXT íntegro verificado. Se conserva el video.")
        if verified_at_start:
            if workspace.exists():
                _cleanup_job_workspace(store, workspace)
            log("[+] TXT existente verificado. Se completa el registro sin transcribir otra vez.")
        synced = _post_proceso(
            txt,
            mp4,
            settings,
            log,
            keep_video=_should_keep_video(job_info),
            expected_video_hash=str(job_info.get("video_hash", "") or ""),
        )
        store.put(
            "job",
            key,
            status="done" if synced else "sync_pending",
            sync_local=synced,
            paused=False,
            error="",
        )
        job_info = store.get("job", key)
        job_course_id = str(job_info.get("course_id", "") or "").strip()
        job_course_name = resolve_course_name(
            store,
            job_course_id,
            key,
            course_name=str(job_info.get("course_name", "") or ""),
        )
        if synced and job_course_id:
            try:
                from zoom2txt.notebooklm_bridge import update_course_compendium

                update_course_compendium(
                    settings,
                    store,
                    job_course_id,
                    log,
                    course_name=job_course_name,
                )
            except Exception as exc:  # noqa: BLE001 — un fallo del compendio nunca afecta a la clase
                log("[!] Compendio para NotebookLM no actualizado: " + redact(exc))
        if getattr(settings, "notebooklm_upload", False):
            try:
                from zoom2txt.notebooklm_upload import upload_class

                upload_class(settings, store, key, log)
            except Exception as exc:  # noqa: BLE001 — un fallo de NotebookLM nunca afecta a la clase
                log("[!] NotebookLM: subida automática no completada: " + redact(exc))
        from zoom2txt.rag_engine import auto_ingest_transcript

        auto_ingest_transcript(
            settings,
            txt,
            course_id=job_course_id,
            course_name=job_course_name,
            title=str(job_info.get("display_name") or nombre_clase or name),
        )
        return txt, None
    except InterruptedError:
        store.put("job", key, paused=True, error="")
        raise
    except BaseException as exc:
        store.put("job", key, paused=False, error=redact(str(exc)))
        raise


def _verified_piece_exists(workspace: Path, entry: object, *, require_sha: bool) -> bool:
    if not isinstance(entry, dict):
        return False
    name = entry.get("file")
    if not isinstance(name, str) or not name:
        return False
    rel = Path(name)
    if rel.is_absolute() or rel.drive:
        return False
    try:
        root = workspace.resolve()
        candidate = (root / rel).resolve()
    except OSError:
        return False
    if candidate == root or not candidate.is_relative_to(root) or not candidate.is_file():
        return False
    expected = entry.get("sha256")
    if require_sha and (not isinstance(expected, str) or not expected):
        return False
    try:
        data = candidate.read_bytes()
    except OSError:
        return False
    if expected:
        if not isinstance(expected, str) or hashlib.sha256(data).hexdigest() != expected:
            return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def has_partial_transcription(settings: Settings, key: str) -> bool:
    """True si la clase tiene tramos o partes verificadas en caché (se retoma sin repetirlos)."""
    try:
        store = StateStore(settings)
        workspace = gemini_workspace(store, key)
        manifest = json.loads((workspace / "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            return False
        expected_source = str(store.get("job", key).get("video_hash", "") or "")
        if expected_source and manifest.get("source") != expected_source:
            return False
        done = manifest.get("done")
        if isinstance(done, dict) and any(
            _verified_piece_exists(workspace, entry, require_sha=False) for entry in done.values()
        ):
            return True
        spans = manifest.get("spans")
        if isinstance(spans, dict) and any(
            _verified_piece_exists(workspace, entry, require_sha=True) for entry in spans.values()
        ):
            return True
        return False
    except (OSError, ValueError, RuntimeError):
        return False


def local_completion_ready(settings: Settings, key: str) -> bool:
    """True si la clase puede completarse sin red (TXT registrado o caché completa)."""
    try:
        valid_key = _validate_job_key(key)
        store = StateStore(settings)
        row = store.get("job", valid_key)
        if row.get("txt") and file_ok(row["txt"]):
            return True
        workspace = gemini_workspace(store, valid_key)
        return (
            assemble_cached(workspace, expected_source=str(row.get("video_hash", "") or ""))
            is not None
        )
    except Exception:  # noqa: BLE001 — comprobación local defensiva
        return False


def _post_proceso(
    txt: Path,
    archivo_mp4: Path | None,
    settings: Settings,
    log: Log,
    keep_video: bool = False,
    expected_video_hash: str = "",
) -> bool:
    if not file_ok(txt):
        raise ValueError("No hay un TXT válido. No se eliminará ningún video.")
    copied = not settings.drive_dir
    if settings.drive_dir:
        try:
            drive = Path(settings.drive_dir)
            if not drive.is_dir():
                raise OSError(
                    "La carpeta de copia no está disponible. Conecta la unidad o corrige la ruta."
                )
            destination = drive / txt.name
            if destination.resolve() != txt.resolve():
                src_hash = digest(txt)
                if not (destination.is_file() and file_ok(destination, src_hash)):
                    if destination.is_file() and destination.stat().st_size > 0:
                        prev_hash = digest(destination)
                        backup = destination.with_name(destination.name + ".previous")
                        fd_b, name_b = tempfile.mkstemp(prefix=".zoom2txt-prev-", dir=drive)
                        os.close(fd_b)
                        temp_b = Path(name_b)
                        try:
                            shutil.copy2(destination, temp_b)
                            if digest(temp_b) != prev_hash:
                                raise OSError("No se pudo respaldar la copia previa.")
                            os.replace(temp_b, backup)
                        finally:
                            temp_b.unlink(missing_ok=True)
                    fd, name = tempfile.mkstemp(prefix=".zoom2txt-", dir=drive)
                    os.close(fd)
                    temporary = Path(name)
                    try:
                        shutil.copy2(txt, temporary)
                        if digest(temporary) != src_hash:
                            raise OSError("La copia no coincide con la transcripción.")
                        os.replace(temporary, destination)
                    finally:
                        temporary.unlink(missing_ok=True)
            copied = True
            log(
                "[+] Copia local verificada en la carpeta elegida. La subida a la nube depende de su cliente de sincronización."
            )
        except OSError as exc:
            log("[!] Copia pendiente: " + redact(exc) + ". Se conservan TXT y video.")
    if (
        settings.delete_local_video
        and copied
        and archivo_mp4
        and archivo_mp4.is_file()
        and archivo_mp4.resolve().is_relative_to(settings.videos_dir.resolve())
    ):
        if keep_video:
            log(
                "[i] Se conserva el video porque hay tramos para revisar, editaste el TXT o "
                "la calidad de los tramos no se conoce (revisa Historial). "
                "Puedes borrarlo cuando lo revises."
            )
        elif expected_video_hash and not file_ok(archivo_mp4, expected_video_hash):
            log(
                "[i] Se conserva el video porque el archivo MP4 cambió respecto de la descarga verificada."
            )
        else:
            archivo_mp4.unlink()
            log("[+] Video local eliminado tras verificar el TXT y la copia local solicitada.")
    return copied


def retry_pending_copies(settings, log, cancel):
    store = StateStore(settings)
    synced_courses: dict[str, str] = {}
    for row in store.list("job"):
        if cancel.is_set():
            break
        if row.get("status") != "sync_pending":
            continue
        txt = Path(row.get("txt", ""))
        if not file_ok(txt, row.get("txt_hash", "")):
            log("[!] Falta la transcripción local de " + row.get("display_name", "clase"))
            continue
        video = Path(row["video"]) if row.get("video") else None
        if _post_proceso(
            txt,
            video,
            settings,
            log,
            keep_video=_should_keep_video(row),
            expected_video_hash=str(row.get("video_hash", "") or ""),
        ):
            cid = str(row.get("course_id", "") or "").strip()
            resolved_cname = ""
            if cid:
                resolved_cname = synced_courses.get(cid) or resolve_course_name(
                    store,
                    cid,
                    str(row.get("id", "") or ""),
                    course_name=str(row.get("course_name", "") or ""),
                )
                synced_courses[cid] = resolved_cname
            update_fields: dict = {"status": "done", "sync_local": True, "error": ""}
            if resolved_cname and not str(row.get("course_name", "") or "").strip():
                update_fields["course_name"] = resolved_cname
            store.put("job", row["id"], **update_fields)
    if synced_courses:
        from zoom2txt.notebooklm_bridge import update_course_compendium

        for cid, cname in synced_courses.items():
            if cancel.is_set():
                break
            try:
                update_course_compendium(settings, store, cid, log, course_name=cname)
            except Exception as exc:  # noqa: BLE001 — un fallo del compendio nunca afecta a las copias
                log("[!] Compendio para NotebookLM no actualizado: " + redact(exc))
    if not cancel.is_set() and getattr(settings, "notebooklm_upload", False):
        try:
            from zoom2txt.notebooklm_upload import retry_pending_uploads

            retry_pending_uploads(settings, store, log, cancel)
        except Exception as exc:  # noqa: BLE001 — un fallo de NotebookLM nunca afecta a las copias
            log("[!] NotebookLM: no se pudieron reintentar las subidas pendientes: " + redact(exc))


def retry_pending_cleanup(settings, log, cancel):
    """La edición Gemini no deja videos en YouTube: no hay limpieza remota."""
    del settings, log, cancel
