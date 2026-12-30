"""Audio de la clase con ffmpeg: silencios, plan de tramos y cortes.

Todo ocurre en este equipo; aquí no hay red ni Gemini."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from zoom2txt.security import redact

Span = tuple[float, float]

# Tramos de 20 min y nunca más de 23. Medido el 30-dic-2026 con Gemini Transcribe 1:
# hasta 31 min no se perdió nada; un pedido de 46 min perdió siempre los minutos 39 a 46.
# Con este tamaño un tramo también cabe entero en Gemini 3.5 Transcribe.
CHUNK_SECONDS = 20 * 60
TAIL_ALLOWANCE = 3 * 60  # el último tramo puede durar CHUNK + 3 min
SNAP_WINDOW = 60  # segundos alrededor del corte ideal para buscar un silencio
SILENCE_NOISE = -35  # dB: por debajo, nadie está hablando
QUIET_NOISE = -50  # dB: por debajo, no hay ningún sonido
SILENCE_MIN = 0.5
# Una grabación con volumen medio menor que este se amplifica solo para medirla.
SOFT_VOLUME = -32.0
TARGET_VOLUME = -27.0
MAX_GAIN = 20.0
VOICE_NOISE = -25
VOICE_BAND = "highpass=f=300,lowpass=f=3000"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class AudioError(RuntimeError):
    """No se pudo leer o cortar el audio del video."""


# ── ffmpeg ────────────────────────────────────────────────────────
def ffmpeg_path() -> str | None:
    """ffmpeg junto al ejecutable empaquetado o en el PATH."""
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    if getattr(sys, "frozen", False):
        bundled = Path(sys.executable).parent / exe
        if bundled.is_file():
            return str(bundled)
    return shutil.which("ffmpeg")


def _run_ffmpeg(args: list[str], cancel=None, timeout: float = 1800) -> tuple[int, str]:
    """Ejecuta ffmpeg guardando todo stderr (silencedetect escribe mucho)."""
    path = ffmpeg_path()
    if not path:
        raise AudioError(
            "No se encontró ffmpeg. Coloca ffmpeg.exe junto a Zoom2TXT Gemini "
            "(viene en el ZIP de la app)."
        )
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(  # noqa: S603 — ejecutable y argumentos propios
            [path, "-hide_banner", "-nostdin", "-nostats", *args],
            stdout=subprocess.DEVNULL,
            stderr=err,
            creationflags=_NO_WINDOW,
        )
        started = time.monotonic()
        try:
            while proc.poll() is None:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Transcripción pausada. Se conserva lo ya transcrito.")
                if time.monotonic() - started > timeout:
                    raise AudioError("ffmpeg tardó demasiado procesando el audio.")
                time.sleep(0.05)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        err.seek(0)
        return proc.returncode, err.read().decode("utf-8", "replace")


# ── Silencios ─────────────────────────────────────────────────────
_DURATION = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")
_SILENCE = re.compile(
    r"\[(?P<detector>[^\]]*silencedetect[^\]]*)\]\s*silence_(?P<edge>start|end):\s*(?P<at>-?\d+(?:\.\d+)?)"
)
_MEAN_VOLUME = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB")


def _parse_detectors(stderr: str) -> tuple[float, list[list[Span]]]:
    """Duración total y los silencios de cada silencedetect, del más al menos sensible."""
    duration = 0.0
    match = _DURATION.search(stderr)
    if match:
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    found: dict[str, list[Span]] = {}
    opened: dict[str, float] = {}
    for hit in _SILENCE.finditer(stderr):
        name, at = hit["detector"], float(hit["at"])
        found.setdefault(name, [])
        if hit["edge"] == "start":
            opened[name] = max(0.0, at)
        elif name in opened:
            found[name].append((opened.pop(name), at))
    for name, start in opened.items():
        if duration:
            found[name].append((start, duration))
    # El umbral más alto siempre reúne más segundos de silencio.
    return duration, sorted(found.values(), key=lambda spans: -sum(b - a for a, b in spans))


def parse_silences(stderr: str) -> tuple[float, list[Span]]:
    """Duración total y silencios (inicio, fin) de la salida de silencedetect."""
    duration, detectors = _parse_detectors(stderr)
    return duration, detectors[0] if detectors else []


def _detect(media: Path, gain: float, cancel) -> tuple[float, list[Span], list[Span], float]:
    chain = [f"volume={gain:.1f}dB"] if gain else ["volumedetect"]
    chain += [f"silencedetect=noise={db}dB:d={SILENCE_MIN}" for db in (SILENCE_NOISE, QUIET_NOISE)]
    code, stderr = _run_ffmpeg(
        ["-i", str(media), "-map", "0:a:0", "-af", ",".join(chain), "-f", "null", "-"], cancel
    )
    duration, detectors = _parse_detectors(stderr)
    if code != 0 or duration <= 0:
        tail = stderr.strip().splitlines()[-1:] or [""]
        raise AudioError("No se pudo leer el audio del video. " + redact(tail[0])[:200])
    volume = _MEAN_VOLUME.search(stderr)
    silences, quiet = [*detectors, [], []][:2]
    return duration, silences, quiet, float(volume.group(1)) if volume else 0.0


def analyze_audio(media: Path, cancel=None) -> tuple[float, list[Span], list[Span]]:
    """(duración, silencios de voz a -35 dB, silencios casi absolutos a -50 dB).

    El segundo umbral mide si hay *algún* sonido: con él se descartan tramos mudos y se
    detecta texto que un modelo inventó sobre el silencio. Si la grabación está muy baja
    se mide otra vez amplificada; de otro modo toda la clase parecería silencio."""
    duration, silences, quiet, volume = _detect(media, 0.0, cancel)
    if volume < SOFT_VOLUME:
        gain = min(MAX_GAIN, TARGET_VOLUME - volume)
        duration, silences, quiet, _ = _detect(media, gain, cancel)
    return duration, silences, quiet


def measure_voice_seconds(audio: Path, cancel=None) -> float | None:
    """Segundos de voz clara en banda vocal (300–3000 Hz, −25 dB), o None si falla."""
    try:
        code, stderr = _run_ffmpeg(
            [
                "-i",
                str(audio),
                "-map",
                "0:a:0",
                "-af",
                f"{VOICE_BAND},silencedetect=noise={VOICE_NOISE}dB:d={SILENCE_MIN}",
                "-f",
                "null",
                "-",
            ],
            cancel,
            timeout=300,
        )
    except (AudioError, FileNotFoundError, PermissionError):
        return None
    duration, silences = parse_silences(stderr)
    if code != 0 or duration <= 0:
        return None
    return speech_seconds(0, duration, silences)


# ── Plan de tramos ────────────────────────────────────────────────
@dataclass
class Piece:
    start: float
    duration: float
    speech: float  # segundos con voz (duración menos silencios a -35 dB)
    sound: float = -1.0  # segundos con algún sonido (-50 dB); -1 = no medido

    def as_list(self) -> list[float]:
        return [round(value, 3) for value in (self.start, self.duration, self.speech, self.sound)]


def speech_seconds(start: float, end: float, silences: list[Span]) -> float:
    quiet = sum(max(0.0, min(end, b) - max(start, a)) for a, b in silences)
    return max(0.0, (end - start) - quiet)


def plan_pieces(
    duration: float,
    silences: list[Span],
    target: float = CHUNK_SECONDS,
    window: float = SNAP_WINDOW,
    tail: float = TAIL_ALLOWANCE,
    quiet: list[Span] | None = None,
) -> list[Piece]:
    """Cortes cada ~``target`` segundos, movidos al centro del silencio más
    largo dentro de ±``window``. El resto final se une al último tramo si no
    supera ``target + tail``."""
    cuts = [0.0]
    while duration - cuts[-1] > target + tail:
        ideal = cuts[-1] + target
        best = None
        for a, b in silences:
            middle = (a + b) / 2
            if abs(middle - ideal) <= window and middle - cuts[-1] >= target / 2:
                score = (b - a, -abs(middle - ideal))
                if best is None or score > best[0]:
                    best = (score, middle)
        cuts.append(best[1] if best else ideal)
    cuts.append(duration)
    return [
        Piece(
            start,
            end - start,
            speech_seconds(start, end, silences),
            speech_seconds(start, end, quiet) if quiet is not None else -1.0,
        )
        for start, end in zip(cuts, cuts[1:], strict=False)
    ]


def cut_audio(media: Path, start: float, duration: float, target: Path, cancel=None) -> Path:
    """Extrae el tramo sin recomprimir (AAC copiado); si no se puede, lo codifica."""
    target.parent.mkdir(parents=True, exist_ok=True)
    base = ["-y", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(media)]
    base += ["-vn", "-map", "0:a:0"]
    code, _ = _run_ffmpeg([*base, "-c:a", "copy", str(target)], cancel, timeout=600)
    if code != 0 or not target.is_file() or target.stat().st_size < 1024:
        encode = ["-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "64k", str(target)]
        code, err = _run_ffmpeg([*base, *encode], cancel, timeout=900)
        if code != 0 or not target.is_file():
            raise AudioError("No se pudo cortar el audio. " + redact(err.strip()[-200:]))
    return target
