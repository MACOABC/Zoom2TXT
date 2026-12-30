"""Transcripción con Gemini Transcribe 1 (edición Gemini de Zoom2TXT).

Reemplaza el paso «subir a YouTube y esperar subtítulos» por:

1. Leer el audio del MP4 descargado y detectar sus silencios (ffmpeg).
2. Planificar trozos de unos 45 min para Gemini Transcribe 1 (y de 15 min o menos
   con el respaldo) cortando dentro de un silencio, para no partir palabras ni repetirlas.
3. Transcribir cada trozo con ``gemini-transcribe-1`` (es-419, literal).
4. Verificar cada trozo: eco de vocabulario en silencio inicial, vacío, bucle
   (límite de salida, n-gramas repetidos) o demasiado escaso para el habla detectada
   → se reintenta y, si persiste, se divide en mitades.
5. Unir los trozos en el mismo TXT de siempre (con marcas aproximadas ``[~H:MM]``
   opcionales).

Cada trozo terminado se guarda en disco: una pausa, un corte o el fin de la
cuota diaria nunca obligan a repetir lo ya transcrito. Al terminar cada trozo se
solicita borrar el audio de los servidores de Google.

Con ``gemini-transcribe-1`` (diciembre de 2026: 1 M de tokens de entrada, 256 K de
salida, 25 tokens de audio/s y hasta 8 h en lote sin diarización), los tramos de
45 min reducen a más de la mitad los pedidos por clase (~3 en una clase de 2 h),
mantienen caché recuperable, omisión de silencios y división en 2 pasos hasta
≤15 min si entra el respaldo general.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from zoom2txt.ai_models import next_pacific_midnight
from zoom2txt.progress import STAGE_CAPTIONS, STAGE_UPLOAD, report
from zoom2txt.security import redact
from zoom2txt.storage import atomic_write, safe_name
from zoom2txt.workflow import DailyLimitReached

Log = Callable[[str], None]

MODEL = "gemini-transcribe-1"
LEGACY_TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
LANGUAGE = "es-419"
MODE = "VERBATIM"
# Gemini Transcribe 1 (diciembre 2026): 1 M de tokens de entrada (~8 h en lote), 256 K de
# salida y 25 tokens/s. Tramos de 45 min (+5 min de cola) reducen una clase de 2 h a ~3
# pedidos, mantienen caché recuperable por tramo y, si entra un respaldo, se dividen
# limpiamente (≤23 min para Gemini 3.5 Transcribe y ≤15 min para Flash-Lite).
CHUNK_SECONDS = 45 * 60
# Gemini 3.5 Transcribe (medido en nov-2026): 30 min falla; hasta 23 min (45 → 2×22,5 min).
TRANSCRIBE_35_MAX_SECONDS = 23 * 60
# Los modelos generales (respaldo) omiten texto en tramos largos: nunca más de 15 min.
GENERIC_MAX_SECONDS = 15 * 60
SNAP_WINDOW = 60  # segundos alrededor del corte ideal para buscar un silencio
TAIL_ALLOWANCE = 5 * 60  # el último trozo puede durar hasta CHUNK + 5 min
MIN_SPLIT_SECONDS = 4 * 60  # por debajo de esto un trozo dudoso ya no se divide
SILENCE_NOISE = "-35dB"
SILENCE_MIN = 0.5
MIN_WORDS_PER_SPEECH_MINUTE = 35
OUTPUT_TOKENS_PER_MINUTE = 700
MIN_SPEECH_SECONDS = 3.0  # por debajo, el tramo es silencio y no se envía
QUIET_NOISE = "-50dB"  # umbral de «algún sonido»
MIN_SOUND_SECONDS = 5.0  # menos sonido que esto: tramo mudo, no se envía
# Nadie habla más de ~4,5 palabras por segundo de sonido: si un tramo trae más,
# el modelo inventó texto (visto en pruebas reales con Flash-Lite sobre silencio).
MAX_WORDS_PER_SOUND_SECOND = 4.5
MIN_INVENTED_WORDS = 40
# heurística nueva (22-nov-2026), por validar con clases reales
VOICE_NOISE = "-25dB"
VOICE_BAND = "highpass=f=300,lowpass=f=3000"
MIN_SPARSE_NO_RETRY_WORDS = 15
SPARSE_SKIP_RETRY = True
# Ningún pedido puede quedarse colgado: a los 10 min se corta y se reintenta.
REQUEST_TIMEOUT_MS = 600_000
TOKENS_PER_SECOND = 25
MAX_TRANSIENT_RETRIES = 4
MAX_RATE_RETRIES = 12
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
MODEL_OUTPUT_LIMITS = {
    MODEL: 262_144,
    LEGACY_TRANSCRIBE_MODEL: 32_768,
}
MODEL_MAX_SECONDS: dict[str, float] = {
    SECONDARY_TRANSCRIBE_MODEL: TRANSCRIBE_35_MAX_SECONDS,
}
# Gemini Transcribe 1 no tiene el tope de 10 000 TPM de 3.5 Transcribe; un margen breve
# de 3 s evita ráfagas consecutivas entre clases, mientras que 3.5 conserva sus 62 s.
MIN_GAP_SECONDS = {MODEL: 3.0, LEGACY_TRANSCRIBE_MODEL: 62.0}
TIME_MARK_SECONDS = 300
# Un retryDelay corto en un 429 diario suele pertenecer al límite por minuto: por debajo
# de 10 min la renovación se calcula a medianoche del Pacífico más un margen de 2 min.
MIN_CREDIBLE_DAILY_RETRY = 600.0
QUOTA_RENEW_BUFFER_SECONDS = 120.0
_SHARED_LAST_CALL: dict[str, float] = {}
QUOTA_MESSAGE = (
    "Se agotó la cuota gratuita diaria de Gemini. Lo ya transcrito se conserva y la clase "
    "continúa cuando se renueve la cuota (alrededor de las 3:00 de Lima)."
)
GENERIC_PROMPT = (
    "Transcribe de forma literal y completa, en español, todo lo que se habla en este audio de una "
    "clase universitaria. Escribe exactamente las palabras dichas, incluidas las preguntas de los "
    "alumnos. No resumas, no omitas partes, no traduzcas, no corrijas lo que dice el profesor y no "
    "agregues títulos, comentarios, nombres de hablantes ni marcas de tiempo. Usa párrafos y "
    "puntuación normales. Si un tramo es inaudible, sigue con lo siguiente."
)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ── Errores ───────────────────────────────────────────────────────
class GeminiDailyQuota(DailyLimitReached):
    """Se agotó la cuota gratuita diaria de Gemini: la clase sigue mañana."""


class GeminiAuthError(RuntimeError):
    """La clave de Gemini falta, es inválida o no tiene permiso."""


class GeminiUnavailable(RuntimeError):
    """Google no respondió tras varios intentos; la clase queda pendiente."""


class AudioError(RuntimeError):
    """No se pudo leer o cortar el audio del video."""


class FallbackNeedsSplit(RuntimeError):
    """El tramo supera el máximo recomendado para un modelo general y debe dividirse."""


# ── ffmpeg ────────────────────────────────────────────────────────
def ffmpeg_path() -> str | None:
    """ffmpeg junto al ejecutable empaquetado o en el PATH."""
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    if getattr(sys, "frozen", False):
        bundled = Path(sys.executable).parent / exe
        if bundled.is_file():
            return str(bundled)
    return shutil.which("ffmpeg")


def _require_ffmpeg() -> str:
    path = ffmpeg_path()
    if not path:
        raise AudioError(
            "No se encontró ffmpeg. Coloca ffmpeg.exe junto a Zoom2TXT Gemini "
            "(viene en el ZIP de la app)."
        )
    return path


def _run_ffmpeg(args: list[str], cancel=None, timeout: float = 1800) -> tuple[int, str]:
    """Ejecuta ffmpeg guardando todo stderr (silencedetect escribe mucho)."""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(  # noqa: S603 — ejecutable y argumentos propios
            [_require_ffmpeg(), "-hide_banner", "-nostdin", *args],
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
                time.sleep(0.2)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        err.seek(0)
        return proc.returncode, err.read().decode("utf-8", "replace")


_DURATION = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")
_SIL_START = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_SIL_END = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


def parse_silences(stderr: str) -> tuple[float, list[tuple[float, float]]]:
    """Duración total y silencios (inicio, fin) de la salida de silencedetect."""
    duration = 0.0
    match = _DURATION.search(stderr)
    if match:
        h, m, s = match.groups()
        duration = int(h) * 3600 + int(m) * 60 + float(s)
    silences: list[tuple[float, float]] = []
    start = None
    for line in stderr.splitlines():
        found = _SIL_START.search(line)
        if found:
            start = max(0.0, float(found.group(1)))
            continue
        found = _SIL_END.search(line)
        if found and start is not None:
            silences.append((start, float(found.group(1))))
            start = None
    if start is not None and duration:
        silences.append((start, duration))
    return duration, silences


def _detect(media: Path, noise: str, cancel=None) -> tuple[float, list[tuple[float, float]]]:
    code, stderr = _run_ffmpeg(
        ["-i", str(media), "-map", "0:a:0", "-af",
         f"silencedetect=noise={noise}:d={SILENCE_MIN}", "-f", "null", "-"],
        cancel,
    )
    duration, silences = parse_silences(stderr)
    if code != 0 or duration <= 0:
        tail = stderr.strip().splitlines()[-1:] or [""]
        raise AudioError("No se pudo leer el audio del video. " + redact(tail[0])[:200])
    return duration, silences


def analyze_audio(media: Path, cancel=None):
    """(duración, silencios de voz a -35 dB, silencios casi absolutos a -50 dB).

    El segundo umbral mide si hay *algún* sonido: con él se descartan tramos
    mudos y se detecta texto que un modelo inventó sobre el silencio."""
    duration, silences = _detect(media, SILENCE_NOISE, cancel)
    _, quiet = _detect(media, QUIET_NOISE, cancel)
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
                f"{VOICE_BAND},silencedetect=noise={VOICE_NOISE}:d={SILENCE_MIN}",
                "-f",
                "null",
                "-",
            ],
            cancel,
            timeout=300,
        )
    except InterruptedError:
        raise
    except (AudioError, OSError):
        return None
    if code != 0:
        return None
    duration, silences = parse_silences(stderr)
    if duration <= 0:
        return None
    return speech_seconds(0, duration, silences)


# ── Plan de trozos ────────────────────────────────────────────────
@dataclass
class Piece:
    start: float
    duration: float
    speech: float  # segundos con voz (duración menos silencios a -35 dB)
    sound: float = -1.0  # segundos con algún sonido (-50 dB); -1 = no medido

    def as_list(self) -> list[float]:
        return [round(self.start, 3), round(self.duration, 3), round(self.speech, 3), round(self.sound, 3)]


def speech_seconds(start: float, end: float, silences: list[tuple[float, float]]) -> float:
    quiet = sum(max(0.0, min(end, b) - max(start, a)) for a, b in silences)
    return max(0.0, (end - start) - quiet)


def plan_pieces(
    duration: float,
    silences: list[tuple[float, float]],
    target: float = CHUNK_SECONDS,
    window: float = SNAP_WINDOW,
    tail: float = TAIL_ALLOWANCE,
    quiet: list[tuple[float, float]] | None = None,
) -> list[Piece]:
    """Cortes cada ~``target`` segundos, movidos al centro del silencio más
    largo dentro de ±``window``. El resto final se une al último trozo si no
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
            cuts[i],
            cuts[i + 1] - cuts[i],
            speech_seconds(cuts[i], cuts[i + 1], silences),
            speech_seconds(cuts[i], cuts[i + 1], quiet) if quiet is not None else -1.0,
        )
        for i in range(len(cuts) - 1)
    ]


def cut_audio(media: Path, start: float, duration: float, target: Path, cancel=None) -> Path:
    """Extrae el tramo sin recomprimir (AAC copiado); si no se puede, lo codifica."""
    target.parent.mkdir(parents=True, exist_ok=True)
    base = ["-y", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(media), "-vn", "-map", "0:a:0"]
    code, _ = _run_ffmpeg([*base, "-c:a", "copy", str(target)], cancel, timeout=600)
    if code != 0 or not target.is_file() or target.stat().st_size < 1024:
        code, err = _run_ffmpeg(
            [*base, "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "64k", str(target)],
            cancel,
            timeout=900,
        )
        if code != 0 or not target.is_file():
            raise AudioError("No se pudo cortar el audio. " + redact(err.strip()[-200:]))
    return target


# ── Calidad de un trozo ───────────────────────────────────────────
def looks_looped(text: str, n: int = 8) -> bool:
    words = text.split()
    if len(words) < n * 6:
        return False
    grams = Counter(tuple(words[i : i + n]) for i in range(len(words) - n + 1))
    top, count = grams.most_common(1)[0]
    return count >= 6 and count * n >= 0.15 * len(words)


_WORD = re.compile(r"\S+")


def trim_loop(text: str, n: int = 6, cycles: int = 3, min_span: int = 30) -> tuple[str, int]:
    """Corta el texto donde el modelo empieza a repetir un ciclo sin fin.

    Busca el primer n-grama que reaparece y comprueba que el ciclo completo se
    repite ``cycles`` veces seguidas (y cubre al menos ``min_span`` palabras);
    conserva una sola vuelta del ciclo y descarta el resto. Devuelve
    (texto, palabras descartadas)."""
    spans = [m.span() for m in _WORD.finditer(text)]
    words = [text[a:b] for a, b in spans]
    seen: dict[tuple[str, ...], int] = {}
    for i in range(len(words) - n + 1):
        gram = tuple(words[i : i + n])
        j = seen.get(gram)
        if j is not None:
            period = i - j
            # Ciclos cortos («¿Es un? ¿Es un?…») exigen más vueltas para sumar min_span.
            needed = max(cycles, -(-min_span // period))
            if j + period * needed <= len(words):
                block = words[j : j + period]
                if all(words[j + k * period : j + (k + 1) * period] == block for k in range(1, needed)):
                    cut = j + period
                    return text[: spans[cut - 1][1]].rstrip(), len(words) - cut
        seen[gram] = i
    return text, 0


def assess(text: str, speech: float, finish: str, sound: float = -1.0) -> str:
    """'' si el trozo parece bien; si no, el motivo ('vacío', 'bucle', 'escaso', 'inventado')."""
    words = len(text.split())
    if sound >= 0 and words > max(MIN_INVENTED_WORDS, sound * MAX_WORDS_PER_SOUND_SECOND):
        return "inventado"  # más palabras de las que caben en el sonido que hay
    if "MAX_TOKENS" in finish or "LOOP_TRIMMED" in finish:
        return "bucle"
    if words == 0:
        return "vacío" if speech >= 20 else ""
    if looks_looped(text):
        return "bucle"
    if speech >= 120 and words / (speech / 60) < MIN_WORDS_PER_SPEECH_MINUTE:
        return "escaso"
    return ""


# ── Cliente de Gemini ─────────────────────────────────────────────
@dataclass
class ChunkResult:
    text: str
    finish: str
    input_tokens: int
    output_tokens: int
    attempts: int
    model: str = MODEL


_PROBLEM_RANK = {
    "": 4,
    "escaso": 3,
    "bucle": 2,
    "vacío": 1,
    "inventado": 0,
}


def should_retry_sparse(words: int, finish: str, voice: float | None, model: str) -> bool:
    """Devuelve False (no repetir) solo si todas las salvaguardas confirman poca voz clara."""
    if not SPARSE_SKIP_RETRY:
        return True
    if "transcribe" not in (model or "") or "STOP" not in str(finish):
        return True
    if words < MIN_SPARSE_NO_RETRY_WORDS or voice is None:
        return True
    if voice < 120 or words / (voice / 60) >= MIN_WORDS_PER_SPEECH_MINUTE:
        return False
    return True


def pick_better_attempt(
    first: ChunkResult,
    first_problem: str,
    retry: ChunkResult,
    retry_problem: str,
) -> tuple[ChunkResult, str]:
    """Elige el mejor intento manteniendo juntos el texto y su diagnóstico."""
    first_rank = _PROBLEM_RANK.get(first_problem, -1)
    retry_rank = _PROBLEM_RANK.get(retry_problem, -1)
    if retry_rank > first_rank:
        return retry, retry_problem
    if first_rank > retry_rank:
        return first, first_problem
    if first_problem in ("escaso", "bucle") and len(retry.text.split()) > len(first.text.split()):
        return retry, retry_problem
    return first, first_problem


def _error_text(exc: BaseException) -> str:
    details = getattr(exc, "details", None)
    try:
        extra = json.dumps(details) if details else ""
    except (TypeError, ValueError):
        extra = str(details)
    return f"{exc} {extra}"


def _status_code(exc: BaseException) -> int:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    match = re.match(r"\s*(\d{3})\b", str(exc))
    return int(match.group(1)) if match else 0


def retry_delay(text: str) -> float | None:
    match = re.search(r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s", text) or re.search(
        r"retry in (\d+(?:\.\d+)?)\s*s", text, re.I
    )
    return float(match.group(1)) if match else None


def is_daily_quota(text: str) -> bool:
    return bool(re.search(r"PerDay|per[_ ]day|daily", text, re.I))


_TIMESTAMP_LINE = re.compile(r"^\s*[\[(]?\d{1,2}:\d{2}(?::\d{2})?[\])]?\s*[-–:]?\s*")
_SPEAKER = re.compile(r"^\s*\**(?:profesor|profesora|alumno|alumna|estudiante|hablante \d+)\**\s*:\s*", re.I)


def clean_generic_output(text: str) -> str:
    """Quita lo que un modelo general a veces agrega: títulos, negritas, tiempos, hablantes."""
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.lower().startswith(("transcripción", "aquí tienes")):
            if line:
                continue
            lines.append("")
            continue
        line = _TIMESTAMP_LINE.sub("", line)
        line = _SPEAKER.sub("", line)
        lines.append(line.replace("**", ""))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_VOCAB_TOKEN = re.compile(r"[0-9A-Za-zÁÉÍÓÚáéíóúÜüÑñ]+")


def strip_vocabulary_echo(text: str, vocabulary: list[str] | None) -> tuple[str, bool]:
    """Elimina el prefijo cuando Transcribe recita ``custom_vocabulary`` sobre silencio inicial.

    En pruebas reales con ``gemini-transcribe-1``, un silencio largo al inicio de un tramo
    puede provocar que el modelo emita la lista de vocabulario al comienzo de la salida.
    Solo recorta cuando al menos 4 palabras iniciales (o la lista completa si tiene 3+
    palabras) coinciden exactamente en orden con los términos enviados.
    """
    if not text or not vocabulary:
        return text, False
    vocab_words = [
        tok.lower() for term in vocabulary for tok in _VOCAB_TOKEN.findall(str(term or ""))
    ]
    if len(vocab_words) < 3:
        return text, False
    spans = list(_VOCAB_TOKEN.finditer(text))
    if len(spans) < 3:
        return text, False
    matched = 0
    limit = min(len(vocab_words), len(spans))
    while matched < limit and spans[matched].group(0).lower() == vocab_words[matched]:
        matched += 1
    min_required = min(len(vocab_words), 4)
    if matched < min_required:
        return text, False
    cut = spans[matched - 1].end()
    while cut < len(text) and text[cut] in " \t\r\n.,;:!?-–—/":
        cut += 1
    return text[cut:].strip(), True


class GeminiTranscriber:
    """Envía un audio a Gemini y devuelve su texto.

    Escalera de modelos: ``gemini-transcribe-1`` (el mejor; hasta 8 h en lote,
    tramos de unos 45 min con caché recuperable); si se agota su cuota diaria o no
    responde, pasa a ``gemini-3.5-transcribe`` (siguiente mejor IA de transcripción,
    con cuota propia y tramos ≤23 min); y si también se agota, a ``FALLBACK_MODEL``
    (``gemini-3.1-flash-lite``, cuota propia y tramos ≤15 min, 96 % de coincidencia
    en clases expositivas).

    Espacia brevemente los pedidos a Transcribe 1 (3 s) y conserva el turno de 62 s
    para ``gemini-3.5-transcribe``, adaptándose además a cualquier ``retryDelay``
    devuelto por Google."""

    max_generic_seconds: float | None = None

    def __init__(
        self,
        api_key: str,
        *,
        model: str = MODEL,
        language: str = LANGUAGE,
        mode: str = MODE,
        vocabulary: list[str] | None = None,
        fallback_model: str | None = FALLBACK_MODEL,
        fallback_models: tuple[str, ...] | list[str] | None = None,
        exhausted: set[str] | None = None,
        on_exhausted: Callable[[str, float], None] | None = None,
        client=None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not api_key and client is None:
            raise GeminiAuthError(
                "Falta tu clave de Gemini. Agrégala en Ajustes → Asistente IA y vuelve a intentar."
            )
        if client is None:
            from google import genai

            client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta", "timeout": REQUEST_TIMEOUT_MS})
        self.client = client
        self.model = model
        self.language = language
        self.mode = mode
        self.vocabulary = [v for v in (vocabulary or []) if v][:100]
        self.fallback_model = fallback_model
        if fallback_models is not None:
            self.fallback_models = tuple(
                dict.fromkeys(m for m in fallback_models if m and m != model)
            )
        elif fallback_model is None:
            self.fallback_models = ()
        elif fallback_model == FALLBACK_MODEL and model == MODEL:
            self.fallback_models = tuple(m for m in FALLBACK_MODELS if m != model)
        else:
            self.fallback_models = (fallback_model,) if fallback_model != model else ()
        self.exhausted = set(exhausted or ())
        self.on_exhausted = on_exhausted
        self._sleep = sleep
        self._clock = clock
        self._last_call: dict[str, float] = _SHARED_LAST_CALL if clock is time.monotonic else {}
        self.max_generic_seconds: float | None = None
        self.requests = 0
        self.rate_waits = 0
        self.used: Counter = Counter()

    # Configuración por modelo -------------------------------------
    def _is_transcribe(self, model: str) -> bool:
        return "transcribe" in model

    def max_seconds_for(self, model: str) -> float | None:
        """Máximo de audio recomendable para ``model`` dentro de una división automática."""
        if not self._is_transcribe(model):
            return self.max_generic_seconds
        if self.max_generic_seconds is not None and model in MODEL_MAX_SECONDS:
            return MODEL_MAX_SECONDS[model]
        return None

    def _request(
        self, model: str, uploaded, seconds: float | None = None, *, use_vocabulary: bool = True
    ):
        from google.genai import types

        # Una clase densa produce ~300 tokens por minuto; el tope (más del doble)
        # corta un bucle en segundos en vez de minutos.
        limit = max(4096, int((seconds or CHUNK_SECONDS) / 60 * OUTPUT_TOKENS_PER_MINUTE))
        model_cap = MODEL_OUTPUT_LIMITS.get(model)
        if model_cap is not None:
            limit = min(limit, model_cap)
        vocab = self.vocabulary if use_vocabulary else []
        if self._is_transcribe(model):
            options = {"language_codes": [self.language] if self.language else None}
            options["mode"] = getattr(types.AudioTranscriptionConfigMode, self.mode)
            if vocab:
                options["custom_vocabulary"] = vocab
            config = types.GenerateContentConfig(
                max_output_tokens=limit,
                audio_transcription_config=types.AudioTranscriptionConfig(
                    **{k: v for k, v in options.items() if v is not None}
                ),
            )
            return self.client.models.generate_content(model=model, contents=[uploaded], config=config)
        prompt = GENERIC_PROMPT
        if vocab:
            prompt += " Términos que pueden aparecer: " + ", ".join(vocab[:60]) + "."
        config = types.GenerateContentConfig(
            max_output_tokens=limit,
            # Flash-Lite acepta MINIMAL; los Flash más nuevos lo rechazan (400) y piden LOW.
            thinking_config=types.ThinkingConfig(thinking_level="minimal" if "lite" in model else "low"),
        )
        return self.client.models.generate_content(
            model=model, contents=[uploaded, prompt], config=config
        )

    def _wait(self, seconds: float, cancel) -> None:
        if seconds <= 0:
            return
        if self._sleep is not None:
            self._sleep(seconds)
            return
        if cancel is not None:
            if cancel.wait(seconds):
                raise InterruptedError("Transcripción pausada. Se conserva lo ya transcrito.")
        else:
            time.sleep(seconds)

    def _pace(self, model: str, log: Log, cancel) -> None:
        gap = MIN_GAP_SECONDS.get(model, 0)
        last = self._last_call.get(model)
        if gap and last is not None:
            remaining = last + gap - self._clock()
            if remaining > 1:
                report(log, STAGE_CAPTIONS, None, f"Esperando el turno de Gemini ({remaining:.0f} s)…")
                self._wait(remaining, cancel)

    @staticmethod
    def _extract(response, generic: bool) -> tuple[str, str]:
        pieces: list[str] = []
        finish = ""
        for candidate in getattr(response, "candidates", None) or []:
            finish = finish or str(getattr(candidate, "finish_reason", "") or "")
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                transcription = getattr(part, "audio_transcription", None)
                if transcription is not None and getattr(transcription, "text", None):
                    pieces.append(transcription.text)
                elif getattr(part, "text", None) and not getattr(part, "thought", False):
                    pieces.append(part.text)
        text = "\n".join(p.strip() for p in pieces if p.strip())
        return (clean_generic_output(text) if generic else text), finish

    def ladder(self) -> list[str]:
        models = [self.model, *self.fallback_models]
        return [m for m in models if m not in self.exhausted]

    def _mark_exhausted(self, model: str, text: str, log: Log) -> None:
        self.exhausted.add(model)
        if self.on_exhausted is not None:
            try:
                self.on_exhausted(model, retry_delay(text) or 0.0)
            except Exception:  # noqa: BLE001, S110 — registrar no debe detener la clase
                pass
        following = self.ladder()
        if following:
            log(
                f"[i] Se agotó la cuota diaria gratuita de {MODEL_LABELS.get(model, model)}. "
                f"Se continúa con {MODEL_LABELS.get(following[0], following[0])}."
            )

    def _call(
        self,
        model: str,
        uploaded,
        log: Log,
        cancel,
        seconds: float | None = None,
        *,
        use_vocabulary: bool = True,
    ) -> tuple[object, int]:
        """Un pedido con reintentos. Devuelve (respuesta, intentos)."""
        transient = rate = attempts = 0
        while True:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Transcripción pausada. Se conserva lo ya transcrito.")
            self._pace(model, log, cancel)
            attempts += 1
            self.requests += 1
            self._last_call[model] = self._clock()
            try:
                return self._request(
                    model, uploaded, seconds, use_vocabulary=use_vocabulary
                ), attempts
            except Exception as exc:  # noqa: BLE001 — se clasifica abajo
                text = _error_text(exc)
                code = _status_code(exc)
                if code == 429 and is_daily_quota(text):
                    raise GeminiDailyQuota(text) from exc
                if code == 429:
                    rate += 1
                    self.rate_waits += 1
                    if rate > MAX_RATE_RETRIES:
                        raise GeminiUnavailable(
                            "Gemini sigue limitando los pedidos por minuto. La clase queda pendiente."
                        ) from exc
                    delay = (retry_delay(text) or 30.0) + 2.0
                    log(f"[i] Límite por minuto de Gemini: se espera {delay:.0f} s y se sigue.")
                    self._wait(delay, cancel)
                    continue
                if code in (401, 403) or (code == 400 and re.search(r"api[_ ]?key", text, re.I)):
                    raise GeminiAuthError(
                        "Gemini rechazó la clave. Revísala en Ajustes → Asistente IA."
                    ) from exc
                if code == 404:
                    raise GeminiUnavailable(f"El modelo {model} no está disponible para tu clave.") from exc
                if code in (500, 502, 503, 504) or code == 0:
                    transient += 1
                    if transient > MAX_TRANSIENT_RETRIES:
                        raise GeminiUnavailable(
                            "Gemini no está respondiendo (alta demanda). La clase queda "
                            "pendiente; lo ya transcrito se conserva."
                        ) from exc
                    delay = min(120.0, 20.0 * transient)
                    log(f"[i] Gemini está ocupado; nuevo intento en {delay:.0f} s.")
                    self._wait(delay, cancel)
                    continue
                raise RuntimeError("Gemini rechazó el pedido: " + redact(str(exc))[:300]) from exc

    def _upload(self, audio: Path, log: Log, cancel):
        """Sube el audio a la Files API con reintentos acotados ante fallos transitorios."""
        transient = 0
        while True:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Transcripción pausada. Se conserva lo ya transcrito.")
            try:
                return self.client.files.upload(file=str(audio), config={"mime_type": "audio/mp4"})
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001 — se clasifica abajo
                text = _error_text(exc)
                code = _status_code(exc)
                if code in (401, 403) or (code == 400 and re.search(r"api[_ ]?key|clave", text, re.I)):
                    raise GeminiAuthError(
                        "Gemini rechazó la clave. Revísala en Ajustes → Asistente IA."
                    ) from exc
                if isinstance(exc, (ConnectionError, TimeoutError, OSError)) or code in (
                    0,
                    429,
                    500,
                    502,
                    503,
                    504,
                ):
                    transient += 1
                    if transient > MAX_TRANSIENT_RETRIES:
                        raise GeminiUnavailable(
                            "No se pudo enviar el audio a Google. La clase queda pendiente; "
                            "lo ya transcrito se conserva."
                        ) from exc
                    delay = (
                        (retry_delay(text) or 30.0) + 2.0
                        if code == 429
                        else min(120.0, 20.0 * transient)
                    )
                    log(f"[i] No se pudo enviar el audio; nuevo intento en {delay:.0f} s.")
                    self._wait(delay, cancel)
                    continue
                raise RuntimeError("Google rechazó el audio: " + redact(str(exc))[:300]) from exc

    def transcribe(self, audio: Path, log: Log, cancel=None, seconds: float | None = None) -> ChunkResult:
        if not self.ladder():
            raise GeminiDailyQuota(QUOTA_MESSAGE)
        uploaded = self._upload(audio, log, cancel)
        try:
            waited = 0.0
            while getattr(getattr(uploaded, "state", None), "name", "") == "PROCESSING":
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Transcripción pausada. Se conserva lo ya transcrito.")
                if waited > 300:
                    raise GeminiUnavailable("Google no terminó de recibir el audio.")
                self._wait(2, cancel)
                waited += 2
                try:
                    uploaded = self.client.files.get(name=uploaded.name)
                except InterruptedError:
                    raise
                except Exception:  # noqa: BLE001, S112 — un fallo al consultar cuenta como otra espera
                    continue
            if getattr(getattr(uploaded, "state", None), "name", "") == "FAILED":
                raise GeminiUnavailable("Google no pudo procesar el archivo de audio.")
            last_error: Exception | None = None
            for model in self.ladder():
                limit_seconds = self.max_seconds_for(model)
                if limit_seconds is not None and seconds is not None and seconds > limit_seconds:
                    raise FallbackNeedsSplit(
                        f"El tramo ({seconds:.0f} s) supera el máximo de "
                        f"{limit_seconds:.0f} s para {MODEL_LABELS.get(model, model)}."
                    )
                try:
                    response, attempts = self._call(model, uploaded, log, cancel, seconds)
                except GeminiDailyQuota as exc:
                    self._mark_exhausted(model, str(exc), log)
                    last_error = exc
                    continue
                except GeminiUnavailable as exc:
                    # Un modelo saturado no debe frenar la clase si hay otro con cuota.
                    if model != self.ladder()[-1]:
                        log(f"[i] {MODEL_LABELS.get(model, model)} no responde; se usa el respaldo para este tramo.")
                        last_error = exc
                        continue
                    raise
                text, finish = self._extract(response, generic=not self._is_transcribe(model))
                if self._is_transcribe(model) and self.vocabulary:
                    cleaned_text, echoed = strip_vocabulary_echo(text, self.vocabulary)
                    if echoed:
                        log(
                            "[i] Gemini repitió el vocabulario sobre el silencio inicial; "
                            "se reintenta este tramo sin vocabulario para no perder frases."
                        )
                        try:
                            retry_resp, retry_attempts = self._call(
                                model, uploaded, log, cancel, seconds, use_vocabulary=False
                            )
                            attempts += retry_attempts
                            retry_text, retry_finish = self._extract(retry_resp, generic=False)
                            if retry_text.strip() or not cleaned_text:
                                response = retry_resp
                                text, finish = retry_text, retry_finish
                            else:
                                text = cleaned_text
                        except (GeminiDailyQuota, GeminiUnavailable):
                            text = cleaned_text
                text, dropped = trim_loop(text)
                if dropped:
                    finish = (finish + " LOOP_TRIMMED").strip()
                usage = getattr(response, "usage_metadata", None)
                self.used[model] += 1
                return ChunkResult(
                    text=text,
                    finish=finish,
                    input_tokens=int(getattr(usage, "prompt_token_count", 0) or 0),
                    output_tokens=int(getattr(usage, "candidates_token_count", 0) or 0),
                    attempts=attempts,
                    model=model,
                )
            if isinstance(last_error, GeminiUnavailable):
                raise last_error
            raise GeminiDailyQuota(QUOTA_MESSAGE) from last_error
        finally:
            try:
                self.client.files.delete(name=uploaded.name)
            except Exception:  # noqa: BLE001, S110 — Google lo borra solo a las 48 h
                pass


# ── Vocabulario del curso ────────────────────────────────────────
_ACRONYM = re.compile(r"^[A-Z][A-Z0-9]{1,5}$")
_ENGLISH_MARK = re.compile(r"(k|w|sh|th|ck|ss|tt|ff|pp|oo|dg|ing$|ness$|lier$)")
_NOT_TERMS = {
    "the", "and", "with", "for", "from", "this", "that", "are", "was", "were", "have", "has", "will",
    "their", "there", "which", "what", "when", "where", "who", "how", "your", "you", "they", "them",
    "web", "link", "click", "week", "semana", "ppt", "pdf", "www", "http", "https", "html",
}
_SPANISH_CAPS = {"DE", "LA", "EL", "LOS", "LAS", "Y", "EN", "UN", "UNA", "POR", "PARA", "CON", "DEL", "AL",
                 "QUE", "SE", "NO", "SI", "ES", "LO", "SU", "O", "A", "E", "I", "II", "III", "IV", "V", "VI"}


def extract_vocabulary(texts: list[str], limit: int = 80, min_count: int = 2) -> list[str]:
    """Términos que Gemini suele oír mal en una clase en español: siglas (IQR, RMSE) y
    palabras técnicas en inglés (lasso, ridge, overfitting). Se toman del material del curso,
    que los escribe bien; YouTube y Gemini sin ayuda escribieron «lazo» en vez de «lasso»."""
    counts: Counter = Counter()
    shown: dict[str, str] = {}
    for text in texts:
        for raw in re.findall(r"[A-Za-zÁÉÍÓÚáéíóúÑñ][A-Za-z0-9ÁÉÍÓÚáéíóúÑñ\-]{1,30}", text or ""):
            word = raw.strip("-")
            if _ACRONYM.match(word) and word not in _SPANISH_CAPS:
                key = word
            elif (
                word.isascii()
                and len(word) >= 4
                and word.lower() not in _NOT_TERMS
                and _ENGLISH_MARK.search(word.lower())
            ):
                key = word.lower()
            else:
                continue
            counts[key] += 1
            shown.setdefault(key, word if key.isupper() else key)
    ranked = [k for k, n in counts.most_common() if n >= min_count]
    return [shown[k] for k in ranked[:limit]]


def course_vocabulary(store, course_id: str, limit: int = 80) -> list[str]:
    """Vocabulario a partir del material (no de transcripciones) del curso ya indexado."""
    if not course_id:
        return []
    try:
        with store.connect() as db:
            rows = db.execute(
                "SELECT kc.content FROM knowledge_chunks kc JOIN knowledge_sources ks "
                "ON ks.id = kc.source_id WHERE kc.course_id = ? AND ks.is_active = 1 "
                "AND ks.namespace IN (?, '') "
                "AND ks.source_type NOT IN ('transcript', 'txt')",
                (str(course_id), store.namespace),
            ).fetchall()
    except Exception:  # noqa: BLE001 — sin biblioteca no hay vocabulario, nunca un error
        return []
    return extract_vocabulary([row[0] for row in rows], limit)


# ── Cuota diaria recordada entre clases ───────────────────────────
def _quota_key_fingerprint(api_key: str | None = None) -> str:
    """Huella SHA-256 truncada de la clave efectiva (nunca guarda la clave)."""
    if api_key is None:
        from zoom2txt.config import load_gemini_api_key

        api_key = load_gemini_api_key()
    cleaned = str(api_key or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def _quota_row_matches(row: dict, current_fp: str) -> bool:
    row_fp = str(row.get("key_fp") or "").strip()
    if not row_fp:
        return True
    return bool(current_fp) and row_fp == current_fp


def exhausted_models(
    store, now: float | None = None, *, api_key: str | None = None
) -> set[str]:
    """Modelos cuya cuota diaria ya se agotó (no se gastan pedidos en ellos)."""
    now = time.time() if now is None else now
    current_fp = _quota_key_fingerprint(api_key)
    blocked = set()
    for row in store.list("gemini_quota"):
        if not _quota_row_matches(row, current_fp):
            continue
        if float(row.get("until", 0)) > now:
            blocked.add(row["id"])
    return blocked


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
        "gemini_quota",
        model,
        until=until,
        noted=now,
        key_fp=_quota_key_fingerprint(api_key),
    )


def active_ladder(use_fallback: bool = True) -> list[str]:
    return [MODEL, *FALLBACK_MODELS] if use_fallback else [MODEL]


def quota_available(store, use_fallback: bool = True, *, api_key: str | None = None) -> bool:
    ladder = active_ladder(use_fallback)
    return any(m not in exhausted_models(store, api_key=api_key) for m in ladder)


def quota_resume_time(
    store,
    use_fallback: bool = True,
    now: float | None = None,
    *,
    api_key: str | None = None,
) -> float:
    now = time.time() if now is None else now
    current_fp = _quota_key_fingerprint(api_key)
    ladder = active_ladder(use_fallback)
    rows = {
        row.get("id"): row
        for row in store.list("gemini_quota")
        if _quota_row_matches(row, current_fp)
    }
    untils: list[float] = []
    for model in ladder:
        row = rows.get(model)
        until = float(row.get("until", 0.0)) if row else 0.0
        if until <= now:
            return 0.0
        untils.append(until)
    return min(untils) if untils else 0.0


def clear_exhausted(store) -> int:
    """Borra todas las filas de cuota diaria del perfil y devuelve cuántas borró."""
    with store.connect() as db:
        cur = db.execute(
            "DELETE FROM records WHERE namespace=? AND kind=?",
            (store.namespace, "gemini_quota"),
        )
        return max(0, int(cur.rowcount))


# ── Orquestación por clase ────────────────────────────────────────
def _fmt(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def span_key(start: float, duration: float) -> str:
    return f"{start:.3f}+{duration:.3f}"


def _workspace_file(workspace: Path, name: object) -> Path | None:
    """Ruta relativa confinada estrictamente dentro de ``workspace``."""
    if not isinstance(name, str) or not name:
        return None
    rel = Path(name)
    if rel.is_absolute() or rel.drive:
        return None
    root = workspace.resolve()
    try:
        candidate = (root / rel).resolve()
    except OSError:
        return None
    if candidate == root or not candidate.is_relative_to(root):
        return None
    return candidate


def _read_verified_file(workspace: Path, entry: object, *, require_sha: bool = False) -> str | None:
    """Lee un archivo de tramo si existe en ``workspace`` y su sha256 (si aplica) coincide."""
    if not isinstance(entry, dict):
        return None
    path = _workspace_file(workspace, entry.get("file"))
    if path is None or not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    expected = entry.get("sha256")
    if require_sha and (not isinstance(expected, str) or not expected):
        return None
    if expected:
        if not isinstance(expected, str) or hashlib.sha256(data).hexdigest() != expected:
            return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _clear_pending(manifest: dict, clave: str) -> None:
    pending = manifest.get("pending")
    if isinstance(pending, dict):
        pending.pop(clave, None)
        if not pending:
            manifest.pop("pending", None)


# ── Marcas aproximadas, ensamblado y cierre común ─────────────────
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])(\s+)")
_TIME_MARK_TOKEN = re.compile(r"\[~\d+:\d{2}\]")


def spoken_word_count(text: str) -> int:
    """Cuenta palabras habladas ignorando los tokens de marca ``[~H:MM]``."""
    return len(_TIME_MARK_TOKEN.sub("", text).split())


def _speech_intervals(
    start: float, end: float, silences: list[tuple[float, float]] | list[list[float]]
) -> list[tuple[float, float]]:
    """Complemento de los silencios dentro de ``[start, end]``."""
    if end <= start:
        return []
    clipped = sorted(
        (max(float(start), float(a)), min(float(end), float(b)))
        for a, b in (silences or ())
        if float(b) > start and float(a) < end and float(b) > float(a)
    )
    intervals: list[tuple[float, float]] = []
    cursor = float(start)
    for a, b in clipped:
        if a > cursor:
            intervals.append((cursor, a))
        if b > cursor:
            cursor = b
    if cursor < end:
        intervals.append((cursor, float(end)))
    return intervals


def _project_speech_time(
    prev_words: int,
    total_words: int,
    start: float,
    duration: float,
    intervals: list[tuple[float, float]],
    total_speech: float,
) -> float:
    if total_words <= 0:
        return intervals[0][0] if intervals and total_speech > 0 else float(start)
    if total_speech <= 0:
        return float(start) + (prev_words * max(0.0, float(duration))) / total_words
    remaining = (prev_words * total_speech) / total_words
    for a, b in intervals:
        span = b - a
        if remaining < span:
            return a + remaining
        remaining -= span
    return intervals[-1][1]


def _format_time_mark(seconds: float) -> str:
    total_minutes = max(0, int(seconds // 60))
    hours, minutes = divmod(total_minutes, 60)
    return f"[~{hours}:{minutes:02d}]"


def time_marks(
    text: str,
    start: float,
    duration: float,
    silences: list[tuple[float, float]] | list[list[float]],
    every: float = TIME_MARK_SECONDS,
) -> str:
    """Inserta marcas aproximadas ``[~H:MM]`` por frase cada ``every`` segundos."""
    if not text or not text.strip():
        return text
    parts = _SENTENCE_SPLIT.split(text)
    sentences = parts[0::2]
    separators = parts[1::2]
    word_counts = [len(sentence.split()) for sentence in sentences]
    total_words = sum(word_counts)
    if total_words == 0:
        return text
    step = float(every) if every and every > 0 else float(TIME_MARK_SECONDS)
    intervals = _speech_intervals(start, start + duration, silences)
    total_speech = sum(b - a for a, b in intervals)
    out: list[str] = []
    prev_words = 0
    last_bucket: int | None = None
    for index, sentence in enumerate(sentences):
        sep = separators[index - 1] if index > 0 else ""
        if not sentence.strip():
            if sep:
                out.append(sep)
            out.append(sentence)
            continue
        t = _project_speech_time(prev_words, total_words, start, duration, intervals, total_speech)
        bucket = int(t // step)
        if last_bucket is None:
            if sep:
                out.append(sep)
            out.append(f"{_format_time_mark(t)} {sentence}")
            last_bucket = bucket
        elif bucket > last_bucket:
            out.append(f"\n\n{_format_time_mark(t)} {sentence}")
            last_bucket = bucket
        else:
            out.append(sep)
            out.append(sentence)
        prev_words += word_counts[index]
    return "".join(out)


@dataclass
class AssembledClass:
    text: str
    words: int
    warnings: list[str]
    quality_known: bool
    no_speech: bool
    stats: dict


def assemble_manifest(
    workspace: Path, manifest: dict, *, time_marks: bool = False
) -> AssembledClass | None:
    """Ensambla y verifica los tramos de un manifiesto, o devuelve None si está incompleto."""
    if not isinstance(manifest, dict):
        return None
    raw_pieces = manifest.get("pieces")
    done = manifest.get("done")
    if not isinstance(raw_pieces, list) or not raw_pieces or not isinstance(done, dict):
        return None
    workspace_path = Path(workspace)
    silences: list[tuple[float, float]] = []
    raw_silences = manifest.get("silences")
    if isinstance(raw_silences, list):
        for item in raw_silences:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    silences.append((float(item[0]), float(item[1])))
                except (TypeError, ValueError):
                    continue
    mark_fn = globals()["time_marks"]
    texts: list[str] = []
    warnings: list[str] = []
    piece_spans: list[dict] = []
    models_counter: Counter = Counter()
    total_words = 0
    quality_known = True
    any_sent = False
    for index, raw_piece in enumerate(raw_pieces):
        if not isinstance(raw_piece, (list, tuple)) or len(raw_piece) < 2:
            return None
        try:
            piece_start = float(raw_piece[0])
            piece_duration = float(raw_piece[1])
        except (TypeError, ValueError):
            return None
        entry = done.get(str(index))
        if not isinstance(entry, dict):
            return None
        raw_text = _read_verified_file(workspace_path, entry, require_sha=False)
        if raw_text is None:
            return None
        piece_text = raw_text.strip()
        piece_words = spoken_word_count(piece_text)
        if piece_text:
            if time_marks:
                piece_text = mark_fn(piece_text, piece_start, piece_duration, silences)
            texts.append(piece_text)
        total_words += piece_words
        raw_models = entry.get("models")
        entry_models = [str(m) for m in raw_models] if isinstance(raw_models, list) else []
        models_counter.update(entry_models)
        piece_spans.append(
            {
                "start": piece_start,
                "duration": piece_duration,
                "words": piece_words,
                "models": entry_models,
            }
        )
        if "warnings" not in entry or not isinstance(entry["warnings"], list):
            quality_known = False
        else:
            warnings.extend(entry["warnings"])
        sent_value = entry.get("sent")
        if True if sent_value is None else bool(sent_value):
            any_sent = True
    no_speech = total_words == 0 and not any_sent
    stats = {
        "pieces": len(raw_pieces),
        "models": dict(models_counter),
        "piece_spans": piece_spans,
        "words": total_words,
        "no_speech": no_speech,
        "quality_known": quality_known,
        "has_time_marks": bool(time_marks and total_words > 0),
        "warnings": list(warnings),
    }
    return AssembledClass(
        text="\n\n".join(texts),
        words=total_words,
        warnings=warnings,
        quality_known=quality_known,
        no_speech=no_speech,
        stats=stats,
    )


def assemble_cached(
    workspace: Path, *, expected_source: str = "", time_marks: bool = False
) -> AssembledClass | None:
    """Ensambla una clase desde ``workspace`` sin cliente ni red, o devuelve None."""
    workspace_path = Path(workspace)
    manifest_path = workspace_path / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    if expected_source and manifest.get("source") != expected_source:
        return None
    return assemble_manifest(workspace_path, manifest, time_marks=time_marks)


def write_transcript(transcripts_dir: Path, output_name: str, text: str) -> Path:
    """Guarda ``<nombre>_Para_NotebookLM.txt`` y respalda ``.previous`` si cambia."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("No se puede escribir una transcripción vacía.")
    folder = Path(transcripts_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{safe_name(output_name, 150)}_Para_NotebookLM.txt"
    data = (cleaned + "\n").encode("utf-8")
    if target.exists() and target.read_bytes() != data:
        atomic_write(target.with_name(target.name + ".previous"), target.read_bytes())
    atomic_write(target, data)
    return target


def finish_class(
    assembled: AssembledClass, output_name: str, transcripts_dir: Path, log: Log
) -> Path:
    """Valida que haya texto hablado y escribe el TXT final; nunca escribe un TXT vacío."""
    del log
    if assembled.words == 0:
        if assembled.no_speech:
            raise RuntimeError(
                "No se detectó voz en esta grabación (¿micrófono apagado o clase sin audio?). "
                "No se gastó cuota de Gemini; puedes omitirla desde Historial."
            )
        raise RuntimeError("Gemini no devolvió texto para esta clase. Se conserva el video.")
    return write_transcript(transcripts_dir, output_name, assembled.text)


def cleanup_workspace(workspace: Path, *, allowed_root: Path | None = None) -> None:
    """Elimina la carpeta de caché de tramos (tolera que no exista)."""
    if not workspace:
        return
    path = Path(workspace)
    resolved = path.resolve()
    if resolved == resolved.parent:
        return
    if allowed_root is not None:
        root = Path(allowed_root).resolve()
        if resolved == root or not resolved.is_relative_to(root):
            raise ValueError("La carpeta de trabajo está fuera de la caché permitida.")
    shutil.rmtree(path, ignore_errors=True)


class ClassTranscription:
    """Transcribe una clase completa con caché por trozo en ``workspace``
    (tramos de unos 45 min con Gemini Transcribe 1 y de 15 min o menos con el respaldo)."""

    def __init__(
        self,
        media: Path,
        workspace: Path,
        transcriber: GeminiTranscriber,
        log: Log,
        cancel=None,
        *,
        source_id: str = "",
        chunk_seconds: float = CHUNK_SECONDS,
        time_marks: bool = False,
    ):
        self.media = Path(media)
        self.workspace = Path(workspace)
        self.transcriber = transcriber
        if hasattr(transcriber, "max_generic_seconds"):
            transcriber.max_generic_seconds = GENERIC_MAX_SECONDS
        self.log = log
        self.cancel = cancel
        self.source_id = source_id or f"{self.media.name}:{self.media.stat().st_size}"
        self.chunk_seconds = chunk_seconds
        self.time_marks = bool(time_marks)
        self.assembled: AssembledClass | None = None
        self.manifest_path = self.workspace / "manifest.json"
        self.stats = {
            "requests": 0,
            "retries": 0,
            "splits": 0,
            "warnings": [],
            "rate_waits": 0,
            "models": {},
        }
        self._span_models: list[str] = []
        self._span_sent: bool = False
        self._manifest: dict = {}

    # Manifest ------------------------------------------------------
    def _load(self) -> dict:
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if data.get("source") != self.source_id or data.get("chunk_seconds") != self.chunk_seconds:
            return {}
        return data

    def _save(self, manifest: dict) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        atomic_write(self.manifest_path, json.dumps(manifest, ensure_ascii=False, indent=1))

    def has_progress(self) -> bool:
        data = self._load()
        return bool(data.get("done") or data.get("spans") or data.get("pending"))

    # Trabajo -------------------------------------------------------
    def _sound(self, start: float, end: float) -> float:
        quiet = getattr(self, "_quiet", None)
        return speech_seconds(start, end, quiet) if quiet is not None else -1.0

    def _done_valid(self, entry: object) -> bool:
        return (
            isinstance(entry, dict)
            and _read_verified_file(self.workspace, entry, require_sha=False) is not None
        )

    @staticmethod
    def _load_pending(pending: object, clave: str) -> tuple[ChunkResult, str] | None:
        if not isinstance(pending, dict):
            return None
        entry = pending.get(clave)
        if not isinstance(entry, dict):
            return None
        text = entry.get("text")
        problem = entry.get("problem")
        if not isinstance(text, str) or not isinstance(problem, str) or not problem:
            return None
        result = ChunkResult(
            text=text,
            finish=str(entry.get("finish") or ""),
            input_tokens=0,
            output_tokens=0,
            attempts=0,
            model=str(entry.get("model") or MODEL),
        )
        return result, problem

    def _save_pending(self, manifest: dict, clave: str, result: ChunkResult, problem: str) -> None:
        manifest.setdefault("pending", {})[clave] = {
            "text": result.text,
            "finish": result.finish,
            "model": result.model,
            "problem": problem,
        }
        self._save(manifest)

    def _split_has_saved_part(
        self, manifest: dict, halves: list, _seen: set[str] | None = None
    ) -> bool:
        """True si alguna mitad o subparte registrada está guardada en ``spans`` o ``pending``."""
        seen = set() if _seen is None else _seen
        spans = manifest.get("spans")
        pending = manifest.get("pending")
        splits = manifest.get("splits")
        for item in halves:
            if not (isinstance(item, (list, tuple)) and len(item) == 2):
                continue
            child_key = span_key(item[0], item[1])
            if child_key in seen:
                continue
            seen.add(child_key)
            if (
                isinstance(spans, dict)
                and child_key in spans
                and _read_verified_file(self.workspace, spans[child_key], require_sha=True)
                is not None
            ):
                return True
            if self._load_pending(pending, child_key) is not None:
                return True
            if isinstance(splits, dict) and child_key in splits:
                child_split = splits[child_key]
                child_halves = child_split.get("halves") if isinstance(child_split, dict) else None
                if isinstance(child_halves, list) and self._split_has_saved_part(
                    manifest, child_halves, seen
                ):
                    return True
        return False

    def _run_halves(self, halves: list[list[float]], label: str, depth: int) -> str:
        silences = getattr(self, "_silences", [])
        parts = [
            self._transcribe_span(
                a,
                d,
                speech_seconds(a, a + d, silences),
                label + suffix,
                depth + 1,
                self._sound(a, a + d),
            )
            for (a, d), suffix in zip(halves, ("a", "b"), strict=False)
        ]
        return "\n\n".join(t for t in parts if t)

    def _record_split_and_run(
        self, start: float, duration: float, label: str, depth: int, reason: str
    ) -> str:
        manifest = self._manifest
        clave = span_key(start, duration)
        half = duration / 2
        halves = [[start, half], [start + half, duration - half]]
        if reason == "calidad":
            _clear_pending(manifest, clave)
        manifest.setdefault("splits", {})[clave] = {"halves": halves, "reason": reason}
        self._save(manifest)
        text = self._run_halves(halves, label, depth)
        _clear_pending(manifest, clave)
        return text

    def _transcribe_span(
        self,
        start: float,
        duration: float,
        speech: float,
        label: str,
        depth: int = 0,
        sound: float = -1.0,
    ) -> str:
        # (a) Tramo en silencio (receso, actividad, cámara apagada): no se gasta cuota.
        if (0 <= sound < MIN_SOUND_SECONDS) or (sound < 0 and speech < MIN_SPEECH_SECONDS):
            self.stats["silent_pieces"] = self.stats.get("silent_pieces", 0) + 1
            self.log(f"[i] Tramo {label} ({_fmt(start)}): sin voz detectable; no se envía a Gemini.")
            return ""
        manifest = self._manifest
        clave = span_key(start, duration)
        # (b) Parte ya guardada y verificada en caché.
        spans = manifest.setdefault("spans", {})
        if depth >= 1 and clave in spans:
            entry = spans[clave]
            cached_text = _read_verified_file(self.workspace, entry, require_sha=True)
            if cached_text is not None:
                self.stats["warnings"].extend(entry.get("warnings") or [])
                if entry.get("sent"):
                    self._span_sent = True
                self._span_models.extend(entry.get("models") or [])
                return cached_text.strip()
        # (c) División ya registrada en el manifiesto.
        splits = manifest.setdefault("splits", {})
        if clave in splits:
            split_info = splits[clave]
            halves = split_info.get("halves") if isinstance(split_info, dict) else None
            reason = split_info.get("reason") if isinstance(split_info, dict) else ""
            valid_halves = (
                isinstance(halves, list)
                and len(halves) == 2
                and all(isinstance(h, (list, tuple)) and len(h) == 2 for h in halves)
            )
            if valid_halves and (
                reason == "calidad" or self._split_has_saved_part(manifest, halves)
            ):
                return self._run_halves(halves, label, depth)
            if reason == "respaldo" or not valid_halves:
                splits.pop(clave, None)
                self._save(manifest)
        # (d) División previa para el modelo de respaldo activo (≤23 min en 3.5 Transcribe, ≤15 min en Flash-Lite).
        ladder_fn = getattr(self.transcriber, "ladder", None)
        ladder = ladder_fn() if callable(ladder_fn) else []
        upcoming = ladder[0] if ladder else ""
        if upcoming:
            max_fn = getattr(self.transcriber, "max_seconds_for", None)
            upcoming_limit = (
                max_fn(upcoming)
                if callable(max_fn)
                else (GENERIC_MAX_SECONDS if "transcribe" not in upcoming else None)
            )
            if upcoming_limit is not None and duration > upcoming_limit and depth < 3:
                return self._record_split_and_run(start, duration, label, depth, "respaldo")
        # (e) Corte del audio, pedido, salvaguardas de «escaso» y mejor intento.
        warnings_before = len(self.stats["warnings"])
        audio = self.workspace / f"tramo_{label}.m4a"
        cut_audio(self.media, start, duration, audio, self.cancel)
        needs_fallback_split = False
        try:
            saved_pending = self._load_pending(manifest.get("pending"), clave)
            if saved_pending is not None:
                result, problem = saved_pending
                self._span_sent = True
            else:
                self._span_sent = True
                result = self.transcriber.transcribe(audio, self.log, self.cancel, seconds=duration)
                self.stats["requests"] += result.attempts
                problem = assess(result.text, speech, result.finish, sound)
                if problem == "escaso":
                    words = len(result.text.split())
                    voice = measure_voice_seconds(audio, self.cancel)
                    voice_text = f"{voice:.0f} s" if voice is not None else "sin medir"
                    sound_text = f"{sound:.0f} s" if sound >= 0 else "sin medir"
                    self.log(
                        f"[i] Tramo {label} ({_fmt(start)}): {words} palabras; "
                        f"voz en banda vocal {voice_text}; "
                        f"actividad −35 dB {speech:.0f} s; "
                        f"sonido −50 dB {sound_text}."
                    )
                    if not should_retry_sparse(words, result.finish, voice, result.model):
                        self.stats["sparse_skipped"] = self.stats.get("sparse_skipped", 0) + 1
                        note = (
                            f"tramo {_fmt(start)}–{_fmt(start + duration)}: "
                            "poca voz clara; no se repitió el pedido (revísalo)"
                        )
                        self.stats["warnings"].append(note)
                        self.log(f"[!] Revisa el {note}.")
                        problem = ""
            if problem:
                if saved_pending is None:
                    self._save_pending(manifest, clave, result, problem)
                self.stats["retries"] += 1
                self.log(
                    f"[i] Tramo {label} ({_fmt(start)}): salida {problem}; se repite el pedido."
                )
                retry = self.transcriber.transcribe(audio, self.log, self.cancel, seconds=duration)
                self.stats["requests"] += retry.attempts
                retry_problem = assess(retry.text, speech, retry.finish, sound)
                result, problem = pick_better_attempt(result, problem, retry, retry_problem)
        except FallbackNeedsSplit:
            if depth >= 3:
                raise
            needs_fallback_split = True
        finally:
            audio.unlink(missing_ok=True)
        if needs_fallback_split:
            return self._record_split_and_run(start, duration, label, depth, "respaldo")
        # (f) División por calidad ('vacío' o 'bucle').
        if problem in ("vacío", "bucle") and duration >= 2 * MIN_SPLIT_SECONDS and depth < 2:
            self.stats["splits"] += 1
            self.log(f"[i] Tramo {label}: se divide en dos mitades para transcribirlo bien.")
            return self._record_split_and_run(start, duration, label, depth, "calidad")
        # (g) Avisos de 'inventado' y de problemas restantes.
        self._span_models.append(result.model)
        if problem == "inventado":
            note = f"tramo {_fmt(start)}–{_fmt(start + duration)}: texto inventado sobre audio casi mudo"
            self.stats["warnings"].append(note)
            self.log(f"[!] {note[0].upper() + note[1:]}; se omite.")
            text = ""
        else:
            if problem:
                note = f"tramo {_fmt(start)}–{_fmt(start + duration)}: salida {problem}"
                self.stats["warnings"].append(note)
                kept = (
                    "se conserva el texto anterior a la repetición"
                    if problem == "bucle"
                    else "se conserva lo obtenido"
                )
                self.log(f"[!] Revisa el {note} ({kept}).")
            # Nunca se guarda un ciclo repetido: lo que quede de un bucle ya viene recortado.
            text = trim_loop(result.text)[0]
        # (h) Hoja de profundidad >= 1 guardada en caché.
        if depth >= 1:
            name = f"tramo_{label}.txt"
            data = text.encode("utf-8")
            atomic_write(self.workspace / name, data)
            leaf_warnings = list(self.stats["warnings"][warnings_before:])
            manifest.setdefault("spans", {})[clave] = {
                "file": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "words": len(text.split()),
                "models": [result.model],
                "sent": True,
                "warnings": leaf_warnings,
            }
            _clear_pending(manifest, clave)
            self._save(manifest)
        return text

    def run(self) -> str | None:
        manifest = self._load()
        if not manifest:
            report(self.log, STAGE_UPLOAD, None, "Analizando el audio…")
            self.log("[*] Analizando el audio de la clase (silencios y duración)…")
            duration, silences, *rest = analyze_audio(self.media, self.cancel)
            quiet = rest[0] if rest else None
            pieces = plan_pieces(duration, silences, self.chunk_seconds, quiet=quiet)
            manifest = {
                "source": self.source_id,
                "chunk_seconds": self.chunk_seconds,
                "model": getattr(self.transcriber, "model", MODEL),
                "duration": duration,
                "silences": [[round(a, 2), round(b, 2)] for a, b in silences],
                "quiet": [[round(a, 2), round(b, 2)] for a, b in quiet] if quiet is not None else None,
                "pieces": [p.as_list() for p in pieces],
                "done": {},
                "splits": {},
                "spans": {},
            }
            self._save(manifest)
        manifest.setdefault("done", {})
        manifest.setdefault("splits", {})
        manifest.setdefault("spans", {})
        self._manifest = manifest
        self._silences = [tuple(s) for s in manifest.get("silences", [])]
        quiet = manifest.get("quiet")
        self._quiet = [tuple(s) for s in quiet] if quiet is not None else None
        pieces = [Piece(*p) for p in manifest["pieces"]]
        total = len(pieces)
        resumed = sum(1 for i in range(total) if self._done_valid(manifest["done"].get(str(i))))
        self.log(
            f"[*] Transcripción con Gemini: {total} tramos de hasta "
            f"{int(self.chunk_seconds // 60)} min"
            + (f"; {resumed} ya estaban listos." if resumed else ".")
        )
        started = time.monotonic()
        for index, piece in enumerate(pieces):
            key = str(index)
            if self._done_valid(manifest["done"].get(key)):
                continue
            if self.cancel is not None and self.cancel.is_set():
                return None
            report(
                self.log,
                STAGE_CAPTIONS,
                index / total,
                f"Tramo {index + 1} de {total} · {_fmt(piece.start)}–{_fmt(piece.start + piece.duration)}",
            )
            before = getattr(self.transcriber, "rate_waits", 0)
            warnings_before = len(self.stats["warnings"])
            self._span_models = []
            self._span_sent = False
            text = self._transcribe_span(
                piece.start, piece.duration, piece.speech, f"{index + 1:02d}", 0, piece.sound
            )
            self.stats["rate_waits"] += getattr(self.transcriber, "rate_waits", 0) - before
            name = f"tramo_{index + 1:02d}.txt"
            data = text.encode("utf-8")
            atomic_write(self.workspace / name, data)
            used = sorted(set(self._span_models))
            piece_warnings = list(self.stats["warnings"][warnings_before:])
            manifest["done"][key] = {
                "file": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "words": len(text.split()),
                "models": used,
                "start": piece.start,
                "end": piece.start + piece.duration,
                "sent": self._span_sent,
                "warnings": piece_warnings,
            }
            _clear_pending(manifest, span_key(piece.start, piece.duration))
            self._save(manifest)
            label = " + ".join(MODEL_LABELS.get(m, m) for m in used)
            self.log(f"[+] Tramo {index + 1}/{total} listo · {len(text.split())} palabras · {label}.")
        report(self.log, STAGE_CAPTIONS, 1.0, f"{total} tramos listos")
        assembled = assemble_manifest(self.workspace, manifest, time_marks=self.time_marks)
        if assembled is None:
            raise RuntimeError("La caché de tramos quedó incompleta; vuelve a intentarlo.")
        self.assembled = assembled
        self.stats["seconds"] = round(time.monotonic() - started, 1)
        self.stats.update(assembled.stats)
        self.stats["warnings"] = list(assembled.warnings)
        return assembled.text

    def cleanup(self) -> None:
        cleanup_workspace(self.workspace)


def transcribir_con_gemini(
    media: Path,
    output_name: str,
    transcripts_dir: Path,
    workspace: Path,
    api_key: str,
    log: Log,
    cancel=None,
    *,
    source_id: str = "",
    vocabulary: list[str] | None = None,
    transcriber: GeminiTranscriber | None = None,
    store=None,
    use_fallback: bool = True,
    time_marks: bool = False,
    cleanup: bool = True,
) -> tuple[Path | None, dict]:
    """Transcribe ``media`` y guarda ``<nombre>_Para_NotebookLM.txt``.

    Con ``store`` recuerda entre clases qué modelo agotó su cuota diaria.
    Devuelve (ruta, estadísticas). Ruta None si se pausó."""
    if transcriber is None:
        transcriber = GeminiTranscriber(
            api_key,
            vocabulary=vocabulary,
            fallback_model=FALLBACK_MODEL if use_fallback else None,
            exhausted=exhausted_models(store, api_key=api_key) if store is not None else None,
            on_exhausted=(
                (lambda model, seconds: remember_exhausted(store, model, seconds, api_key=api_key))
                if store is not None
                else None
            ),
        )
    job = ClassTranscription(
        media,
        workspace,
        transcriber,
        log,
        cancel,
        source_id=source_id,
        time_marks=time_marks,
    )
    text = job.run()
    if text is None or job.assembled is None:
        return None, job.stats
    assembled = job.assembled
    target = finish_class(assembled, output_name, transcripts_dir, log)
    job.stats["words"] = assembled.words
    models = " + ".join(
        f"{MODEL_LABELS.get(m, m)} ×{n}" for m, n in sorted(job.stats.get("models", {}).items())
    )
    log(
        f"[+] Transcripción de Gemini guardada: {target.name} · {assembled.words} palabras · "
        f"{job.stats.get('pieces', 0)} tramos"
        + (f" · {models}" if models else "")
        + (f" · {job.stats['retries']} reintentos" if job.stats["retries"] else "")
    )
    if cleanup:
        job.cleanup()
    return target, job.stats
