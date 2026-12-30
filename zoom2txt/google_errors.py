"""Qué significa cada error de la API de Gemini, para toda la app."""

from __future__ import annotations

import errno
import json
import re
import socket
import ssl
from dataclasses import dataclass


@dataclass
class ErrorInfo:
    """``kind``: rate_minute, rate_day, auth, denied, missing, overloaded, network,
    bad_request, blocked u other.

    ``retry_after`` son los segundos que pidió Google, o 0 si no dijo nada."""

    kind: str
    retry_after: float = 0.0
    message: str = ""


def _message(exc: BaseException) -> str:
    details = getattr(exc, "details", None)
    try:
        extra = json.dumps(details) if details else ""
    except (TypeError, ValueError):
        extra = str(details)
    return f"{exc} {extra}".strip()


def _status(exc: BaseException, text: str) -> int:
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    # Sin código propio, solo vale un número suelto donde Google lo escribe.
    match = re.match(r"\D{0,12}\b([45]\d\d)\b", text) or re.search(
        r"['\"]?code['\"]?\s*:\s*([45]\d\d)\b", text
    )
    return int(match.group(1)) if match else 0


def _retry_seconds(text: str) -> float:
    match = re.search(r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s", text) or re.search(
        r"retry\s*(?:in|after|:|=)\s*(\d+(?:\.\d+)?)\s*s", text, re.I
    )
    return float(match.group(1)) if match else 0.0


# Red caída o sin ruta: Windows las entrega como OSError con su número propio (100xx).
_NO_ROUTE = {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, 10050, 10051, 10064, 10065}


def _is_network(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionError | TimeoutError | socket.gaierror | ssl.SSLError):
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status >= 500  # el servidor contestó: solo una caída suya es pasajera
    names = " ".join(f"{cls.__module__}.{cls.__name__}" for cls in type(exc).__mro__)
    if re.search(r"httpx|httpcore|urllib3|requests\.|Timeout|Connect|Transport", names):
        return True
    # Disco lleno, archivo en uso o inexistente también son OSError, pero no son la red.
    return isinstance(exc, OSError) and exc.errno in _NO_ROUTE


def is_network_error(exc: BaseException | None) -> bool:
    """¿El fallo, o lo que lo causó, fue la conexión?"""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if _is_network(exc):
            return True
        seen.add(id(exc))
        exc = exc.__cause__
    return False


def classify_error(exc: BaseException) -> ErrorInfo:
    """Traduce cualquier excepción del SDK en una categoría accionable."""
    text = _message(exc)
    code = _status(exc, text)
    retry = _retry_seconds(text)

    def says(pattern: str) -> bool:
        return bool(re.search(pattern, text, re.I))

    if code == 429 or (code == 0 and says(r"resource_exhausted|\bquota\b")):
        # «limit: 0» es un modelo que esta clave no tiene en el plan gratuito.
        daily = says(r"per[ _]?day|\bdaily\b|\blimit['\"]?\s*:\s*0\b")
        return ErrorInfo("rate_day" if daily else "rate_minute", retry, text)
    if code == 401 or says(r"api[_ ]?key(?!s\b)|unauthenticated"):
        if code in (0, 400, 401, 403):
            return ErrorInfo("auth", 0, text)
    if says(
        r"has not been used in project|SERVICE_DISABLED|project has been denied"
        r"|location is not supported"
    ):
        return ErrorInfo("denied", 0, text)  # afecta a toda la clave, no a un modelo
    if code in (403, 404) or (
        code in (0, 400) and says(r"not[_ ]found|permission_denied|not supported for generatecontent")
    ):
        return ErrorInfo("missing", 0, text)
    if code >= 500 or (
        code == 0 and says(r"\bunavailable\b|overloaded|high demand|deadline_exceeded")
    ):
        return ErrorInfo("overloaded", retry, text)
    if code == 0 and (
        _is_network(exc) or says(r"connection|timed out|timeout|getaddrinfo|\bssl\b|\bdns\b")
    ):
        return ErrorInfo("network", retry, text)
    if says(r"\bsafety\b|\bblocked\b|prohibited"):
        return ErrorInfo("blocked", 0, text)
    if code or says(r"invalid_argument|failed_precondition"):
        return ErrorInfo("bad_request", 0, text)
    return ErrorInfo("other", 0, text)
