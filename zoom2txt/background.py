"""Esperar una operación lenta sin quedar atrapado en ella."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

_STEP = 0.1


def call(
    action: Callable[[], Any],
    *,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    cancelled: str = "Operación cancelada.",
) -> Any:
    """Resultado de ``action`` ejecutada en otro hilo.

    Lanza ``TimeoutError`` si vence ``timeout`` e ``InterruptedError`` en cuanto se
    activa ``cancel``; si ya lo estaba, ni siquiera empieza. Un pedido de red no se puede
    detener a mitad: al dejar de esperar, termina solo por detrás y su resultado se descarta."""
    if cancel is not None and cancel.is_set():
        raise InterruptedError(cancelled)
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = action()
        except BaseException as exc:  # noqa: BLE001 — se relanza en quien espera
            outcome["error"] = exc

    worker = threading.Thread(target=run, name="espera", daemon=True)
    worker.start()
    deadline = None if timeout is None else time.monotonic() + timeout
    while worker.is_alive():
        if cancel is not None and cancel.is_set():
            raise InterruptedError(cancelled)
        left = _STEP if deadline is None else min(_STEP, deadline - time.monotonic())
        if left <= 0:
            raise TimeoutError("La operación no terminó a tiempo.")
        worker.join(left)
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")
