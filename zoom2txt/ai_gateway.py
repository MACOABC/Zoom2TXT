"""Puerta única hacia Gemini: generación (normal, en streaming y JSON),
embeddings, rotación automática de modelos y errores en lenguaje claro.

Todo lo que habla con la API pasa por aquí, de modo que el resto de la app no
conoce el SDK y las pruebas pueden sustituir ``google.genai.Client``.
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import sys
import threading
import time
import types
from collections.abc import Callable
from dataclasses import dataclass

from zoom2txt.ai_models import AUTO_MODEL, ModelRouter, classify_error, model_label
from zoom2txt.security import redact

EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 768
EMBEDDING_BATCH = 48
REQUEST_TIMEOUT_MS = 300_000
PROBE_TIMEOUT_MS = 30_000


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
    fallback_from: str = ""
    finish_reason: str = ""


def _usage(response) -> tuple[int, int]:
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return 0, 0
    try:
        return int(getattr(meta, "prompt_token_count", 0) or 0), int(
            getattr(meta, "candidates_token_count", 0) or 0
        )
    except (TypeError, ValueError):
        return 0, 0


def _finish_reason(response) -> str:
    try:
        candidates = getattr(response, "candidates", None) or []
        reason = getattr(candidates[0], "finish_reason", "") if candidates else ""
        return str(getattr(reason, "name", reason) or "")
    except (TypeError, IndexError, AttributeError):
        return ""


def parse_json_payload(text: str):
    """Extrae el primer objeto o lista JSON de una respuesta del modelo, aunque
    venga envuelto en ``` o con texto alrededor."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I).strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    starts = [i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0]
    if not starts:
        raise ValueError("La respuesta no contiene JSON.")
    start = min(starts)
    closer = "}" if cleaned[start] == "{" else "]"
    end = cleaned.rfind(closer)
    if end <= start:
        raise ValueError("La respuesta JSON está incompleta.")
    return json.loads(cleaned[start : end + 1])


class GeminiGateway:
    def __init__(self, key_getter: Callable[[], str], router: ModelRouter):
        self._key_getter = key_getter
        self.router = router
        self._probe_state = threading.local()

    # ── Infraestructura ───────────────────────────────────────────
    def api_key(self) -> str:
        return (self._key_getter() or "").strip()

    def has_key(self) -> bool:
        return bool(self.api_key())

    def client(self, timeout_ms: int = REQUEST_TIMEOUT_MS):
        key = self.api_key()
        if not key:
            raise AIAuthError(
                "Configura tu GEMINI_API_KEY gratuita de Google AI Studio "
                "(aistudio.google.com/apikey) para usar el asistente."
            )
        from google import genai

        return genai.Client(api_key=key, http_options={"timeout": int(timeout_ms)})

    def _active_probe_deadline(self) -> float | None:
        state = getattr(self, "_probe_state", None)
        return getattr(state, "deadline", None) if state is not None else None

    @contextlib.contextmanager
    def _probe_deadline_scope(self, deadline: float):
        state = getattr(self, "_probe_state", None)
        if state is None:
            state = threading.local()
            self._probe_state = state
        previous = getattr(state, "deadline", None)
        state.deadline = deadline
        try:
            yield
        finally:
            state.deadline = previous

    def refresh_models(self) -> list[str]:
        deadline = self._active_probe_deadline()
        if deadline is None:
            deadline = time.monotonic() + PROBE_TIMEOUT_MS / 1000
        return self._refresh_models(deadline=deadline)

    def _refresh_models(self, *, deadline: float) -> list[str]:
        remaining_ms = _remaining_ms(deadline, PROBE_TIMEOUT_MS)
        if remaining_ms <= 0:
            raise AIUnavailableError(_TIMEOUT_MESSAGE)
        refresh_client: _DeadlineRefreshClient | None = None
        try:
            with _deadline_bound_client(
                self.client(remaining_ms), deadline, PROBE_TIMEOUT_MS
            ) as client:
                refresh_client = _DeadlineRefreshClient(client, deadline, PROBE_TIMEOUT_MS)
                found = self.router.refresh(refresh_client)
            if not refresh_client.models.network_done and _deadline_exceeded(deadline):
                raise AIUnavailableError(_TIMEOUT_MESSAGE)
            return found
        except AIError:
            raise
        except Exception as exc:  # noqa: BLE001
            info = classify_error(exc)
            if info.kind == "auth":
                raise AIAuthError(_AUTH_MESSAGE) from exc
            network_done = refresh_client is not None and refresh_client.models.network_done
            if _is_timeout_error(exc) or (
                not network_done and _remaining_ms(deadline, PROBE_TIMEOUT_MS) <= 0
            ):
                raise AIUnavailableError(_TIMEOUT_MESSAGE) from exc
            raise AIError("No se pudo consultar la lista de modelos: " + redact(exc)) from exc

    # ── Generación ────────────────────────────────────────────────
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
        want_json: bool = False,
        max_output_tokens: int | None = None,
    ) -> Generation:
        """Genera texto probando la cadena de modelos hasta que uno responde."""
        return self._generate(
            system=system,
            contents=contents,
            preferred=preferred,
            task=task,
            temperature=temperature,
            on_chunk=on_chunk,
            on_reset=on_reset,
            cancel=cancel,
            json_schema=json_schema,
            want_json=want_json,
            max_output_tokens=max_output_tokens,
        )

    def _generate(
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
        want_json: bool = False,
        max_output_tokens: int | None = None,
        timeout_ms: int = REQUEST_TIMEOUT_MS,
        deadline: float | None = None,
    ) -> Generation:
        if deadline is not None:
            if _remaining_ms(deadline, timeout_ms) <= 0:
                raise AIUnavailableError(_TIMEOUT_MESSAGE)
            base_client = None
        else:
            base_client = self.client(timeout_ms)
        from google.genai import types

        chain = self.router.chain(preferred, task)
        chosen = preferred if preferred and preferred != AUTO_MODEL else ""
        saw_rate = saw_overload = saw_network = saw_timeout = False
        all_daily = True
        retry_after = 0
        last_error: BaseException | None = None

        for model in chain:
            if deadline is not None and _remaining_ms(deadline, timeout_ms) <= 0:
                saw_timeout = True
                break
            use_schema = json_schema is not None
            for _attempt in range(2):
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Consulta cancelada.")
                config_args = {"system_instruction": system, "temperature": temperature}
                if max_output_tokens:
                    config_args["max_output_tokens"] = int(max_output_tokens)
                if want_json or json_schema is not None:
                    config_args["response_mime_type"] = "application/json"
                    if use_schema:
                        config_args["response_json_schema"] = json_schema
                if deadline is not None:
                    remaining_ms = _remaining_ms(deadline, timeout_ms)
                    if remaining_ms <= 0:
                        saw_timeout = True
                        break
                    config_args["http_options"] = {"timeout": remaining_ms}
                    config = types.GenerateContentConfig(**config_args)
                    client_ctx = _deadline_bound_client(
                        self.client(remaining_ms), deadline, timeout_ms
                    )
                else:
                    config = types.GenerateContentConfig(**config_args)
                    client_ctx = contextlib.nullcontext(base_client)
                emitted = False
                try:
                    with client_ctx as client:
                        if on_chunk is not None:
                            pieces: list[str] = []
                            last = None
                            for part in client.models.generate_content_stream(
                                model=model, contents=contents, config=config
                            ):
                                if cancel is not None and cancel.is_set():
                                    raise InterruptedError("Consulta cancelada.")
                                if deadline is not None and _deadline_exceeded(deadline):
                                    raise TimeoutError("Request timed out")
                                last = part
                                piece = getattr(part, "text", "") or ""
                                if piece:
                                    pieces.append(piece)
                                    emitted = True
                                    on_chunk(piece)
                            text = "".join(pieces).strip()
                            tokens_in, tokens_out = _usage(last)
                            reason = _finish_reason(last)
                        else:
                            response = client.models.generate_content(
                                model=model, contents=contents, config=config
                            )
                            text = (getattr(response, "text", "") or "").strip()
                            tokens_in, tokens_out = _usage(response)
                            reason = _finish_reason(response)
                except InterruptedError:
                    raise
                except Exception as exc:  # noqa: BLE001 — se clasifica y se decide
                    last_error = exc
                    info = classify_error(exc)
                    if emitted and on_reset is not None:
                        on_reset()
                    if info.kind == "auth":
                        raise AIAuthError(_AUTH_MESSAGE) from exc
                    budget_expired = (
                        deadline is not None and _remaining_ms(deadline, timeout_ms) <= 0
                    )
                    over_deadline = deadline is not None and _deadline_exceeded(deadline)
                    timed_out = _is_timeout_error(exc)
                    if info.kind in ("rate_minute", "rate_day"):
                        self.router.note_error(model, info)
                        saw_rate = True
                        all_daily = all_daily and info.kind == "rate_day"
                        if info.kind == "rate_minute":
                            retry_after = (
                                info.retry_after
                                if not retry_after
                                else min(retry_after, info.retry_after)
                            )
                        if over_deadline:
                            saw_timeout = True
                        break
                    if over_deadline:
                        saw_timeout = True
                        break
                    if info.kind == "bad_request" and use_schema and not budget_expired:
                        # Algunos modelos no admiten el esquema: se pide JSON sin él.
                        use_schema = False
                        continue
                    if not (budget_expired and timed_out):
                        self.router.note_error(model, info)
                    if info.kind == "overloaded":
                        saw_overload = True
                    elif timed_out:
                        saw_timeout = True
                    elif info.kind == "network":
                        saw_network = True
                    elif info.kind in ("bad_request", "blocked", "other"):
                        if budget_expired and info.kind == "other":
                            saw_timeout = True
                            break
                        raise AIError(_friendly(info.kind, exc)) from exc
                    if budget_expired:
                        saw_timeout = True
                    break  # siguiente modelo de la cadena
                if deadline is not None and _deadline_exceeded(deadline):
                    if emitted and on_reset is not None:
                        on_reset()
                    saw_timeout = True
                    break
                self.router.note_success(model, tokens_in, tokens_out)
                return Generation(
                    text=text,
                    model=model,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    fallback_from=chosen if chosen and chosen != model else "",
                    finish_reason=reason,
                )

        if saw_rate:
            daily = all_daily and not saw_overload and not saw_network and not saw_timeout
            if daily:
                raise RateLimitExceededError(
                    "Se agotó la cuota gratuita diaria de los modelos disponibles (429 RESOURCE_EXHAUSTED). "
                    "Google la renueva a medianoche del Pacífico; tu pregunta sigue escrita.",
                    retry_after=3600,
                    daily=True,
                )
            seconds = retry_after or 30
            raise RateLimitExceededError(
                "Se alcanzó el límite gratuito por minuto (429 RESOURCE_EXHAUSTED) en los modelos "
                f"disponibles. Espera {seconds} segundos e inténtalo de nuevo; tu pregunta sigue escrita.",
                retry_after=seconds,
            )
        if saw_timeout:
            raise AIUnavailableError(_TIMEOUT_MESSAGE)
        if saw_overload:
            raise AIUnavailableError(
                "Los servidores de Google Gemini están experimentando una alta demanda temporal "
                "(503 UNAVAILABLE). Intenta enviar tu pregunta nuevamente en unos momentos."
            )
        if saw_network:
            raise AIUnavailableError(
                "No se pudo conectar con Google. Revisa tu conexión a Internet e inténtalo de nuevo."
            )
        raise AIError("Error al consultar Gemini API: " + redact(last_error or "sin respuesta"))

    def generate_json(self, **kwargs):
        """Como ``generate`` pero devuelve (objeto JSON, Generation)."""
        kwargs.setdefault("want_json", True)
        kwargs.setdefault("temperature", 0.3)
        result = self.generate(**kwargs)
        try:
            return parse_json_payload(result.text), result
        except ValueError as exc:
            raise AIError(
                "El modelo devolvió un formato inesperado. Vuelve a intentarlo; "
                "si se repite, prueba con otro modelo."
            ) from exc

    # ── Embeddings ────────────────────────────────────────────────
    def embed(self, texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list:
        """Vectores float32 (768 d) para cada texto. Lanza si la API falla."""
        import numpy as np
        from google.genai import types

        client = self.client()
        vectors = []
        for start in range(0, len(texts), EMBEDDING_BATCH):
            batch = texts[start : start + EMBEDDING_BATCH]
            response = client.models.embed_content(
                model=EMBEDDING_MODEL,
                contents=batch if len(batch) > 1 else batch[0],
                config=types.EmbedContentConfig(
                    output_dimensionality=EMBEDDING_DIMENSIONS, task_type=task_type
                ),
            )
            embeddings = getattr(response, "embeddings", None) or []
            if len(embeddings) != len(batch):
                raise AIError("La API de embeddings devolvió una respuesta incompleta.")
            vectors.extend(np.asarray(e.values, dtype=np.float32) for e in embeddings)
        return vectors

    def test_connection(self, preferred: str | None = None) -> tuple[bool, str]:
        """Comprueba la clave con una solicitud mínima y refresca el catálogo."""
        deadline = time.monotonic() + PROBE_TIMEOUT_MS / 1000
        try:
            with self._probe_deadline_scope(deadline):
                try:
                    found = self.refresh_models()
                except AIAuthError:
                    raise
                except AIError:
                    if _remaining_ms(deadline, PROBE_TIMEOUT_MS) <= 0:
                        raise
                    found = []
            result = self._generate(
                system="Responde únicamente con la palabra OK.",
                contents="OK",
                preferred=preferred,
                temperature=0.0,
                max_output_tokens=16,
                timeout_ms=PROBE_TIMEOUT_MS,
                deadline=deadline,
            )
            extra = f" · {len(found)} modelos detectados en tu cuenta" if found else ""
            return True, f"Conexión verificada con {model_label(result.model)}{extra}."
        except RateLimitExceededError:
            return True, (
                "La clave es válida, pero la cuota gratuita está agotada por ahora. "
                "Podrás consultar cuando se renueve."
            )
        except AIAuthError as exc:
            return False, str(exc)
        except AIError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001
            return False, "No se pudo conectar con Gemini API: " + redact(exc)


def _remaining_seconds(deadline: float, cap_ms: int) -> float:
    return min(cap_ms / 1000.0, deadline - time.monotonic())


def _remaining_ms(deadline: float, cap_ms: int) -> int:
    remaining_s = _remaining_seconds(deadline, cap_ms)
    if remaining_s <= 0:
        return 0
    return min(int(cap_ms), int(remaining_s * 1000 + 1e-6))


def _deadline_exceeded(deadline: float) -> bool:
    return time.monotonic() > deadline


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return any("timeout" in cls.__name__.lower() for cls in type(exc).__mro__)


def _clamp_http_options_timeout(http_options, remaining_ms: int):
    limit = max(1, int(remaining_ms))
    if http_options is None:
        return {"timeout": limit}
    if isinstance(http_options, dict):
        updated = dict(http_options)
        existing = updated.get("timeout")
        if isinstance(existing, int | float) and existing > 0:
            updated["timeout"] = min(int(existing), limit)
        else:
            updated["timeout"] = limit
        return updated
    if hasattr(http_options, "model_copy"):
        existing = getattr(http_options, "timeout", None)
        new_timeout = (
            min(int(existing), limit)
            if isinstance(existing, int | float) and existing > 0
            else limit
        )
        return http_options.model_copy(update={"timeout": new_timeout})
    return {"timeout": limit}


def _resolve_httpcore_exc_class(cls_name: str, origin_obj: object = None):
    candidates: list[str] = []
    if origin_obj is not None:
        top = type(origin_obj).__module__.split(".", 1)[0]
        if top in ("httpcore2", "httpcore"):
            candidates.append(top)
    for mod_name in ("httpcore2", "httpcore"):
        if mod_name not in candidates:
            candidates.append(mod_name)
    for mod_name in candidates:
        mod = sys.modules.get(mod_name)
        cls = getattr(mod, cls_name, None) if mod is not None else None
        if isinstance(cls, type) and issubclass(cls, Exception):
            return cls
    return None


def _httpcore_timeout(phase: str, origin_obj: object = None) -> Exception:
    name_map = {
        "connect": "ConnectTimeout",
        "read": "ReadTimeout",
        "write": "WriteTimeout",
        "pool": "PoolTimeout",
    }
    cls = _resolve_httpcore_exc_class(name_map.get(phase, "TimeoutException"), origin_obj)
    if cls is not None:
        return cls("Request timed out")
    return TimeoutError("Request timed out")


def _httpcore_error(phase: str, origin_obj: object, exc: Exception) -> Exception:
    name_map = {
        "connect": "ConnectError",
        "read": "ReadError",
        "write": "WriteError",
    }
    cls = _resolve_httpcore_exc_class(name_map.get(phase, "NetworkError"), origin_obj)
    if cls is not None:
        return cls(exc)
    return exc


def _httpcore_sync_module(obj: object):
    top = type(obj).__module__.split(".", 1)[0]
    if top not in ("httpcore2", "httpcore"):
        return None
    return sys.modules.get(f"{top}._backends.sync")


def _is_stdlib_create_connection() -> bool:
    fn = getattr(socket, "create_connection", None)
    return (
        isinstance(fn, types.FunctionType)
        and getattr(fn, "__module__", None) == "socket"
        and getattr(fn, "__qualname__", None) == "create_connection"
    )


class _DeadlineNetworkStream:
    """Acota cada operación de red al presupuesto restante del plazo compartido."""

    def __init__(self, stream, deadline: float, cap_ms: int):
        self._stream = stream
        self._deadline = deadline
        self._cap_ms = cap_ms

    def _clamp(self, timeout: float | None, phase: str) -> float:
        remaining = _remaining_seconds(self._deadline, self._cap_ms)
        if remaining <= 0:
            raise _httpcore_timeout(phase, self._stream)
        if timeout is None:
            return remaining
        effective = min(float(timeout), remaining)
        if effective <= 0:
            raise _httpcore_timeout(phase, self._stream)
        return effective

    def _op_deadline(self, timeout: float | None, phase: str) -> float:
        now = time.monotonic()
        remaining = min(self._cap_ms / 1000.0, self._deadline - now)
        if remaining <= 0:
            raise _httpcore_timeout(phase, self._stream)
        if timeout is not None:
            limit = float(timeout)
            if limit <= 0:
                raise _httpcore_timeout(phase, self._stream)
            remaining = min(limit, remaining)
        return min(self._deadline, now + remaining)

    def _remaining_for_op(self, op_deadline: float, phase: str) -> float:
        now = time.monotonic()
        remaining = min(self._cap_ms / 1000.0, self._deadline - now, op_deadline - now)
        if remaining <= 0:
            raise _httpcore_timeout(phase, self._stream)
        return remaining

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        effective = self._clamp(timeout, "read")
        data = self._stream.read(max_bytes, timeout=effective)
        if _deadline_exceeded(self._deadline):
            raise _httpcore_timeout("read", self._stream)
        return data

    def _write_sync_socket(self, sock, buffer: bytes, timeout: float | None) -> None:
        op_deadline = self._op_deadline(timeout, "write")
        if not buffer:
            return
        view = memoryview(buffer)
        while view:
            step_timeout = self._remaining_for_op(op_deadline, "write")
            try:
                sock.settimeout(step_timeout)
                n = sock.send(view)
            except TimeoutError as exc:
                raise _httpcore_timeout("write", self._stream) from exc
            except OSError as exc:
                if _deadline_exceeded(self._deadline) or time.monotonic() >= op_deadline:
                    raise _httpcore_timeout("write", self._stream) from exc
                raise _httpcore_error("write", self._stream, exc) from exc
            if n <= 0:
                raise _httpcore_error(
                    "write", self._stream, OSError("Socket closed during write")
                )
            view = view[n:]
            if _deadline_exceeded(self._deadline) or time.monotonic() > op_deadline:
                raise _httpcore_timeout("write", self._stream)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        sync_mod = _httpcore_sync_module(self._stream)
        sync_stream_cls = getattr(sync_mod, "SyncStream", None) if sync_mod is not None else None
        sock = _own_attr(self._stream, "_sock")
        if (
            sync_stream_cls is not None
            and type(self._stream) is sync_stream_cls
            and sock is not None
        ):
            self._write_sync_socket(sock, buffer, timeout)
            return
        effective = self._clamp(timeout, "write")
        self._stream.write(buffer, timeout=effective)
        if _deadline_exceeded(self._deadline):
            raise _httpcore_timeout("write", self._stream)

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ):
        effective = self._clamp(timeout, "connect")
        wrapped = self._stream.start_tls(
            ssl_context,
            server_hostname=server_hostname,
            timeout=effective,
        )
        if _deadline_exceeded(self._deadline):
            with contextlib.suppress(Exception):
                wrapped.close()
            raise _httpcore_timeout("connect", self._stream)
        return _wrap_network_stream(wrapped, self._deadline, self._cap_ms)

    def get_extra_info(self, info: str):
        return self._stream.get_extra_info(info)

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


class _DeadlineNetworkBackend:
    """Acota la conexión y los flujos creados al plazo monotónico restante."""

    def __init__(self, backend, deadline: float, cap_ms: int):
        self._backend = backend
        self._deadline = deadline
        self._cap_ms = cap_ms

    def _clamp(self, timeout: float | None) -> float:
        remaining = _remaining_seconds(self._deadline, self._cap_ms)
        if remaining <= 0:
            raise _httpcore_timeout("connect", self._backend)
        if timeout is None:
            return remaining
        effective = min(float(timeout), remaining)
        if effective <= 0:
            raise _httpcore_timeout("connect", self._backend)
        return effective

    def _op_deadline(self, timeout: float | None) -> float:
        now = time.monotonic()
        remaining = min(self._cap_ms / 1000.0, self._deadline - now)
        if remaining <= 0:
            raise _httpcore_timeout("connect", self._backend)
        if timeout is not None:
            limit = float(timeout)
            if limit <= 0:
                raise _httpcore_timeout("connect", self._backend)
            remaining = min(limit, remaining)
        return min(self._deadline, now + remaining)

    def _remaining_for_op(self, op_deadline: float) -> float:
        now = time.monotonic()
        remaining = min(self._cap_ms / 1000.0, self._deadline - now, op_deadline - now)
        if remaining <= 0:
            raise _httpcore_timeout("connect", self._backend)
        return remaining

    def _connect_tcp_deadline(
        self,
        sync_mod,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        op_deadline = self._op_deadline(timeout)
        if socket_options is None:
            socket_options = ()
        source_address = None if local_address is None else (local_address, 0)
        try:
            infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except TimeoutError as exc:
            raise _httpcore_timeout("connect", self._backend) from exc
        except OSError as exc:
            if _deadline_exceeded(self._deadline) or time.monotonic() >= op_deadline:
                raise _httpcore_timeout("connect", self._backend) from exc
            raise _httpcore_error("connect", self._backend, exc) from exc

        if _deadline_exceeded(self._deadline) or time.monotonic() >= op_deadline:
            raise _httpcore_timeout("connect", self._backend)
        if not infos:
            raise _httpcore_error(
                "connect", self._backend, OSError("getaddrinfo returns an empty list")
            )

        connected_sock = None
        last_exc: OSError | None = None
        for af, socktype, proto, _canonname, sa in infos:
            step_timeout = self._remaining_for_op(op_deadline)
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(step_timeout)
                if source_address is not None:
                    sock.bind(source_address)
                sock.connect(sa)
                if _deadline_exceeded(self._deadline) or time.monotonic() > op_deadline:
                    raise TimeoutError("Request timed out")
                connected_sock = sock
                break
            except OSError as exc:
                last_exc = exc
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()
                if _deadline_exceeded(self._deadline) or time.monotonic() >= op_deadline:
                    raise _httpcore_timeout("connect", self._backend) from exc
            except BaseException:
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()
                raise

        if connected_sock is None:
            if isinstance(last_exc, TimeoutError):
                raise _httpcore_timeout("connect", self._backend) from last_exc
            raise _httpcore_error(
                "connect",
                self._backend,
                last_exc or OSError("getaddrinfo returns an empty list"),
            ) from last_exc

        try:
            for option in socket_options:
                connected_sock.setsockopt(*option)
            connected_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except TimeoutError as exc:
            with contextlib.suppress(OSError):
                connected_sock.close()
            raise _httpcore_timeout("connect", self._backend) from exc
        except OSError as exc:
            with contextlib.suppress(OSError):
                connected_sock.close()
            raise _httpcore_error("connect", self._backend, exc) from exc
        except BaseException:
            with contextlib.suppress(OSError):
                connected_sock.close()
            raise
        return sync_mod.SyncStream(connected_sock)

    def connect_tcp(self, host: str, port: int, timeout: float | None = None, **kwargs):
        sync_mod = _httpcore_sync_module(self._backend)
        sync_backend_cls = (
            getattr(sync_mod, "SyncBackend", None) if sync_mod is not None else None
        )
        sync_stream_cls = getattr(sync_mod, "SyncStream", None) if sync_mod is not None else None
        if (
            sync_backend_cls is not None
            and sync_stream_cls is not None
            and type(self._backend) is sync_backend_cls
            and _is_stdlib_create_connection()
            and set(kwargs).issubset({"local_address", "socket_options"})
        ):
            stream = self._connect_tcp_deadline(
                sync_mod,
                host=host,
                port=port,
                timeout=timeout,
                local_address=kwargs.get("local_address"),
                socket_options=kwargs.get("socket_options"),
            )
            return _wrap_network_stream(stream, self._deadline, self._cap_ms)
        effective = self._clamp(timeout)
        stream = self._backend.connect_tcp(host=host, port=port, timeout=effective, **kwargs)
        if _deadline_exceeded(self._deadline):
            with contextlib.suppress(Exception):
                stream.close()
            raise _httpcore_timeout("connect", self._backend)
        return _wrap_network_stream(stream, self._deadline, self._cap_ms)

    def connect_unix_socket(self, path: str, timeout: float | None = None, **kwargs):
        effective = self._clamp(timeout)
        stream = self._backend.connect_unix_socket(path=path, timeout=effective, **kwargs)
        if _deadline_exceeded(self._deadline):
            with contextlib.suppress(Exception):
                stream.close()
            raise _httpcore_timeout("connect", self._backend)
        return _wrap_network_stream(stream, self._deadline, self._cap_ms)

    def sleep(self, seconds: float) -> None:
        remaining = _remaining_seconds(self._deadline, self._cap_ms)
        if remaining <= 0:
            raise _httpcore_timeout("connect", self._backend)
        self._backend.sleep(min(float(seconds), remaining))
        if _deadline_exceeded(self._deadline):
            raise _httpcore_timeout("connect", self._backend)

    def __getattr__(self, name: str):
        return getattr(self._backend, name)


def _unwrap_network_stream(stream):
    while isinstance(stream, _DeadlineNetworkStream):
        stream = stream._stream
    return stream


def _wrap_network_stream(stream, deadline: float, cap_ms: int):
    return _DeadlineNetworkStream(_unwrap_network_stream(stream), deadline, cap_ms)


def _own_attr(obj, name: str):
    own_dict = getattr(obj, "__dict__", None)
    return own_dict.get(name) if isinstance(own_dict, dict) else None


def _has_real_attr(obj, name: str) -> bool:
    own_dict = getattr(obj, "__dict__", None)
    if isinstance(own_dict, dict) and name in own_dict:
        return True
    return any(name in getattr(cls, "__dict__", ()) for cls in type(obj).__mro__)


def _unwrap_connection_streams(obj, seen: set[int] | None = None) -> None:
    if obj is None:
        return
    if seen is None:
        seen = set()
    obj_id = id(obj)
    if obj_id in seen:
        return
    seen.add(obj_id)
    stream = _own_attr(obj, "_network_stream")
    if isinstance(stream, _DeadlineNetworkStream):
        obj._network_stream = _unwrap_network_stream(stream)
    inner = _own_attr(obj, "_connection")
    if inner is not None:
        _unwrap_connection_streams(inner, seen)


def _override_attr(obj, name: str, value, restorers: list[Callable[[], None]]) -> None:
    own_dict = getattr(obj, "__dict__", None)
    had_own = isinstance(own_dict, dict) and name in own_dict
    original = own_dict[name] if had_own else None
    setattr(obj, name, value)

    def restore() -> None:
        if had_own:
            setattr(obj, name, original)
        elif isinstance(own_dict, dict) and name in own_dict:
            delattr(obj, name)

    restorers.append(restore)


def _bind_connection_deadline(
    conn,
    deadline: float,
    cap_ms: int,
    restorers: list[Callable[[], None]],
    seen: set[int] | None = None,
) -> None:
    if conn is None:
        return
    if seen is None:
        seen = set()
    conn_id = id(conn)
    if conn_id in seen:
        return
    seen.add(conn_id)
    stream = _own_attr(conn, "_network_stream")
    if stream is not None:
        _override_attr(
            conn,
            "_network_stream",
            _wrap_network_stream(stream, deadline, cap_ms),
            restorers,
        )
    inner = _own_attr(conn, "_connection")
    if inner is not None:
        _bind_connection_deadline(inner, deadline, cap_ms, restorers, seen)
    if _has_real_attr(conn, "_connect"):
        connect_fn = getattr(conn, "_connect", None)
        if callable(connect_fn) and not getattr(connect_fn, "_zoom2txt_deadline", False):

            def bounded_connect(request, _orig=connect_fn):
                return _wrap_network_stream(_orig(request), deadline, cap_ms)

            bounded_connect._zoom2txt_deadline = True
            _override_attr(conn, "_connect", bounded_connect, restorers)


def _bind_pool_deadline(
    pool, deadline: float, cap_ms: int, restorers: list[Callable[[], None]]
) -> None:
    backend = _own_attr(pool, "_network_backend")
    if backend is not None:
        raw_backend = (
            backend._backend if isinstance(backend, _DeadlineNetworkBackend) else backend
        )
        _override_attr(
            pool,
            "_network_backend",
            _DeadlineNetworkBackend(raw_backend, deadline, cap_ms),
            restorers,
        )
    if _has_real_attr(pool, "create_connection"):
        create_conn = getattr(pool, "create_connection", None)
        if callable(create_conn) and not getattr(create_conn, "_zoom2txt_deadline", False):

            def bounded_create_connection(origin, _orig=create_conn):
                conn = _orig(origin)
                _bind_connection_deadline(conn, deadline, cap_ms, restorers)
                return conn

            bounded_create_connection._zoom2txt_deadline = True
            _override_attr(pool, "create_connection", bounded_create_connection, restorers)
    connections = _own_attr(pool, "_connections")
    if isinstance(connections, list | tuple | set):
        for conn in list(connections):
            _bind_connection_deadline(conn, deadline, cap_ms, restorers)
    _bind_connection_deadline(pool, deadline, cap_ms, restorers)

    def cleanup_pool_streams(target=pool) -> None:
        _unwrap_connection_streams(target)
        conns = _own_attr(target, "_connections")
        if isinstance(conns, list | tuple | set):
            for conn in list(conns):
                _unwrap_connection_streams(conn)

    restorers.append(cleanup_pool_streams)


def _is_real_api_client(api_client) -> bool:
    if api_client is None:
        return False
    try:
        from google.genai import _api_client
    except ImportError:
        return False
    return isinstance(api_client, _api_client.BaseApiClient)


def _attach_api_deadline(
    api_client, deadline: float, cap_ms: int, restorers: list[Callable[[], None]]
) -> None:
    orig_build = api_client._build_request

    def bounded_build(http_method, path, request_dict, http_options=None):
        remaining_ms = _remaining_ms(deadline, cap_ms)
        if remaining_ms <= 0:
            raise TimeoutError("Request timed out")
        clamped = _clamp_http_options_timeout(http_options, remaining_ms)
        return orig_build(http_method, path, request_dict, clamped)

    _override_attr(api_client, "_build_request", bounded_build, restorers)

    httpx_client = _own_attr(api_client, "_httpx_client")
    if httpx_client is None:
        return
    transports = []
    seen_ids: set[int] = set()
    candidates = [_own_attr(httpx_client, "_transport")]
    mounts = _own_attr(httpx_client, "_mounts")
    if isinstance(mounts, dict):
        candidates.extend(mounts.values())
    for transport in candidates:
        if transport is not None and id(transport) not in seen_ids:
            seen_ids.add(id(transport))
            transports.append(transport)
    for transport in transports:
        pool = _own_attr(transport, "_pool")
        if pool is not None:
            _bind_pool_deadline(pool, deadline, cap_ms, restorers)
        _bind_connection_deadline(transport, deadline, cap_ms, restorers)


@contextlib.contextmanager
def _deadline_bound_client(client, deadline: float, cap_ms: int):
    """Aplica el plazo compartido a un cliente SDK y restaura/cierra recursos al salir."""
    restorers: list[Callable[[], None]] = []
    api_client = getattr(client, "_api_client", None)
    is_real_api = _is_real_api_client(api_client)
    try:
        if is_real_api:
            _attach_api_deadline(api_client, deadline, cap_ms, restorers)
        yield client
    finally:
        for restore in reversed(restorers):
            with contextlib.suppress(Exception):
                restore()
        if is_real_api:
            with contextlib.suppress(Exception):
                client.close()


def _iter_models_with_deadline(pager, deadline: float, cap_ms: int):
    is_pager = (
        isinstance(getattr(pager, "page", None), list)
        and isinstance(getattr(pager, "config", None), dict)
        and callable(getattr(pager, "next_page", None))
    )
    if is_pager:
        while True:
            yield from pager.page
            if not pager.config.get("page_token"):
                break
            remaining_ms = _remaining_ms(deadline, cap_ms)
            if remaining_ms <= 0:
                raise AIUnavailableError(_TIMEOUT_MESSAGE)
            pager.config["http_options"] = _clamp_http_options_timeout(
                pager.config.get("http_options"), remaining_ms
            )
            pager.next_page()
            if _deadline_exceeded(deadline):
                raise AIUnavailableError(_TIMEOUT_MESSAGE)
        return

    for item in pager:
        if _deadline_exceeded(deadline):
            raise AIUnavailableError(_TIMEOUT_MESSAGE)
        yield item
    if _deadline_exceeded(deadline):
        raise AIUnavailableError(_TIMEOUT_MESSAGE)


class _DeadlineRefreshModels:
    def __init__(self, models_api, deadline: float, cap_ms: int):
        self._models_api = models_api
        self._deadline = deadline
        self._cap_ms = cap_ms
        self.network_done = False

    def list(self, *args, **kwargs):
        remaining_ms = _remaining_ms(self._deadline, self._cap_ms)
        if remaining_ms <= 0:
            raise AIUnavailableError(_TIMEOUT_MESSAGE)
        pager = self._models_api.list(*args, **kwargs)
        if _deadline_exceeded(self._deadline):
            raise AIUnavailableError(_TIMEOUT_MESSAGE)
        return self._iterate(pager)

    def _iterate(self, pager):
        yield from _iter_models_with_deadline(pager, self._deadline, self._cap_ms)
        self.network_done = True

    def __getattr__(self, name: str):
        return getattr(self._models_api, name)


class _DeadlineRefreshClient:
    def __init__(self, client, deadline: float, cap_ms: int):
        self._client = client
        self.models = _DeadlineRefreshModels(client.models, deadline, cap_ms)

    def __getattr__(self, name: str):
        return getattr(self._client, name)


_AUTH_MESSAGE = (
    "La clave API no es válida o fue revocada. Copia la clave completa desde "
    "Google AI Studio (aistudio.google.com/apikey) y pégala en Configuración de IA."
)
_TIMEOUT_MESSAGE = (
    "Se agotó el tiempo de espera al conectar con Google Gemini. "
    "Revisa tu conexión a Internet e inténtalo de nuevo."
)


def _friendly(kind: str, exc: BaseException) -> str:
    if kind == "blocked":
        return (
            "Gemini no generó una respuesta para esta consulta por sus filtros de contenido. "
            "Reformula la pregunta o prueba con otras fuentes."
        )
    return "Error al consultar Gemini API: " + redact(exc)
