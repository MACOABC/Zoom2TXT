"""Comprueba que todo esté listo para trabajar, sin mostrar nunca datos privados."""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from zoom2txt import config
from zoom2txt.config import BB_COOKIES_FILE, Settings, credentials_status
from zoom2txt.download.zoom_downloader import yt_dlp_path
from zoom2txt.processes import run_process
from zoom2txt.security import redact
from zoom2txt.storage import StateStore

MIN_FREE_GB = 2  # con menos no cabe una clase larga
LOW_FREE_GB = 10


@dataclass(frozen=True)
class HealthResult:
    key: str
    title: str
    status: str  # ok | warning | error
    summary: str
    detail: str = ""

    def public(self) -> dict:
        """Para el informe que se comparte: sin secretos ni el nombre de la carpeta personal."""
        value = asdict(self)
        home = re.compile(re.escape(str(Path.home())), re.I)
        for name in ("summary", "detail"):
            value[name] = home.sub("%USERPROFILE%", redact(value[name]))
        return value


Finding = tuple[str, str, str]  # (estado, resumen, detalle)


# ── En esta PC ────────────────────────────────────────────────────
def _accounts(settings: Settings) -> Finding:
    missing = credentials_status(settings)
    if "gemini" in missing:
        return "error", "Falta tu clave de Gemini", "Agrégala en Ajustes → Cuentas para transcribir."
    if missing:
        return (
            "warning",
            "Sin cuenta de Blackboard",
            "Puedes transcribir tus archivos. Para buscar clases, agrega tu campus en Ajustes → "
            "Cuentas.",
        )
    return "ok", "Datos de acceso completos", ""


def _folder(path: Path) -> Finding:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".zoom2txt-check-", dir=path):
            pass
    except OSError as exc:
        return "error", "No se puede escribir en esta carpeta", f"{path}: {exc}"
    return "ok", "Disponible", str(path)


def _disk(settings: Settings) -> Finding:
    free = shutil.disk_usage(settings.videos_dir).free / 1024**3
    if free < MIN_FREE_GB:
        return "error", f"Solo quedan {free:.1f} GB libres", "Libera al menos 2 GB."
    if free < LOW_FREE_GB:
        return (
            "warning",
            f"Quedan {free:.1f} GB libres",
            "Transcribe pocas clases a la vez o borra cada video al terminar (Ajustes).",
        )
    return "ok", f"{free:.0f} GB libres", ""


def _engines(settings: Settings) -> Finding:
    from zoom2txt.transcription.audio import ffmpeg_path

    if not ffmpeg_path():
        return (
            "error",
            "Falta ffmpeg, que prepara el audio",
            "Vuelve a descargar la app completa.",
        )
    if not yt_dlp_path():
        return (
            "warning",
            "Falta yt-dlp",
            "Solo hace falta con el reproductor antiguo de Zoom.",
        )
    return "ok", "ffmpeg y yt-dlp disponibles", ""


def _engines_run(settings: Settings) -> Finding:
    """Además de estar, ffmpeg arranca: un antivirus puede haberlo bloqueado."""
    from zoom2txt.transcription.audio import ffmpeg_path

    found = _engines(settings)
    converter = ffmpeg_path()
    if converter:
        try:
            broken = run_process([converter, "-hide_banner", "-version"], timeout=20).returncode
        except (OSError, RuntimeError) as exc:
            return "error", "ffmpeg está, pero no se puede ejecutar", str(exc)
        if broken:
            return "error", "ffmpeg está, pero no se puede ejecutar", f"Código {broken}."
    return found


def _database(settings: Settings) -> Finding:
    jobs = len(StateStore(settings).list("job"))
    return "ok", f"{jobs} trabajos guardados", ""


def _quota(settings: Settings) -> Finding:
    from zoom2txt.ai_models import next_pacific_midnight
    from zoom2txt.transcription import quota
    from zoom2txt.workflow import LOCAL_ZONE

    def hour(moment: float) -> str:
        return datetime.fromtimestamp(moment, LOCAL_ZONE).strftime("%H:%M")

    now = time.time()
    store = StateStore(settings)
    exhausted = quota.exhausted_models(store, now=now)
    if quota.MODEL not in exhausted:
        renewal = hour(next_pacific_midnight(now))
        return "ok", "Disponible", f"Google la renueva cada día a las {renewal} (Lima)."
    renewal = hour(quota.quota_resume_time(store, use_fallback=False, now=now))
    spare = [model for model in quota.FALLBACK_MODELS if model not in exhausted]
    if settings.transcribe_fallback and spare:
        detail = f"Mientras tanto se usa {quota.model_name(spare[0])}."
    elif settings.auto_resume_quota:
        detail = "La cola sigue sola si dejas la app abierta."
    else:
        detail = "Pulsa «Continuar» cuando se renueve."
    main = quota.model_name(quota.MODEL)
    return "warning", f"{main} agotó la cuota de hoy; vuelve a las {renewal} (Lima)", detail


# ── Por Internet ──────────────────────────────────────────────────
def _blackboard(settings: Settings) -> Finding:
    from zoom2txt.auth.credentials import get_blackboard_password
    from zoom2txt.blackboard.client import BlackboardClient

    if "blackboard" in credentials_status(settings):
        return "warning", "Sin configurar", "Agrega tu campus en Ajustes → Cuentas."
    if BB_COOKIES_FILE.is_file():
        client = BlackboardClient(settings.blackboard_url, lambda _: None)
        try:
            if client.is_logged_in():
                return "ok", "Sesión activa", ""
        finally:
            client.session.close()
    if get_blackboard_password(settings.blackboard_url, settings.zoom_user):
        return "ok", "La app inicia sesión sola cuando hace falta", ""
    return "warning", "No hay una sesión activa", "La próxima búsqueda te pedirá iniciar sesión."


def _gemini(settings: Settings) -> Finding:
    from zoom2txt.google_errors import classify_error
    from zoom2txt.transcription.quota import MODEL, model_name

    key = config.load_gemini_api_key()
    if not key:
        return "error", "Falta tu clave de Gemini", "Agrégala en Ajustes → Asistente IA."
    from google import genai

    client = genai.Client(api_key=key, http_options={"api_version": "v1beta", "timeout": 30_000})
    try:
        client.models.get(model=MODEL)
    except Exception as exc:  # noqa: BLE001 — cualquier fallo de Google se explica en la lista
        kind = classify_error(exc).kind
        if kind == "network":
            return "warning", "No se pudo conectar con Google", "Revisa tu conexión a Internet."
        if kind in ("overloaded", "rate_minute", "rate_day"):
            return "warning", "Google está ocupado; no se pudo comprobar", redact(exc)[:300]
        return "error", "Google rechazó la clave", redact(exc)[:300]
    return "ok", f"Clave válida; {model_name(MODEL)} disponible", ""


# ── Todas, en el orden en que se muestran ─────────────────────────
Check = Callable[[Settings], Finding]
CHECKS: tuple[tuple[str, str, Check], ...] = (
    ("accounts", "Datos de acceso", _accounts),
    ("blackboard", "Blackboard", _blackboard),
    ("gemini", "Clave de Gemini", _gemini),
    ("gemini_quota", "Cuota de Gemini", _quota),
    ("engines", "Herramientas", _engines_run),
    ("videos", "Carpeta de videos", lambda settings: _folder(settings.videos_dir)),
    ("transcripts", "Carpeta de textos", lambda settings: _folder(settings.transcripts_dir)),
    ("materials", "Carpeta de material", lambda settings: _folder(settings.materials_dir)),
    ("drive", "Carpeta de copia", lambda settings: _folder(Path(settings.drive_dir))),
    ("disk", "Espacio en disco", _disk),
    ("database", "Historial", _database),
)
# Lo que impide empezar una clase; se comprueba en un instante y sin red.
BLOCKING: dict[str, Check] = {
    "videos": lambda settings: _folder(settings.videos_dir),
    "transcripts": lambda settings: _folder(settings.transcripts_dir),
    "disk": _disk,
    "engines": _engines,
    "database": _database,
}


def _run(key: str, title: str, check: Check, settings: Settings, failed: str) -> HealthResult:
    try:
        return HealthResult(key, title, *check(settings))
    except Exception as exc:  # noqa: BLE001 — una comprobación rota no oculta a las demás
        return HealthResult(key, title, failed, "No se pudo comprobar", redact(exc)[:300])


def full_health(settings: Settings) -> list[HealthResult]:
    """Todas las comprobaciones, a la vez: tardan lo que tarde la más lenta."""
    checks = [row for row in CHECKS if row[0] != "drive" or settings.drive_dir]
    with ThreadPoolExecutor(len(checks)) as pool:
        return list(pool.map(lambda row: _run(*row, settings, "warning"), checks))


def pipeline_blockers(settings: Settings) -> list[HealthResult]:
    """Problemas de esta PC que harían fallar una descarga. Las cuentas se revisan aparte."""
    titles = {key: title for key, title, _ in CHECKS}
    results = [
        _run(key, titles[key], check, settings, "error") for key, check in BLOCKING.items()
    ]
    return [result for result in results if result.status == "error"]
