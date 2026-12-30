"""Preflight and health checks that never expose user credentials."""

from __future__ import annotations

import re
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

from zoom2txt.ai_models import model_label
from zoom2txt.config import BB_COOKIES_FILE, Settings, credentials_status, load_gemini_api_key
from zoom2txt.download.zoom_downloader import yt_dlp_path
from zoom2txt.processes import run_process
from zoom2txt.security import redact
from zoom2txt.storage import StateStore

HEALTH_ORDER = (
    "accounts",
    "blackboard",
    "youtube",
    "gemini_quota",
    "engines",
    "videos",
    "transcripts",
    "materials",
    "disk",
    "database",
    "drive",
    "ai_assistant",
)


@dataclass(frozen=True)
class HealthResult:
    key: str
    title: str
    status: str  # ok | warning | error
    summary: str
    detail: str = ""

    def public(self) -> dict:
        value = asdict(self)
        home = str(Path.home())
        pattern = re.compile(re.escape(home), re.I) if home else None
        for field in ("summary", "detail"):
            text = redact(value[field])
            if pattern is not None:
                text = pattern.sub("%USERPROFILE%", text)
            value[field] = text
        return value


def _directory_check(key: str, title: str, path: Path) -> HealthResult:
    path = Path(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise OSError("la ruta no es una carpeta")
        with tempfile.NamedTemporaryFile(prefix=".zoom2txt-check-", dir=path):
            pass
        return HealthResult(key, title, "ok", "Disponible y con permiso de escritura")
    except OSError as exc:
        return HealthResult(
            key,
            title,
            "error",
            "No se puede escribir en esta carpeta",
            f"{path}: {exc}",
        )


def quick_health(settings: Settings) -> list[HealthResult]:
    """Fast, local-only checks safe to run before starting a pipeline."""

    results: list[HealthResult] = []
    try:
        missing = credentials_status(settings)
        if missing:
            labels = {
                "blackboard": "dirección de Blackboard",
                "zoom": "cuenta o contraseña de Zoom",
                "gemini": "clave de Gemini",
            }
            detail = ", ".join(labels.get(item, item) for item in missing)
            results.append(
                HealthResult(
                    "accounts",
                    "Cuentas",
                    "error",
                    "La configuración de cuentas está incompleta",
                    detail,
                )
            )
        else:
            results.append(
                HealthResult("accounts", "Cuentas", "ok", "Credenciales locales disponibles")
            )
    except Exception as exc:  # noqa: BLE001 — keyring backends vary by OS
        results.append(
            HealthResult(
                "accounts",
                "Cuentas",
                "error",
                "No se pudo abrir el almacén seguro de credenciales",
                str(exc),
            )
        )

    results.extend(
        (
            _directory_check("videos", "Videos temporales", settings.videos_dir),
            _directory_check("transcripts", "Transcripciones", settings.transcripts_dir),
            _directory_check("materials", "Material", settings.materials_dir),
        )
    )

    try:
        free = shutil.disk_usage(settings.videos_dir).free
        free_gb = free / (1024**3)
        if free_gb < 2:
            status = "error"
            summary = f"Solo quedan {free_gb:.1f} GB libres"
            detail = "Libera al menos 2 GB antes de descargar otra clase."
        elif free_gb < 10:
            status = "warning"
            summary = f"Quedan {free_gb:.1f} GB libres"
            detail = "Procesa tandas pequeñas o activa el borrado local verificado."
        else:
            status = "ok"
            summary = f"{free_gb:.1f} GB libres para trabajar"
            detail = ""
        results.append(HealthResult("disk", "Espacio en disco", status, summary, detail))
    except OSError as exc:
        results.append(
            HealthResult("disk", "Espacio en disco", "error", "No se pudo medir", str(exc))
        )

    from zoom2txt.transcription.gemini_engine import ffmpeg_path

    converter = ffmpeg_path()
    extractor = yt_dlp_path()
    if not converter:
        engines = HealthResult(
            "engines",
            "Motores de procesamiento",
            "error",
            "Falta ffmpeg (prepara el audio para Gemini)",
            "Vuelve a extraer el ZIP completo: ffmpeg.exe debe estar junto a Zoom2TXT Gemini.",
        )
    elif not extractor or not Path(extractor).is_file():
        engines = HealthResult(
            "engines",
            "Motores de procesamiento",
            "warning",
            "ffmpeg disponible; falta yt-dlp (solo para el reproductor antiguo de Zoom)",
            "Las grabaciones del reproductor nuevo se descargan sin yt-dlp.",
        )
    else:
        engines = HealthResult(
            "engines", "Motores de procesamiento", "ok", "ffmpeg y yt-dlp están disponibles"
        )
    results.append(engines)

    try:
        StateStore(settings).list("job")
        results.append(HealthResult("database", "Historial local", "ok", "Base de datos accesible"))
    except Exception as exc:  # noqa: BLE001 — SQLite/storage boundary
        results.append(
            HealthResult(
                "database",
                "Historial local",
                "error",
                "La base de datos necesita revisión",
                str(exc),
            )
        )

    if settings.drive_dir:
        results.append(_directory_check("drive", "Carpeta de copia", Path(settings.drive_dir)))
    else:
        results.append(
            HealthResult(
                "drive",
                "Segunda copia",
                "warning",
                "No configurada",
                "Es opcional; el TXT principal seguirá guardándose localmente.",
            )
        )

    gemini_key = (settings.gemini_api_key or "").strip() or load_gemini_api_key()
    if gemini_key:
        results.append(
            HealthResult(
                "ai_assistant",
                "Asistente IA (Gemini Cloud)",
                "ok",
                f"Clave configurada · modelo {model_label(settings.gemini_model)}",
                "Capa gratuita de Google AI Studio con tu propia clave; la IA no corre en tu PC.",
            )
        )
    else:
        results.append(
            HealthResult(
                "ai_assistant",
                "Asistente IA (Gemini Cloud)",
                "warning",
                "Opcional · Sin GEMINI_API_KEY",
                "Configura tu clave gratuita en Asistente IA o Ajustes (sin tarjeta).",
            )
        )
    return results


def _version_date(value: str) -> date | None:
    match = re.fullmatch(r"(\d{4})\.(\d{1,2})\.(\d{1,2})(?:\..*)?", value.strip())
    try:
        return date(*map(int, match.groups())) if match else None
    except ValueError:
        return None


def full_health(settings: Settings, cancelled=lambda: False) -> list[HealthResult]:
    """Detailed checks. Network/subprocess failures degrade to clear statuses."""

    results = quick_health(settings)
    by_key = {result.key: result for result in results}
    if cancelled():
        return results

    from zoom2txt.transcription.gemini_engine import ffmpeg_path

    converter = ffmpeg_path()
    if converter and by_key.get("engines") and by_key["engines"].status != "error":
        try:
            probe = run_process([converter, "-hide_banner", "-version"], timeout=20)
            if probe.returncode:
                raise RuntimeError("ffmpeg no respondió correctamente")
            ff_version = probe.stdout.decode("utf-8", "replace").strip().splitlines()[0]
            ff_version = " ".join(ff_version.split()[:3])
            previous = by_key["engines"]
            by_key["engines"] = HealthResult(
                "engines",
                "Motores de procesamiento",
                previous.status,
                ff_version + (" · yt-dlp disponible" if previous.status == "ok" else ""),
                previous.detail or "Ejecutable verificado localmente.",
            )
        except Exception as exc:  # noqa: BLE001 — subprocess/runtime boundary
            by_key["engines"] = HealthResult(
                "engines",
                "Motores de procesamiento",
                "error",
                "Los archivos existen, pero no se pueden ejecutar",
                str(exc),
            )

    if cancelled():
        return list(by_key.values())
    try:
        from zoom2txt.blackboard.client import BlackboardClient

        if not BB_COOKIES_FILE.is_file():
            by_key["blackboard"] = HealthResult(
                "blackboard",
                "Blackboard",
                "warning",
                "Todavía no hay una sesión guardada",
                "La app abrirá el inicio institucional cuando busques.",
            )
        elif BlackboardClient(settings.blackboard_url, lambda _: None).is_logged_in():
            by_key["blackboard"] = HealthResult(
                "blackboard", "Blackboard", "ok", "Sesión institucional activa"
            )
        else:
            by_key["blackboard"] = HealthResult(
                "blackboard",
                "Blackboard",
                "warning",
                "La sesión venció o Blackboard no respondió",
                "Pulsa Buscar para iniciar sesión de nuevo.",
            )
    except Exception as exc:  # noqa: BLE001 — Blackboard client boundary
        by_key["blackboard"] = HealthResult(
            "blackboard",
            "Blackboard",
            "warning",
            "No se pudo comprobar ahora",
            str(exc),
        )

    if cancelled():
        return list(by_key.values())
    try:
        from zoom2txt.config import load_gemini_api_key
        from zoom2txt.transcription.gemini_engine import MODEL

        key = load_gemini_api_key()
        if not key:
            raise RuntimeError("Agrega tu clave en Ajustes → Asistente IA.")
        from google import genai

        client = genai.Client(api_key=key, http_options={"api_version": "v1beta", "timeout": 30_000})
        info = client.models.get(model=MODEL)
        by_key["youtube"] = HealthResult(
            "youtube",
            "Gemini Transcribe",
            "ok",
            "Clave válida y modelo de transcripción disponible",
            str(getattr(info, "display_name", "") or MODEL),
        )
    except Exception as exc:  # noqa: BLE001 — API boundary
        by_key["youtube"] = HealthResult(
            "youtube",
            "Gemini Transcribe",
            "error",
            "La clave de Gemini necesita atención",
            redact(str(exc))[:300],
        )

    try:
        from zoom2txt.ai_models import next_pacific_midnight
        from zoom2txt.transcription import gemini_engine
        from zoom2txt.workflow import LOCAL_ZONE

        now = time.time()
        store = StateStore(settings)
        exhausted = gemini_engine.exhausted_models(store, now=now)
        if gemini_engine.MODEL in exhausted:
            resume_at = gemini_engine.quota_resume_time(store, use_fallback=False, now=now)
            if resume_at <= now:
                resume_at = next_pacific_midnight(now) + gemini_engine.QUOTA_RENEW_BUFFER_SECONDS
            hhmm = datetime.fromtimestamp(resume_at, LOCAL_ZONE).strftime("%H:%M")
            fallback_active = bool(getattr(settings, "transcribe_fallback", True))
            next_fallback = (
                next((m for m in gemini_engine.FALLBACK_MODELS if m not in exhausted), None)
                if fallback_active
                else None
            )
            auto_resume = bool(getattr(settings, "auto_resume_quota", True))
            if next_fallback:
                fb_label = gemini_engine.MODEL_LABELS.get(next_fallback, next_fallback)
                detail = f"Mientras tanto se usa {fb_label}"
            elif auto_resume:
                detail = "La tanda se retoma sola si la app está abierta"
            else:
                detail = (
                    "Reanudación automática desactivada; pulsa «Continuar pendientes» "
                    "cuando se renueve"
                )
            model_name = gemini_engine.MODEL_LABELS.get(
                gemini_engine.MODEL, gemini_engine.MODEL
            )
            by_key["gemini_quota"] = HealthResult(
                "gemini_quota",
                "Cuota de Gemini",
                "warning",
                f"{model_name} agotó la cuota de hoy · se renueva a las {hhmm} (Lima)",
                detail,
            )
        else:
            by_key["gemini_quota"] = HealthResult(
                "gemini_quota",
                "Cuota de Gemini",
                "ok",
                "Cuota diaria disponible",
                "Cuota diaria de Google AI Studio; se renueva a medianoche del Pacífico (~03:00 de Lima)",
            )
    except Exception as exc:  # noqa: BLE001 — local quota state/import boundary
        by_key["gemini_quota"] = HealthResult(
            "gemini_quota",
            "Cuota de Gemini",
            "warning",
            "No se pudo comprobar ahora",
            redact(str(exc))[:300],
        )

    return [by_key[key] for key in HEALTH_ORDER if key in by_key]


def pipeline_blockers(settings: Settings) -> list[HealthResult]:
    required = {"accounts", "videos", "transcripts", "disk", "engines", "database"}
    return [
        result
        for result in quick_health(settings)
        if result.key in required and result.status == "error"
    ]
