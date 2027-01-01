"""Flujo recuperable de una clase: del enlace de Zoom, o de un archivo propio, al TXT.

Cada paso guarda lo que hizo (video, tramos, TXT) antes de empezar el siguiente. Una clase
interrumpida sigue donde quedó y nada de lo ya hecho se repite."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from zoom2txt import class_cards
from zoom2txt.assistant import Assistant
from zoom2txt.blackboard.access import cookies_path
from zoom2txt.config import DATA_DIR, Settings, load_gemini_api_key
from zoom2txt.download.zoom_downloader import ZoomDownloadError, descargar_zoom
from zoom2txt.knowledge import ingest_file
from zoom2txt.progress import (
    STAGE_AUDIO,
    STAGE_DOWNLOAD,
    STAGE_TRANSCRIBE,
    STAGE_VERIFY,
    ProgressLog,
    report,
)
from zoom2txt.security import read_private_json, redact, write_private_json
from zoom2txt.storage import (
    StateStore,
    atomic_write,
    digest,
    file_ok,
    resolve_course_name,
    safe_name,
)
from zoom2txt.transcription.gemini_client import GeminiAuthError
from zoom2txt.transcription.gemini_engine import (
    assemble_cached,
    cleanup_workspace,
    finish_class,
    transcribir_con_gemini,
)
from zoom2txt.transcription.quota import (
    QUOTA_MESSAGE,
    GeminiDailyQuota,
    quota_available,
    quota_resume_time,
)
from zoom2txt.transcription.vocabulary import course_vocabulary
from zoom2txt.work_items import WITH_TEXT
from zoom2txt.workflow import LOCAL_ZONE

Log = Callable[[str], None]
Stage = Callable[[int], None]
# Pide a Blackboard un enlace y unas cookies de Zoom recién emitidos.
Access = Callable[[], tuple[str, Path]]
STAGES = [
    "Obtener el video",
    "Preparar el audio",
    "Transcribir con Gemini",
    "Verificar y guardar",
]


# ── Caché de cada clase ───────────────────────────────────────────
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


# ── Una clase en proceso ──────────────────────────────────────────
@dataclass
class _Class:
    """La clase en proceso y lo que todos sus pasos necesitan."""

    settings: Settings
    store: StateStore
    key: str
    title: str  # como la ve el estudiante
    name: str  # como se llaman sus archivos
    log: Log
    on_stage: Stage
    cancel: threading.Event

    @property
    def workspace(self) -> Path:
        return gemini_workspace(self.store, self.key)

    @property
    def transcripts(self) -> Path:
        return self.settings.transcripts_dir / self.store.namespace

    def row(self) -> dict:
        return self.store.get("job", self.key)

    def save(self, **fields) -> None:
        self.store.put("job", self.key, **fields)


class _StageLog(ProgressLog):
    """Avisa que empezó la transcripción con el primer avance que llega de ella."""

    def __init__(self, job: _Class):
        super().__init__(job.log, getattr(job.log, "progress", None))
        self._on_stage = job.on_stage
        self._announced = False

    def progress(self, stage: int, fraction: float | None = None, detail: str = "") -> None:
        if stage == STAGE_TRANSCRIBE and not self._announced:
            self._announced = True
            self._on_stage(STAGE_TRANSCRIBE)
        if self._progress is not None:
            self._progress(stage, fraction, detail)


def run_pipeline(
    zoom_url: str,
    zoom_password: str,
    nombre_clase: str,
    settings: Settings,
    log: Log,
    on_stage: Stage,
    cancel: threading.Event,
    cookies_file: Path | None = None,
    job_key: str | None = None,
    access: Access | None = None,
) -> Path | None:
    """Deja el TXT verificado de la clase y devuelve su ruta; None si se pausó.

    Un TXT ya verificado, uno que editaste o unos tramos completos en caché terminan la
    clase sin descargar nada ni gastar cuota. ``access`` renueva el permiso de Zoom cuando
    no hay enlace guardado o el que había ya venció."""
    key = _validate_job_key(job_key or hashlib.sha256(zoom_url.encode()).hexdigest()[:24])
    job = _open_class(settings, key, nombre_clase, log, on_stage, cancel)
    try:
        txt = _finished_text(job)
        if txt is None and not cancel.is_set():
            source = _ZoomSource(zoom_url, zoom_password, cookies_file, access)
            txt = _transcribe(job, source)
        if txt is None:
            job.save(paused=True)
            return None
        return _deliver(job, txt)
    except InterruptedError:
        job.save(paused=True, error="")
        raise
    except BaseException as exc:
        job.save(paused=False, error=redact(str(exc)))
        raise


def _open_class(settings, key, title, log, on_stage, cancel) -> _Class:
    """Registra la clase, con su curso si se conoce, y le da nombre a sus archivos."""
    store = StateStore(settings)
    row = store.get("job", key)
    name = row.get("name") or safe_name(title, 105) + (
        "" if title.endswith(key[:8]) else "_" + key[:8]
    )
    status = row.get("status", "pending")
    if status in WITH_TEXT and not file_ok(row.get("txt")):
        status = "pending"  # borraste su TXT para transcribirla otra vez
    fields: dict = {"name": name, "display_name": title, "status": status, "paused": False}
    course_id = str(row.get("course_id") or store.get("catalog", key).get("course_id") or "")
    if course_id.strip() and not row.get("course_id"):
        fields["course_id"] = course_id.strip()
    course_name = resolve_course_name(
        store, course_id.strip(), key, course_name=str(row.get("course_name") or "").strip()
    )
    if course_name:
        fields["course_name"] = course_name
    store.put("job", key, **fields)
    return _Class(settings, store, key, title, name, log, on_stage, cancel)


# ── TXT que ya existe ─────────────────────────────────────────────
def _finished_text(job: _Class) -> Path | None:
    """El TXT de la clase si puede darse por hecho con lo que ya hay en esta PC."""
    row = job.row()
    txt = Path(row["txt"]) if row.get("txt") else None
    if txt and file_ok(txt):
        if _accept_edit(job.store, job.key, row):
            job.log(
                "[i] El TXT de esta clase cambió desde que se transcribió (¿lo editaste?). "
                "Se conserva tal cual y no se gasta cuota. Para una transcripción nueva, "
                "borra o mueve ese TXT y vuelve a procesar la clase."
            )
        else:
            job.log("[+] TXT existente verificado. Se completa el registro sin transcribir otra vez.")
        if job.workspace.exists():
            _cleanup_job_workspace(job.store, job.workspace)
        return txt
    marks = bool(job.settings.txt_time_marks)
    assembled = assemble_cached(
        job.workspace, expected_source=str(row.get("video_hash") or ""), time_marks=marks
    )
    if assembled is None or job.cancel.is_set():
        return None
    txt = finish_class(assembled, job.name, job.transcripts, _subtitles(job))
    _confirm_transcript(job, txt, assembled.stats)
    job.log(
        "[+] Se completó la clase con los tramos ya guardados: sin descargar ni pedir a Gemini."
    )
    return txt


def _accept_edit(store: StateStore, key: str, row: dict) -> bool:
    """Si corregiste el TXT después de transcribir, tu versión pasa a ser la buena."""
    known, current = row.get("txt_hash", ""), digest(Path(row["txt"]))
    if not known or current == known:
        return False
    original = row.get("txt_hash_original") or known
    store.put(
        "job", key, txt_hash=current, txt_hash_original=original, txt_edited=True, error=""
    )
    return True


def _confirm_transcript(job: _Class, txt: Path, stats: dict) -> None:
    """Confirma TXT, huella y avisos en SQLite; solo entonces borra la caché."""
    details = {name: value for name, value in stats.items() if name != "warnings"}
    marks = details.get("has_time_marks", details.get("time_marks", job.settings.txt_time_marks))
    details["has_time_marks"] = bool(marks)
    job.save(
        status="verifying",
        txt=str(txt),
        txt_hash=digest(txt),
        engine="gemini",
        gemini_stats=details,
        gemini_warnings=list(stats.get("warnings", [])),
        quality_known=bool(stats.get("quality_known", True)),
        txt_edited=False,
        paused=False,
        error="",
    )
    saved = job.row()
    if saved.get("txt") != str(txt) or not file_ok(txt, saved.get("txt_hash") or "sin huella"):
        raise ValueError("No hay un TXT íntegro verificado. Se conserva el video.")
    _cleanup_job_workspace(job.store, job.workspace)


# ── Video ─────────────────────────────────────────────────────────
@dataclass
class _ZoomSource:
    """De dónde baja el video: un enlace guardado o uno que se pide en el momento."""

    url: str
    password: str
    cookies: Path | None
    access: Access | None

    def renew(self) -> bool:
        """Pide a Blackboard un acceso nuevo, una sola vez."""
        if self.access is None:
            return False
        self.url, self.cookies = self.access()
        self.access = None
        return True


def _own_file(job: _Class) -> Path:
    """El audio o video que el estudiante agregó desde su PC. Nunca se mueve ni se borra."""
    row = job.row()
    media = Path(row["video"])
    if not file_ok(media):
        raise RuntimeError(
            f"No se encontró «{media.name}» en {media.parent}. Devuélvelo a esa carpeta o "
            "agrégalo otra vez desde donde esté."
        )
    report(job.log, STAGE_DOWNLOAD, None, "Leyendo tu archivo…")
    current = digest(media)
    if row.get("video_hash") and row["video_hash"] != current:
        job.log("[i] El archivo cambió desde la última vez: se transcribe como está ahora.")
    job.save(video_hash=current)
    return media


def _video(job: _Class, source: _ZoomSource) -> Path:
    """El MP4 de la clase: el que ya estaba verificado en esta PC o uno recién bajado."""
    row = job.row()
    saved = Path(row["video"]) if row.get("video") else None
    if saved and file_ok(saved, row.get("video_hash", "")):
        job.log("[+] Video local verificado. Se reutiliza la descarga guardada.")
        return saved
    access = cookies_path(job.store, job.key)
    if not source.url:
        source.url = str(_read_private_state(_link_file(job)).get("zoom_url") or "")
        if source.url and access.is_file():
            source.cookies = source.cookies or access  # el enlace solo abre con su permiso
    if not source.url and not source.renew():
        raise RuntimeError(
            "Falta el video y también su enlace. Busca las clases otra vez para recuperar el "
            "acceso a Zoom."
        )
    job.save(status="downloading")
    try:
        video = _download(job, source)
    except ZoomDownloadError:
        if source.access is None:
            raise
        job.log("[i] El acceso guardado a esta grabación venció. Se renueva desde Blackboard…")
        source.renew()
        video = _download(job, source)
    job.save(status="downloaded", video=str(video), video_hash=digest(video))
    access.unlink(missing_ok=True)
    return video


def _subtitles(job: _Class) -> Path | None:
    """Dónde van los subtítulos: con el nombre del video que se conserva, para que el
    reproductor los muestre solo. En las carpetas del estudiante no se escribe nada."""
    row = job.row()
    if job.settings.delete_local_video or row.get("source") == "local" or not file_ok(row.get("video")):
        return None
    return Path(row["video"]).with_suffix(".srt")


def _link_file(job: _Class) -> Path:
    """Archivo cifrado con el enlace de la grabación, para retomarla otro día."""
    return DATA_DIR / "jobs" / job.store.namespace / (job.key + ".json")


def _download(job: _Class, source: _ZoomSource) -> Path:
    private = _read_private_state(_link_file(job))
    if private.get("zoom_url") != source.url:
        write_private_json(_link_file(job), {**private, "zoom_url": source.url})
    return descargar_zoom(
        source.url,
        source.password,
        job.name,
        job.settings.videos_dir / job.store.namespace / job.key,
        job.log,
        source.cookies,
        cancel=job.cancel,
    )


# ── Transcripción ─────────────────────────────────────────────────
def _require_quota(job: _Class, api_key: str, use_fallback: bool) -> None:
    """Sin cuota no se descarga nada: la clase sigue cuando Google la renueve."""
    if quota_available(job.store, use_fallback, api_key=api_key):
        return
    resume = quota_resume_time(job.store, use_fallback, api_key=api_key)
    when = ""
    if resume:
        hour = datetime.fromtimestamp(resume, tz=UTC).astimezone(LOCAL_ZONE)
        when = f" Se renueva a las {hour:%H:%M} (Lima)."
    raise GeminiDailyQuota(QUOTA_MESSAGE + when)


def _transcribe(job: _Class, source: _ZoomSource) -> Path | None:
    """Consigue el video, lo transcribe y confirma el TXT. None si se pausó."""
    api_key = load_gemini_api_key()
    if not api_key:
        raise GeminiAuthError(
            "Falta tu clave de Gemini. Agrégala en Ajustes → Cuentas; sin ella no se "
            "puede transcribir."
        )
    use_fallback = bool(job.settings.transcribe_fallback)
    _require_quota(job, api_key, use_fallback)
    job.on_stage(STAGE_DOWNLOAD)
    media = _own_file(job) if job.row().get("source") == "local" else _video(job, source)
    if job.cancel.is_set():
        return None
    job.on_stage(STAGE_AUDIO)
    job.save(status="transcribing", engine="gemini", error="")
    row = job.row()
    vocabulary = course_vocabulary(job.store, str(row.get("course_id") or ""))
    if vocabulary:
        job.log(
            f"[i] Vocabulario del curso para Gemini: {len(vocabulary)} términos del material."
        )
    txt, stats = transcribir_con_gemini(
        media,
        job.name,
        job.transcripts,
        job.workspace,
        api_key,
        _StageLog(job),
        job.cancel,
        source_id=row["video_hash"],
        store=job.store,
        use_fallback=use_fallback,
        vocabulary=vocabulary,
        time_marks=bool(job.settings.txt_time_marks),
        cleanup=False,
        subtitles=_subtitles(job),
    )
    if txt is not None:
        _confirm_transcript(job, txt, stats)
    return txt


# ── Entrega ───────────────────────────────────────────────────────
def _deliver(job: _Class, txt: Path) -> Path:
    """Copia y registra el TXT ya verificado y lo deja listo para el asistente."""
    job.on_stage(STAGE_VERIFY)
    row = job.row()
    if not file_ok(txt, row.get("txt_hash", "")):
        raise ValueError("No hay un TXT íntegro verificado. Se conserva el video.")
    own_file = row.get("source") == "local"
    copied = _post_proceso(
        txt,
        Path(row["video"]) if row.get("video") and not own_file else None,
        job.settings,
        job.log,
        keep_video=_should_keep_video(row),
        expected_video_hash=str(row.get("video_hash") or ""),
    )
    job.save(
        status="done" if copied else "sync_pending", sync_local=copied, paused=False, error=""
    )
    course_id = str(row.get("course_id") or "").strip()
    course_name = str(row.get("course_name") or "").strip()
    if copied and course_id:
        from zoom2txt.notebooklm_bridge import update_course_compendium

        _optional(
            job.log,
            "Compendio para NotebookLM no actualizado",
            lambda: update_course_compendium(
                job.settings, job.store, course_id, job.log, course_name=course_name
            ),
        )
    if job.settings.notebooklm_upload:
        from zoom2txt.notebooklm_upload import upload_class

        _optional(
            job.log,
            "NotebookLM: subida automática no completada",
            lambda: upload_class(job.settings, job.store, job.key, job.log, cancel=job.cancel),
        )
    _optional(
        job.log,
        "El asistente leerá esta clase cuando lo abras",
        lambda: ingest_file(
            job.settings, txt, course_id, course_name, "transcript", job.title, job.store
        ),
    )
    if job.settings.class_cards:
        _optional(job.log, "La ficha de esta clase queda pendiente", lambda: _prepare_card(job, txt))
    return txt


def _prepare_card(job: _Class, txt: Path) -> None:
    """Resumen, temas, tareas y fechas de la clase, si no los tiene o si su texto cambió."""
    ai = Assistant(job.settings, job.store)
    location = str(txt.resolve())
    for source in class_cards.missing(job.store):
        if source["file_path"] == location and ai.ready():
            job.log("[i] Preparando la ficha de la clase: resumen, temas, tareas y fechas…")
            ai.make_card(source, cancel=job.cancel)


def _optional(log: Log, failure: str, action: Callable[[], object]) -> None:
    """Hace algo que complementa la clase; si falla se avisa, pero la clase ya está lista."""
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        log(f"[!] {failure}: {redact(exc)}")


# ── Consultas y tareas aparte ─────────────────────────────────────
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


def has_partial_transcription(
    settings: Settings, key: str, store: StateStore | None = None
) -> bool:
    """True si la clase tiene tramos o partes verificadas en caché (se retoma sin repetirlos)."""
    try:
        store = store or StateStore(settings)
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


def local_completion_ready(settings: Settings, key: str, store: StateStore | None = None) -> bool:
    """True si la clase puede completarse sin red (TXT registrado o caché completa)."""
    try:
        valid_key = _validate_job_key(key)
        store = store or StateStore(settings)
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


def _copy_text(txt: Path, folder: Path) -> None:
    """Copia el TXT a la carpeta elegida y comprueba la copia. Si ahí había otra versión,
    la guarda como ``.previous``."""
    if not folder.is_dir():
        raise OSError(
            "La carpeta de copia no está disponible. Conecta la unidad o corrige la ruta."
        )
    destination = folder / txt.name
    source_hash = digest(txt)
    if destination.resolve() == txt.resolve() or file_ok(destination, source_hash):
        return
    if file_ok(destination):
        previous = destination.with_name(destination.name + ".previous")
        atomic_write(previous, destination.read_bytes())
    atomic_write(destination, txt.read_bytes())
    if not file_ok(destination, source_hash):
        raise OSError("La copia no coincide con el original.")


def _drop_video(video: Path, settings: Settings, log: Log, keep: bool, checksum: str) -> None:
    """Borra el MP4 descargado si el estudiante lo pidió y ya no hace falta para revisar."""
    if not video.is_file() or not video.resolve().is_relative_to(settings.videos_dir.resolve()):
        return
    if keep:
        log(
            "[i] Se conserva el video porque hay tramos para revisar, editaste el TXT o "
            "la calidad de los tramos no se conoce (revisa Historial). "
            "Puedes borrarlo cuando lo revises."
        )
    elif checksum and not file_ok(video, checksum):
        log(
            "[i] Se conserva el video porque el archivo MP4 cambió respecto de la descarga "
            "verificada."
        )
    else:
        try:
            video.with_suffix(".srt").unlink(missing_ok=True)
            video.unlink()
        except OSError:
            log(
                "[i] El video está abierto en otro programa y no se pudo borrar. "
                "Puedes borrarlo tú cuando lo cierres; el TXT ya está listo."
            )
        else:
            log("[+] Video local eliminado tras verificar el TXT y la copia local solicitada.")


def _post_proceso(
    txt: Path,
    archivo_mp4: Path | None,
    settings: Settings,
    log: Log,
    keep_video: bool = False,
    expected_video_hash: str = "",
) -> bool:
    """Copia el TXT y, si corresponde, borra el video. False si la copia quedó pendiente."""
    if not file_ok(txt):
        raise ValueError("No hay un TXT válido. No se eliminará ningún video.")
    if settings.drive_dir:
        try:
            _copy_text(txt, Path(settings.drive_dir))
        except OSError as exc:
            log("[!] Copia pendiente: " + redact(exc) + ". Se conservan TXT y video.")
            return False
        log(
            "[+] Copia local verificada en la carpeta elegida. La subida a la nube depende de "
            "su cliente de sincronización."
        )
    if settings.delete_local_video and archivo_mp4:
        _drop_video(archivo_mp4, settings, log, keep_video, expected_video_hash)
    return True


def copies_pending(settings: Settings, store: StateStore) -> bool:
    """¿Queda alguna copia a Drive o a NotebookLM por terminar?"""
    from zoom2txt.notebooklm_upload import has_pending_uploads

    return has_pending_uploads(settings, store) or any(
        row.get("status") == "sync_pending" for row in store.list("job")
    )


def retry_pending_copies(settings: Settings, log: Log, cancel: threading.Event) -> int:
    """Termina las copias que quedaron pendientes; devuelve cuántas clases completó."""
    from zoom2txt.notebooklm_bridge import update_course_compendium
    from zoom2txt.notebooklm_upload import retry_pending_uploads

    store = StateStore(settings)
    courses: dict[str, str] = {}
    completed = 0
    for row in store.list("job"):
        if cancel.is_set():
            return completed
        if row.get("status") != "sync_pending":
            continue
        if not file_ok(row.get("txt")):
            log("[!] Falta la transcripción local de " + row.get("display_name", "clase"))
            continue
        txt = Path(row["txt"])
        if _accept_edit(store, row["id"], row):
            row = store.get("job", row["id"])
        own_file = row.get("source") == "local"
        if not _post_proceso(
            txt,
            Path(row["video"]) if row.get("video") and not own_file else None,
            settings,
            log,
            keep_video=_should_keep_video(row),
            expected_video_hash=str(row.get("video_hash") or ""),
        ):
            continue
        fields: dict = {"status": "done", "sync_local": True, "error": ""}
        course_id = str(row.get("course_id") or "").strip()
        if course_id:
            courses[course_id] = courses.get(course_id) or resolve_course_name(
                store, course_id, row["id"], course_name=str(row.get("course_name") or "")
            )
            if courses[course_id]:
                fields["course_name"] = courses[course_id]
        store.put("job", row["id"], **fields)
        completed += 1
    for course_id, name in courses.items():
        if cancel.is_set():
            return completed
        update_course_compendium(settings, store, course_id, log, course_name=name)
    if settings.notebooklm_upload:
        retry_pending_uploads(settings, store, log, cancel)
    return completed
