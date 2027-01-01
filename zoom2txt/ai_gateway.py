"""Puerta única hacia Gemini: pide texto o JSON, cambia de modelo si uno falla y explica los
errores en lenguaje claro.

Todo lo que habla con la API para el asistente pasa por aquí, de modo que el resto de la app no
conoce el SDK y las pruebas pueden sustituir ``google.genai.Client``."""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from zoom2txt import background
from zoom2txt.ai_models import AUTO_MODEL, ModelRouter, model_label, short_wait
from zoom2txt.google_errors import classify_error
from zoom2txt.security import redact

REQUEST_TIMEOUT_MS = 300_000
PROBE_TIMEOUT_MS = 30_000
MISSING_KEY = "Falta tu clave de Gemini. Agrégala en Ajustes → Cuentas."
_AUTH_MESSAGE = (
    "La clave API no es válida o fue revocada. Copia la clave completa desde "
    "Google AI Studio (aistudio.google.com/apikey) y pégala en Ajustes → Cuentas."
)
_DENIED_MESSAGE = (
    "Google no permite usar la API de Gemini con el proyecto de esta clave. Crea una clave nueva "
    "en Google AI Studio (aistudio.google.com/apikey) y pégala en Ajustes → Cuentas."
)
_TIMEOUT_MESSAGE = (
    "Se agotó el tiempo de espera al conectar con Google Gemini. "
    "Revisa tu conexión a Internet e inténtalo de nuevo."
)
_EMPTY_MESSAGE = (
    "Gemini no generó una respuesta para esta consulta, casi siempre por sus filtros de contenido. "
    "Reformula la pregunta o prueba con otras fuentes."
)


class AIError(RuntimeError):
    """Error de IA ya redactado para mostrarse al estudiante."""


class AIAuthError(AIError):
    pass


class AIUnavailableError(AIError):
    pass


class RateLimitExceededError(AIError):
    """Límite gratuito alcanzado en todos los modelos disponibles."""

    def __init__(self, message: str, retry_after: int = 30, daily: bool = False):
        super().__init__(message)
        self.retry_after = max(5, int(retry_after))
        self.daily = daily


@dataclass
class Generation:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    fallback_from: str = ""  # el modelo elegido, si no fue el que respondió
    truncated: bool = False  # Google la cortó por su longitud
    stopped: bool = False  # se canceló cuando ya había texto escrito


def _usage(response) -> tuple[int, int]:
    meta = getattr(response, "usage_metadata", None)
    counts = (getattr(meta, name, 0) for name in ("prompt_token_count", "candidates_token_count"))
    sent, received = (count if isinstance(count, int) else 0 for count in counts)
    return sent, received


def _truncated(response) -> bool:
    candidates = getattr(response, "candidates", None)
    reason = getattr(candidates[0], "finish_reason", "") if isinstance(candidates, list) and candidates else ""
    return "MAX_TOKENS" in str(getattr(reason, "name", reason))


def parse_json_payload(text: str):
    """Extrae el primer objeto o lista JSON de una respuesta del modelo, aunque
    venga envuelto en ``` o con texto alrededor."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I).strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    starts = [i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0]
    if not starts:
        raise ValueError("La respuesta no contiene JSON.")
    start = min(starts)
    end = cleaned.rfind("}" if cleaned[start] == "{" else "]")
    if end <= start:
        raise ValueError("La respuesta JSON está incompleta.")
    return json.loads(cleaned[start : end + 1])


class GeminiGateway:
    def __init__(self, key_getter: Callable[[], str], router: ModelRouter):
        self._key_getter = key_getter
        self.router = router

    def api_key(self) -> str:
        return (self._key_getter() or "").strip()

    def client(self, timeout_ms: int = REQUEST_TIMEOUT_MS):
        key = self.api_key()
        if not key:
            raise AIAuthError(MISSING_KEY)
        from google import genai

        return genai.Client(api_key=key, http_options={"timeout": timeout_ms})

    # ── Pedir texto ───────────────────────────────────────────────
    def generate(
        self,
        *,
        system: str,
        contents,
        preferred: str | None = None,
        task: str = "chat",
        temperature: float = 0.2,
        on_chunk: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        cancel: threading.Event | None = None,
        json_schema: dict | None = None,
        timeout: float | None = None,
    ) -> Generation:
        """Lo que responde el primer modelo de la cadena que pueda.

        Con ``on_chunk`` el texto se entrega a medida que llega; ``on_reset`` avisa que lo entregado
        ya no vale porque sigue otro modelo. Si se activa ``cancel``, devuelve lo que ya se había
        entregado o lanza ``InterruptedError``. ``timeout`` son los segundos para todo, con sus
        cambios de modelo."""
        from google.genai import types

        client = self.client()
        chosen = preferred if preferred and preferred != AUTO_MODEL else ""
        deadline = None if timeout is None else time.monotonic() + timeout
        # Qué falló por el camino: decide el mensaje si ningún modelo responde.
        seen: set[str] = set()
        all_daily = True
        waits: list[int] = []

        for model in self.router.chain(preferred, task):
            schema = json_schema
            while True:
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    seen.add("timeout")
                    break
                options: dict = {"system_instruction": system, "temperature": temperature}
                if json_schema is not None:
                    options |= {"response_mime_type": "application/json", "response_json_schema": schema}
                if left is not None:
                    options["http_options"] = {"timeout": max(1, int(left * 1000 + 1e-6))}
                request = _Request(client, model, contents, types.GenerateContentConfig(**options))
                try:
                    text, response = request.run(on_chunk, left, cancel)
                except InterruptedError:
                    written = "".join(request.pieces).strip()
                    if not written:
                        raise
                    return Generation(written, model, stopped=True)
                except Exception as exc:  # noqa: BLE001 — se clasifica y se decide
                    info = classify_error(exc)
                    if request.pieces and on_reset is not None:
                        on_reset()
                    if info.kind in ("auth", "denied"):
                        message = _AUTH_MESSAGE if info.kind == "auth" else _DENIED_MESSAGE
                        raise AIAuthError(message) from exc
                    if info.kind == "bad_request" and schema is not None:
                        schema = None  # algunos modelos no admiten el esquema: JSON sin él
                        continue
                    kind = "timeout" if _is_timeout(exc) else info.kind
                    if kind != "timeout":  # una red lenta no es culpa del modelo
                        self.router.note_error(model, info)
                    if kind in ("rate_minute", "rate_day"):
                        all_daily = all_daily and kind == "rate_day"
                        if kind == "rate_minute":
                            waits.append(short_wait(info))
                        seen.add("rate")
                    elif kind in ("timeout", "overloaded", "network", "missing"):
                        seen.add(kind)
                    elif kind == "blocked":
                        raise AIError(_EMPTY_MESSAGE) from exc
                    else:
                        raise AIError("Error al consultar Gemini API: " + redact(exc)) from exc
                    break
                sent, received = _usage(response)
                self.router.note_success(model, sent, received)
                if text:
                    other = chosen if chosen != model else ""
                    return Generation(text, model, sent, received, other, _truncated(response))
                seen.add("empty")
                break
            if seen & {"timeout", "network"}:
                break  # sin conexión: probar otros modelos solo alarga la espera
        raise _failure(seen, all_daily, waits)

    def generate_json(self, *, json_schema: dict, temperature: float = 0.3, **request):
        """Como ``generate``, pero devuelve (objeto JSON, Generation)."""
        result = self.generate(json_schema=json_schema, temperature=temperature, **request)
        try:
            return parse_json_payload(result.text), result
        except ValueError as exc:
            raise AIError(
                "Google cortó la respuesta por su longitud. Pide menos o marca menos fuentes."
                if result.truncated
                else "El modelo devolvió un formato inesperado. Vuelve a intentarlo; "
                "si se repite, prueba con otro modelo."
            ) from exc

    # ── Clave y modelos ───────────────────────────────────────────
    def refresh_models(self, timeout: float | None = None) -> list[str]:
        """Consulta a Google qué modelos admite la clave (30 s como máximo)."""
        left = PROBE_TIMEOUT_MS / 1000 if timeout is None else timeout
        client = self.client(max(1, int(left * 1000 + 1e-6)))
        try:
            return background.call(lambda: self.router.refresh(client), timeout=left)
        except Exception as exc:  # noqa: BLE001
            kind = classify_error(exc).kind
            if kind in ("auth", "denied"):
                raise AIAuthError(_AUTH_MESSAGE if kind == "auth" else _DENIED_MESSAGE) from exc
            if _is_timeout(exc):
                raise AIUnavailableError(_TIMEOUT_MESSAGE) from exc
            raise AIError("No se pudo consultar la lista de modelos: " + redact(exc)) from exc

    def test_connection(self, preferred: str | None = None) -> tuple[bool, str]:
        """Comprueba la clave con un pedido mínimo y actualiza la lista de modelos, todo en 30
        segundos como máximo."""
        deadline = time.monotonic() + PROBE_TIMEOUT_MS / 1000
        try:
            try:
                found = self.refresh_models(PROBE_TIMEOUT_MS / 1000)
            except AIAuthError:
                raise
            except AIError:
                found = []
            result = self.generate(
                system="Responde únicamente con la palabra OK.",
                contents="OK",
                preferred=preferred,
                temperature=0.0,
                timeout=deadline - time.monotonic(),
            )
        except RateLimitExceededError:
            return True, (
                "La clave es válida, pero la cuota gratuita está agotada por ahora. "
                "Podrás consultar cuando se renueve."
            )
        except AIError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001
            return False, "No se pudo conectar con Gemini API: " + redact(exc)
        extra = f" · {len(found)} modelos detectados en tu cuenta" if found else ""
        return True, f"Conexión verificada con {model_label(result.model)}{extra}."


class _Request:
    """Un pedido a un modelo. Se espera desde otro hilo para poder dejarlo al instante."""

    def __init__(self, client, model: str, contents, config):
        self._models = client.models
        self._options = {"model": model, "contents": contents, "config": config}
        self._abandoned = threading.Event()
        self.pieces: list[str] = []  # lo entregado con ``on_chunk``

    def run(
        self,
        on_chunk: Callable[[str], None] | None,
        timeout: float | None,
        cancel: threading.Event | None,
    ) -> tuple[str, object]:
        """(texto, última respuesta de Google)."""
        action = self._whole if on_chunk is None else lambda: self._stream(on_chunk)
        try:
            return background.call(
                action, timeout=timeout, cancel=cancel, cancelled="Consulta cancelada."
            )
        finally:
            self._abandoned.set()

    def _whole(self) -> tuple[str, object]:
        response = self._models.generate_content(**self._options)
        return (response.text or "").strip(), response

    def _stream(self, on_chunk: Callable[[str], None]) -> tuple[str, object]:
        last = None
        for part in self._models.generate_content_stream(**self._options):
            if self._abandoned.is_set():
                break  # ya nadie espera esta respuesta
            last = part
            if part.text:
                self.pieces.append(part.text)
                on_chunk(part.text)
        return "".join(self.pieces).strip(), last


def _is_timeout(exc: BaseException) -> bool:
    return any("timeout" in cls.__name__.lower() for cls in type(exc).__mro__)


def _failure(seen: set[str], all_daily: bool, waits: list[int]) -> AIError:
    """El error que explica por qué no respondió ningún modelo."""
    if "rate" in seen:
        if all_daily and seen == {"rate"}:
            return RateLimitExceededError(
                "Se agotó la cuota gratuita diaria de los modelos disponibles (429 RESOURCE_EXHAUSTED). "
                "Google la renueva a medianoche del Pacífico; tu pregunta sigue escrita.",
                retry_after=3600,
                daily=True,
            )
        seconds = min(waits, default=30)
        return RateLimitExceededError(
            "Se alcanzó el límite gratuito por minuto (429 RESOURCE_EXHAUSTED) en los modelos "
            f"disponibles. Espera {seconds} segundos e inténtalo de nuevo; tu pregunta sigue escrita.",
            retry_after=seconds,
        )
    if "timeout" in seen:
        return AIUnavailableError(_TIMEOUT_MESSAGE)
    if "overloaded" in seen:
        return AIUnavailableError(
            "Los servidores de Google Gemini están experimentando una alta demanda temporal "
            "(503 UNAVAILABLE). Intenta enviar tu pregunta nuevamente en unos momentos."
        )
    if "network" in seen:
        return AIUnavailableError(
            "No se pudo conectar con Google. Revisa tu conexión a Internet e inténtalo de nuevo."
        )
    if "empty" in seen:
        return AIError(_EMPTY_MESSAGE)
    return AIUnavailableError(
        "Ningún modelo de Gemini está disponible para tu clave en este momento. Elige otro en el "
        "asistente o inténtalo más tarde."
    )
