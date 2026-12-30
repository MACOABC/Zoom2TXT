"""Modelos de transcripción, su orden de uso y la cuota diaria recordada entre clases."""

from __future__ import annotations

import hashlib
import time

from zoom2txt.ai_models import next_pacific_midnight
from zoom2txt.workflow import DailyLimitReached

MODEL = "gemini-transcribe-1"
LEGACY_TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
# Escalera de respaldos con cuota propia cuando se agota la cuota diaria o cae Transcribe 1:
# primero la siguiente mejor IA dedicada de transcripción (3.5 Transcribe) y luego Flash-Lite.
SECONDARY_TRANSCRIBE_MODEL = LEGACY_TRANSCRIBE_MODEL
FALLBACK_MODEL = "gemini-3.1-flash-lite"
FALLBACK_MODELS: tuple[str, ...] = (SECONDARY_TRANSCRIBE_MODEL, FALLBACK_MODEL)
MODEL_LABELS = {
    MODEL: "Gemini Transcribe 1",
    LEGACY_TRANSCRIBE_MODEL: "Gemini 3.5 Transcribe",
    FALLBACK_MODEL: "Gemini 3.1 Flash-Lite",
}
# Un retryDelay corto en un 429 diario suele pertenecer al límite por minuto: por debajo
# de 10 min la renovación se calcula a medianoche del Pacífico más un margen de 2 min.
MIN_CREDIBLE_DAILY_RETRY = 600.0
QUOTA_RENEW_BUFFER_SECONDS = 120.0
QUOTA_MESSAGE = (
    "Se agotó la cuota gratuita diaria de Gemini. Lo ya transcrito se conserva y la clase "
    "continúa cuando se renueve la cuota (alrededor de las 3:00 de Lima)."
)


class GeminiDailyQuota(DailyLimitReached):
    """Se agotó la cuota gratuita diaria de Gemini: la clase sigue mañana."""

    def __init__(self, message: str = QUOTA_MESSAGE, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = retry_after  # segundos que pidió Google, si los dijo


def model_name(model: str) -> str:
    return MODEL_LABELS.get(model, model)


def active_ladder(use_fallback: bool = True) -> list[str]:
    return [MODEL, *FALLBACK_MODELS] if use_fallback else [MODEL]


def _key_fingerprint(api_key: str | None = None) -> str:
    """Huella SHA-256 truncada de la clave efectiva (nunca guarda la clave)."""
    if api_key is None:
        from zoom2txt.config import load_gemini_api_key

        api_key = load_gemini_api_key()
    cleaned = str(api_key or "").strip()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16] if cleaned else ""


def _blocked_until(store, api_key: str | None) -> dict[str, float]:
    """Hora de renovación por modelo, solo de lo anotado con la clave actual."""
    current = _key_fingerprint(api_key)
    return {
        row["id"]: float(row.get("until", 0) or 0)
        for row in store.list("gemini_quota")
        if str(row.get("key_fp") or "").strip() in ("", current)
    }


def exhausted_models(store, now: float | None = None, *, api_key: str | None = None) -> set[str]:
    """Modelos cuya cuota diaria ya se agotó (no se gastan pedidos en ellos)."""
    now = time.time() if now is None else now
    return {model for model, until in _blocked_until(store, api_key).items() if until > now}


def remember_exhausted(
    store,
    model: str,
    retry_seconds: float | None = 0.0,
    now: float | None = None,
    *,
    api_key: str | None = None,
) -> None:
    now = time.time() if now is None else now
    retry = float(retry_seconds or 0.0)
    if retry >= MIN_CREDIBLE_DAILY_RETRY:
        until = now + retry
    else:
        until = next_pacific_midnight(now) + QUOTA_RENEW_BUFFER_SECONDS
    store.put(
        "gemini_quota", model, until=until, noted=now, key_fp=_key_fingerprint(api_key)
    )


def quota_available(store, use_fallback: bool = True, *, api_key: str | None = None) -> bool:
    return bool(set(active_ladder(use_fallback)) - exhausted_models(store, api_key=api_key))


def quota_resume_time(
    store, use_fallback: bool = True, now: float | None = None, *, api_key: str | None = None
) -> float:
    """Hora en que vuelve a haber cuota en algún modelo; 0 si ya hay."""
    now = time.time() if now is None else now
    blocked = _blocked_until(store, api_key)
    untils = [blocked.get(model, 0.0) for model in active_ladder(use_fallback)]
    return 0.0 if min(untils) <= now else min(untils)


def clear_exhausted(store) -> int:
    """Borra todas las filas de cuota diaria del perfil y devuelve cuántas borró."""
    with store.connect() as db:
        cursor = db.execute(
            "DELETE FROM records WHERE namespace=? AND kind=?", (store.namespace, "gemini_quota")
        )
        return max(0, int(cursor.rowcount))
