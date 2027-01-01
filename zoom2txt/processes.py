"""Programas externos con límite de tiempo y que se pueden cancelar."""

import shutil
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

from zoom2txt.security import redact

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_tool(name: str) -> str | None:
    """Dónde está un programa externo (ffmpeg, yt-dlp): junto a la app o, si no, en el sistema.
    Al desarrollar, «junto a la app» es la carpeta del entorno de Python."""
    beside = Path(sys.executable).parent / (f"{name}.exe" if sys.platform == "win32" else name)
    return str(beside) if beside.is_file() else shutil.which(name)


class ProcessTimeout(RuntimeError):
    """El programa externo tardó más de lo permitido y se detuvo."""


def _stop(proc: subprocess.Popen) -> None:
    """Cierra el programa y los que haya abierto. El yt-dlp.exe oficial trabaja desde un proceso
    hijo: si solo se cierra el primero, sigue descargando por detrás y la cola lo espera."""
    if sys.platform == "win32" and proc.poll() is None:
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],  # noqa: S603, S607
                capture_output=True,
                check=False,
                creationflags=_NO_WINDOW,
                timeout=10,
            )
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def run_process(args, cancel=None, timeout=3600, on_line=None, env=None):
    """Ejecuta un proceso hijo con cancelación cooperativa y límite de tiempo.

    Con ``on_line`` la salida estándar se entrega línea a línea mientras el
    proceso corre (avance de descargas); sin él se comporta como siempre."""
    started = time.monotonic()
    with subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_NO_WINDOW,
        env=env,
    ) as proc:
        try:
            if on_line is not None:
                return _run_streaming(args, proc, cancel, timeout, started, on_line)
            while True:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError(
                        "Operación cancelada. Puedes retomarla desde el historial."
                    )
                if time.monotonic() - started > timeout:
                    raise ProcessTimeout(
                        "La operación tardó demasiado. No se descartó el resultado anterior."
                    )
                try:
                    out, err = proc.communicate(timeout=0.3)
                    return subprocess.CompletedProcess(
                        args,
                        proc.returncode,
                        out,
                        redact(err.decode("utf-8", "replace")[-4000:]),
                    )
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            _stop(proc)
            raise


def _run_streaming(args, proc, cancel, timeout, started, on_line):
    tail: list[bytes] = []
    errors: list[bytes] = []

    def pump_stdout():
        for raw in iter(proc.stdout.readline, b""):
            tail.append(raw)
            if len(tail) > 400:
                del tail[:200]
            try:
                on_line(raw.decode("utf-8", "replace").rstrip("\r\n"))
            except Exception:  # noqa: BLE001, S110 — el avance nunca detiene la descarga
                pass

    def pump_stderr():
        errors.append(proc.stderr.read() or b"")

    readers = [
        threading.Thread(target=pump_stdout, daemon=True),
        threading.Thread(target=pump_stderr, daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Operación cancelada. Puedes retomarla desde el historial.")
            if time.monotonic() - started > timeout:
                raise ProcessTimeout(
                    "La operación tardó demasiado. No se descartó el resultado anterior."
                )
            time.sleep(0.2)
    except BaseException:
        _stop(proc)
        raise
    finally:
        for reader in readers:
            reader.join(timeout=5)
    return subprocess.CompletedProcess(
        args,
        proc.returncode,
        b"".join(tail),
        redact(b"".join(errors).decode("utf-8", "replace")[-4000:]),
    )
