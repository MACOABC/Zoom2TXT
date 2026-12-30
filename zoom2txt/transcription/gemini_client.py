"""Pedir a Gemini el texto de un audio: modelos, turnos, reintentos y respaldo.

Escalera de modelos: ``gemini-transcribe-1`` (el mejor y el único que dice cuándo se
pronunció cada palabra); si agota su cuota diaria o no responde, ``gemini-3.5-transcribe``;
y al final ``gemini-3.1-flash-lite``. Cada uno tiene su propia cuota gratuita."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from zoom2txt import background
from zoom2txt.google_errors import classify_error
from zoom2txt.progress import STAGE_TRANSCRIBE, report
from zoom2txt.security import redact
from zoom2txt.transcription import timing
from zoom2txt.transcription.quality import (
    LOOP_MARK,
    clean_generic_output,
    find_loops,
    loop_needs_retry,
    strip_vocabulary_echo,
    trim_loop,
)
from zoom2txt.transcription.quota import (
    FALLBACK_MODEL,
    FALLBACK_MODELS,
    LEGACY_TRANSCRIBE_MODEL,
    MODEL,
    QUOTA_MESSAGE,
    GeminiDailyQuota,
    model_name,
)

Log = Callable[[str], None]

LANGUAGE = "es-419"
MODE = "VERBATIM"
# Máximo de audio por pedido. Transcribe 1 pierde texto en pedidos muy largos (ver
# ``audio.CHUNK_SECONDS``), 3.5 Transcribe falla a los 30 min y los modelos generales
# omiten frases a partir de los 15.
MODEL_MAX_SECONDS = {MODEL: 23 * 60, LEGACY_TRANSCRIBE_MODEL: 23 * 60}
GENERIC_MAX_SECONDS = 15 * 60
MODEL_OUTPUT_LIMITS = {MODEL: 262_144, LEGACY_TRANSCRIBE_MODEL: 32_768}
# Una clase densa produce ~200 tokens por minuto; este tope corta un bucle en segundos.
OUTPUT_TOKENS_PER_MINUTE = 700
TOKENS_PER_SECOND = 25
# Límites gratuitos: Transcribe 1 admite 30 pedidos y 100 000 tokens por minuto (unos tres
# tramos de 20 min); 3.5 Transcribe, 10 000 tokens, es decir, un tramo por minuto.
TOKENS_PER_MINUTE = {MODEL: 100_000}
MIN_GAP_SECONDS = {MODEL: 3.0, LEGACY_TRANSCRIBE_MODEL: 62.0}
# Los «503: alta demanda» suelen durar segundos: se insiste pronto, y si no cede se usa
# otro modelo y se deja descansar al saturado.
RETRY_SECONDS = (5.0, 15.0, 30.0, 60.0)
DOWN_SECONDS = 600.0
MAX_RATE_RETRIES = 12
# Ningún pedido puede quedarse colgado: un tramo de 20 min se resuelve en 10 a 60 s.
REQUEST_TIMEOUT_MS = 300_000
PROCESSING_SECONDS = 300
PAUSED = "Transcripción pausada. Se conserva lo ya transcrito."
AUTH_MESSAGE = "Gemini rechazó la clave. Revísala en Ajustes → Asistente IA."
DENIED_MESSAGE = (
    "Google no permite usar la API de Gemini con el proyecto de tu clave. Crea una clave nueva "
    "en Google AI Studio y pégala en Ajustes → Asistente IA."
)
GENERIC_PROMPT = (
    "Transcribe de forma literal y completa, en español, todo lo que se habla en este audio de una "
    "clase universitaria. Escribe exactamente las palabras dichas, incluidas las preguntas de los "
    "alumnos. No resumas, no omitas partes, no traduzcas, no corrijas lo que dice el profesor y no "
    "agregues títulos, comentarios, nombres de hablantes ni marcas de tiempo. Usa párrafos y "
    "puntuación normales. Si un tramo es inaudible, sigue con lo siguiente."
)


class GeminiAuthError(RuntimeError):
    """La clave de Gemini falta, es inválida o no tiene permiso."""


class GeminiUnavailable(RuntimeError):
    """Google no respondió tras varios intentos; la clase queda pendiente."""

    def __init__(self, message: str, *, offline: bool = False):
        super().__init__(message)
        self.offline = offline  # sin conexión: probar otro modelo no serviría de nada


class NeedsSplit(RuntimeError):
    """El tramo es más largo de lo que admite el modelo que toca usar."""


@dataclass
class ChunkResult:
    text: str
    finish: str
    input_tokens: int
    output_tokens: int
    attempts: int
    model: str = MODEL
    words: list[timing.Word] | None = None  # segundos desde el inicio del audio enviado


# ── Turnos ────────────────────────────────────────────────────────
class Turns:
    """Ritmo de pedidos y modelos saturados, en común para todas las clases."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}
        self._sent: dict[str, list[tuple[float, float]]] = {}
        self._down: dict[str, float] = {}

    def wait_seconds(self, model: str, tokens: float, now: float) -> float:
        """Cuánto falta para poder enviar otro pedido de ``tokens`` sin que Google lo rechace."""
        wait = 0.0
        if model in self._last:
            wait = self._last[model] + MIN_GAP_SECONDS.get(model, 0.0) - now
        budget = TOKENS_PER_MINUTE.get(model)
        if budget:
            recent = [(at, n) for at, n in self._sent.get(model, []) if now - at < 60]
            total = sum(n for _, n in recent) + tokens
            for at, n in recent:
                if total <= budget:
                    break
                wait = max(wait, at + 60 - now)
                total -= n
        return max(0.0, wait)

    def note(self, model: str, tokens: float, now: float) -> None:
        self._last[model] = now
        recent = [(at, n) for at, n in self._sent.get(model, []) if now - at < 60]
        self._sent[model] = [*recent, (now, tokens)]

    def refund(self, model: str) -> None:
        if self._sent.get(model):
            self._sent[model].pop()

    def rest(self, model: str, now: float) -> None:
        self._down[model] = now + DOWN_SECONDS

    def resting(self, model: str, now: float) -> bool:
        return self._down.get(model, 0.0) > now


_SHARED_TURNS = Turns()


# ── Cliente ───────────────────────────────────────────────────────
class GeminiTranscriber:
    """Envía un audio a Gemini y devuelve su texto (y sus tiempos, si el modelo los da)."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = MODEL,
        language: str = LANGUAGE,
        mode: str = MODE,
        vocabulary: list[str] | None = None,
        fallback_model: str | None = FALLBACK_MODEL,
        exhausted: set[str] | None = None,
        on_exhausted: Callable[[str, float], None] | None = None,
        client=None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if client is None:
            if not api_key:
                raise GeminiAuthError(
                    "Falta tu clave de Gemini. Agrégala en Ajustes → Asistente IA y vuelve a intentar."
                )
            from google import genai

            options = {"api_version": "v1beta", "timeout": REQUEST_TIMEOUT_MS}
            client = genai.Client(api_key=api_key, http_options=options)
        self.client = client
        self.language = language
        self.mode = mode
        self.vocabulary = [v for v in (vocabulary or []) if v][:100]
        self.word_times = True
        if fallback_model is None:
            fallbacks: tuple[str, ...] = ()
        elif fallback_model == FALLBACK_MODEL and model == MODEL:
            fallbacks = FALLBACK_MODELS
        else:
            fallbacks = (fallback_model,)
        self.models = list(dict.fromkeys((model, *fallbacks)))
        self.exhausted = set(exhausted or ())
        self.on_exhausted = on_exhausted
        self._sleep = sleep
        self._clock = clock
        self._turns = _SHARED_TURNS if clock is time.monotonic else Turns()
        self.rate_waits = 0

    # Qué modelo toca ----------------------------------------------
    def ladder(self) -> list[str]:
        """Modelos con cuota, del mejor al peor; los saturados quedan para el final."""
        usable = [m for m in self.models if m not in self.exhausted]
        now = self._clock()
        return sorted(usable, key=lambda m: self._turns.resting(m, now))

    def max_seconds(self) -> float | None:
        """Audio que admite el próximo pedido, o None si no queda ningún modelo."""
        models = self.ladder()
        return MODEL_MAX_SECONDS.get(models[0], GENERIC_MAX_SECONDS) if models else None

    # Esperas ------------------------------------------------------
    def _wait(self, seconds: float, cancel) -> None:
        if cancel is not None and cancel.is_set():
            raise InterruptedError(PAUSED)
        if seconds <= 0:
            return
        if self._sleep is not None:
            self._sleep(seconds)
        elif (cancel or threading.Event()).wait(seconds):
            raise InterruptedError(PAUSED)

    def _take_turn(self, model: str, tokens: float, log: Log, cancel) -> None:
        self._wait(0, cancel)
        remaining = self._turns.wait_seconds(model, tokens, self._clock())
        if remaining > 1:
            report(log, STAGE_TRANSCRIBE, None, f"Esperando el turno de Gemini ({remaining:.0f} s)…")
            self._wait(remaining, cancel)
        self._turns.note(model, tokens, self._clock())

    @staticmethod
    def _run(action: Callable, cancel):
        """Pedido de red que se abandona en cuanto se pulsa Pausar."""
        if cancel is None:
            return action()
        return background.call(action, cancel=cancel, cancelled=PAUSED)

    # Pedidos ------------------------------------------------------
    def _request(self, model: str, uploaded, seconds: float | None, vocabulary: list[str]):
        from google.genai import types

        minutes = (seconds or MODEL_MAX_SECONDS.get(model, GENERIC_MAX_SECONDS)) / 60
        limit = max(4096, int(minutes * OUTPUT_TOKENS_PER_MINUTE))
        limit = min(limit, MODEL_OUTPUT_LIMITS.get(model, limit))
        contents = [uploaded]
        if "transcribe" in model:
            options: dict = {"mode": getattr(types.AudioTranscriptionConfigMode, self.mode)}
            if self.language:
                options["language_codes"] = [self.language]
            if vocabulary:
                options["custom_vocabulary"] = vocabulary
            if model == MODEL and self.word_times:
                options["word_timestamp"] = True
            config = types.GenerateContentConfig(
                max_output_tokens=limit,
                audio_transcription_config=types.AudioTranscriptionConfig(**options),
            )
        else:
            prompt = GENERIC_PROMPT
            if vocabulary:
                prompt += " Términos que pueden aparecer: " + ", ".join(vocabulary[:60]) + "."
            contents.append(prompt)
            # Flash-Lite acepta MINIMAL; los Flash más nuevos lo rechazan (400) y piden LOW.
            level = "minimal" if "lite" in model else "low"
            config = types.GenerateContentConfig(
                max_output_tokens=limit, thinking_config=types.ThinkingConfig(thinking_level=level)
            )
        return self.client.models.generate_content(model=model, contents=contents, config=config)

    def _call(
        self, model: str, uploaded, log: Log, cancel, seconds: float | None, vocabulary: list[str]
    ) -> tuple[object, int]:
        """Un pedido con reintentos. Devuelve (respuesta, intentos)."""
        tokens = (seconds or 0) * TOKENS_PER_SECOND
        attempts = failures = limited = 0
        while True:
            self._take_turn(model, tokens, log, cancel)
            attempts += 1
            try:
                return self._run(
                    lambda: self._request(model, uploaded, seconds, vocabulary), cancel
                ), attempts
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 — se clasifica abajo
                info = classify_error(exc)
                if info.kind == "rate_day":
                    raise GeminiDailyQuota(info.message, info.retry_after) from exc
                if info.kind == "rate_minute":
                    limited += 1
                    self.rate_waits += 1
                    if limited > MAX_RATE_RETRIES:
                        raise GeminiUnavailable(
                            "Gemini sigue limitando los pedidos por minuto. La clase queda pendiente."
                        ) from exc
                    delay = (info.retry_after or 30.0) + 2.0
                    log(f"[i] Límite por minuto de Gemini: se espera {delay:.0f} s y se sigue.")
                    self._wait(delay, cancel)
                elif info.kind in ("auth", "denied"):
                    message = AUTH_MESSAGE if info.kind == "auth" else DENIED_MESSAGE
                    raise GeminiAuthError(message) from exc
                elif info.kind == "missing":
                    raise GeminiUnavailable(
                        f"{model_name(model)} no está disponible para tu clave."
                    ) from exc
                elif info.kind in ("overloaded", "network"):
                    failures += 1
                    self._turns.refund(model)  # un pedido fallido no gasta tokens
                    self._retry_later(failures, info.kind == "network", exc, log, cancel)
                elif self.word_times and "timestamp" in info.message.lower():
                    # Si Google dejara de admitir tiempos por palabra, la clase sigue sin ellos.
                    self.word_times = False
                else:
                    raise RuntimeError(
                        "Gemini rechazó el pedido: " + redact(str(exc))[:300]
                    ) from exc

    def _retry_later(self, failures: int, offline: bool, exc: Exception, log: Log, cancel) -> None:
        """Espera antes de otro intento, o se rinde si ya hubo demasiados."""
        if failures > len(RETRY_SECONDS):
            raise GeminiUnavailable(
                (
                    "No hay conexión con Google. "
                    if offline
                    else "Gemini no está respondiendo (alta demanda). "
                )
                + "La clase queda pendiente; lo ya transcrito se conserva.",
                offline=offline,
            ) from exc
        delay = RETRY_SECONDS[failures - 1]
        reason = "Sin conexión con Google" if offline else "Gemini está ocupado"
        log(f"[i] {reason}; nuevo intento en {delay:.0f} s.")
        self._wait(delay, cancel)

    def _upload(self, audio: Path, log: Log, cancel):
        """Sube el audio y espera a que Google lo deje listo para usar."""
        failures = 0
        while True:
            self._wait(0, cancel)
            try:
                uploaded = self._run(
                    lambda: self.client.files.upload(
                        file=str(audio), config={"mime_type": "audio/mp4"}
                    ),
                    cancel,
                )
                break
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 — se clasifica abajo
                info = classify_error(exc)
                if info.kind in ("auth", "denied", "missing"):
                    message = DENIED_MESSAGE if info.kind == "denied" else AUTH_MESSAGE
                    raise GeminiAuthError(message) from exc
                if info.kind not in ("rate_minute", "rate_day", "overloaded", "network"):
                    raise RuntimeError("Google rechazó el audio: " + redact(str(exc))[:300]) from exc
                failures += 1
                self._retry_later(failures, info.kind == "network", exc, log, cancel)
        waited = 0
        while _state(uploaded) == "PROCESSING":
            if waited > PROCESSING_SECONDS:
                self._delete(uploaded)
                raise GeminiUnavailable("Google no terminó de recibir el audio.")
            self._wait(2, cancel)
            waited += 2
            try:
                uploaded = self.client.files.get(name=uploaded.name)
            except Exception:  # noqa: BLE001, S112 — un fallo al consultar cuenta como otra espera
                continue
        if _state(uploaded) == "FAILED":
            self._delete(uploaded)
            raise GeminiUnavailable("Google no pudo procesar el archivo de audio.")
        return uploaded

    def _delete(self, uploaded) -> None:
        def run() -> None:
            try:
                self.client.files.delete(name=uploaded.name)
            except Exception:  # noqa: BLE001, S110 — Google lo borra solo a las 48 h
                pass

        if self._sleep is not None:  # pruebas: sin hilos
            run()
        else:
            threading.Thread(target=run, name="borrar-audio", daemon=True).start()

    # Respuesta ----------------------------------------------------
    def _answer(self, model: str, uploaded, log: Log, cancel, seconds: float | None) -> ChunkResult:
        response, attempts = self._call(model, uploaded, log, cancel, seconds, self.vocabulary)
        text, finish, words = _read(response, generic="transcribe" not in model)
        if "transcribe" in model and self.vocabulary:
            cleaned, echoed = strip_vocabulary_echo(text, self.vocabulary)
            if echoed:
                log(
                    "[i] Gemini repitió el vocabulario sobre el silencio inicial; "
                    "se reintenta este tramo sin vocabulario para no perder frases."
                )
                words = words and (words[len(words) - len(cleaned.split()) :] or None)
                text = cleaned
                try:
                    again, more = self._call(model, uploaded, log, cancel, seconds, [])
                    attempts += more
                    second = _read(again, generic=False)
                    if second[0].strip() or not cleaned:
                        response, (text, finish, words) = again, second
                except (GeminiDailyQuota, GeminiUnavailable):
                    pass  # queda la primera respuesta, ya sin el vocabulario
        if words:
            loops = find_loops([w.text for w in words])
            looped = loop_needs_retry(len(words), loops)
            for a, b in reversed(loops):
                del words[a:b]
            text = timing.plain_text(words)
        else:
            looped = loop_needs_retry(len(text.split()), find_loops(text.split()))
            text = trim_loop(text)[0]
        usage = getattr(response, "usage_metadata", None)
        return ChunkResult(
            text=text,
            finish=f"{finish} {LOOP_MARK}".strip() if looped else finish,
            input_tokens=int(getattr(usage, "prompt_token_count", 0) or 0),
            output_tokens=int(getattr(usage, "candidates_token_count", 0) or 0),
            attempts=attempts,
            model=model,
            words=words,
        )

    def _mark_exhausted(self, model: str, retry_after: float, log: Log) -> None:
        self.exhausted.add(model)
        if self.on_exhausted is not None:
            try:
                self.on_exhausted(model, retry_after)
            except Exception:  # noqa: BLE001, S110 — registrar no debe detener la clase
                pass
        following = self.ladder()
        if following:
            log(
                f"[i] Se agotó la cuota diaria gratuita de {model_name(model)}. "
                f"Se continúa con {model_name(following[0])}."
            )

    def transcribe(
        self, audio: Path, log: Log, cancel=None, seconds: float | None = None
    ) -> ChunkResult:
        """Texto de ``audio`` con el mejor modelo disponible.

        Lanza ``NeedsSplit`` si el modelo que toca no admite un audio tan largo,
        ``GeminiUnavailable`` si alguno sigue con cuota pero no responde y
        ``GeminiDailyQuota`` solo cuando se agotó la cuota de todos."""
        models = self.ladder()
        if not models:
            raise GeminiDailyQuota(QUOTA_MESSAGE)
        self._check_length(models[0], seconds)
        uploaded = self._upload(audio, log, cancel)
        unavailable: GeminiUnavailable | None = None
        try:
            for position, model in enumerate(models):
                self._check_length(model, seconds)
                try:
                    return self._answer(model, uploaded, log, cancel, seconds)
                except GeminiDailyQuota as exc:
                    self._mark_exhausted(model, exc.retry_after, log)
                except GeminiUnavailable as exc:
                    if exc.offline:
                        raise
                    unavailable = exc
                    self._turns.rest(model, self._clock())
                    if position + 1 < len(models):
                        log(
                            f"[i] {model_name(model)} no responde; durante unos minutos se usa "
                            f"{model_name(models[position + 1])}."
                        )
        finally:
            self._delete(uploaded)
        raise unavailable or GeminiDailyQuota(QUOTA_MESSAGE)

    @staticmethod
    def _check_length(model: str, seconds: float | None) -> None:
        limit = MODEL_MAX_SECONDS.get(model, GENERIC_MAX_SECONDS)
        if seconds is not None and seconds > limit:
            raise NeedsSplit(
                f"El tramo ({seconds:.0f} s) supera el máximo de {limit:.0f} s para {model_name(model)}."
            )


def _state(uploaded) -> str:
    return getattr(getattr(uploaded, "state", None), "name", "") or ""


def _read(response, generic: bool) -> tuple[str, str, list[timing.Word] | None]:
    """(texto, motivo de cierre, palabras con su tiempo o None)."""
    transcriptions, plain = [], []
    finish = ""
    for candidate in getattr(response, "candidates", None) or []:
        finish = finish or str(getattr(candidate, "finish_reason", "") or "")
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            transcription = getattr(part, "audio_transcription", None)
            if transcription is not None and getattr(transcription, "text", None):
                transcriptions.append(transcription)
                plain.append(transcription.text)
            elif getattr(part, "text", None) and not getattr(part, "thought", False):
                plain.append(part.text)
    words = timing.read_words(transcriptions) if len(transcriptions) == len(plain) else None
    if words is not None:
        return timing.plain_text(words), finish, words
    text = "\n".join(p.strip() for p in plain if p.strip())
    return (clean_generic_output(text) if generic else text), finish, None
