"""Evita que Windows suspenda la PC mientras hay clases en proceso."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

_CONTINUOUS = 0x80000000
_SYSTEM_REQUIRED = 0x00000001


def _request(flags: int) -> None:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(flags)


@contextmanager
def keep_awake() -> Iterator[None]:
    """La pantalla puede apagarse, pero la PC sigue encendida. Vale para el hilo que lo usa."""
    _request(_CONTINUOUS | _SYSTEM_REQUIRED)
    try:
        yield
    finally:
        _request(_CONTINUOUS)


@contextmanager
def allow_sleep() -> Iterator[None]:
    """Suelta el pedido de ``keep_awake`` durante una espera larga sin conexión."""
    _request(_CONTINUOUS)
    try:
        yield
    finally:
        _request(_CONTINUOUS | _SYSTEM_REQUIRED)
