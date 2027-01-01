"""¿Se puede confiar en lo que devolvió el modelo? Repeticiones, inventos y restos.

Solo funciones puras sobre texto: ni red, ni archivos."""

from __future__ import annotations

import re
from collections import Counter

MIN_WORDS_PER_SPEECH_MINUTE = 35
# Nadie habla más de ~4,5 palabras por segundo de sonido: si un tramo trae más,
# el modelo inventó texto (visto en pruebas reales con Flash-Lite sobre silencio).
MAX_WORDS_PER_SOUND_SECOND = 4.5
MIN_INVENTED_WORDS = 40
# Con menos sonido que esto, un texto largo es inventado aunque además se repita.
MIN_REAL_SOUND_SECONDS = 30.0
# Repeticiones quitadas a mitad del texto: a partir de aquí conviene pedir de nuevo.
LOOP_WORDS_TO_RETRY = 60
MIN_SPARSE_WORDS = 15

LOOP_MARK = "LOOP_TRIMMED"
PROBLEM_TEXT = {
    "escaso": "llegó poco texto para lo que se habla",
    "bucle": "Gemini se quedó repitiendo una frase",
    "vacío": "no llegó ningún texto",
    "inventado": "llegó texto que no corresponde al audio",
}


# ── Repeticiones ──────────────────────────────────────────────────
def looks_looped(text: str, n: int = 8) -> bool:
    words = text.split()
    if len(words) < n * 6:
        return False
    grams = Counter(tuple(words[i : i + n]) for i in range(len(words) - n + 1))
    count = grams.most_common(1)[0][1]
    return count >= 6 and count * n >= 0.15 * len(words)


def find_loops(
    words: list[str], n: int = 6, cycles: int = 3, min_span: int = 30
) -> list[tuple[int, int]]:
    """Rangos ``[a, b)`` que solo repiten lo anterior; la primera vuelta no se incluye.

    Hay bucle cuando un ciclo completo se repite al menos ``cycles`` veces seguidas y
    cubre ``min_span`` palabras. Lo que viene después del bucle no se toca."""
    plain = [w.casefold().strip(".,;:!?¿¡\"'«»()") or w for w in words]
    loops: list[tuple[int, int]] = []
    seen: dict[tuple[str, ...], int] = {}
    i = 0
    while i + n <= len(plain):
        gram = tuple(plain[i : i + n])
        first = seen.get(gram)
        if first is not None:
            period = i - first
            # Ciclos cortos («¿Es un? ¿Es un?…») exigen más vueltas para sumar min_span.
            needed = period * max(cycles, -(-min_span // period))
            end = first + period
            while end < len(plain) and plain[end] == plain[end - period]:
                end += 1
            if end - first >= needed:
                loops.append((first + period, end))
                seen.clear()
                i = end
                continue
        seen[gram] = i
        i += 1
    return loops


_WORD = re.compile(r"\S+")


def trim_loop(text: str) -> tuple[str, int]:
    """Deja una sola vuelta de cada bucle. Devuelve (texto, palabras descartadas)."""
    spans = [m.span() for m in _WORD.finditer(text)]
    loops = find_loops([text[a:b] for a, b in spans])
    for a, b in reversed(loops):
        text = text[: spans[a - 1][1]] + text[spans[b - 1][1] :]
    return (text.rstrip() if loops else text), sum(b - a for a, b in loops)


def loop_needs_retry(total_words: int, loops: list[tuple[int, int]]) -> bool:
    """True si el modelo terminó repitiéndose o perdió un buen rato haciéndolo."""
    if not loops:
        return False
    dropped = sum(b - a for a, b in loops)
    return loops[-1][1] >= total_words - 3 or dropped >= LOOP_WORDS_TO_RETRY


# ── Diagnóstico ───────────────────────────────────────────────────
def assess(text: str, speech: float, finish: str, sound: float = -1.0) -> str:
    """'' si el tramo parece bien; si no, el motivo (las claves de ``PROBLEM_TEXT``)."""
    words = len(text.split())
    looped = "MAX_TOKENS" in finish or LOOP_MARK in finish or looks_looped(text)
    if sound >= 0 and words > max(MIN_INVENTED_WORDS, sound * MAX_WORDS_PER_SOUND_SECOND):
        # Más palabras de las que caben en el sonido. Si además se repetía y sí hay
        # audio, el problema es la repetición: el resto del texto todavía sirve.
        if not (looped and sound >= MIN_REAL_SOUND_SECONDS):
            return "inventado"
    if looped:
        return "bucle"
    if words == 0:
        return "vacío" if speech >= 20 else ""
    if speech >= 120 and words / (speech / 60) < MIN_WORDS_PER_SPEECH_MINUTE:
        return "escaso"
    return ""


def ended_well(finish: str) -> bool:
    """¿Google terminó de responder? Una respuesta cortada, bloqueada o en bucle puede traer
    menos texto del que se dijo."""
    return "STOP" in finish and LOOP_MARK not in finish


def sparse_is_plausible(words: int, finish: str, voice: float | None, model: str) -> bool:
    """¿Un texto escaso se explica porque casi no hay voz clara? (Entonces no se repite.)"""
    if "transcribe" not in (model or "") or "STOP" not in str(finish):
        return False
    if words < MIN_SPARSE_WORDS or voice is None:
        return False
    return voice < 120 or words / (voice / 60) >= MIN_WORDS_PER_SPEECH_MINUTE


# ── Limpieza ──────────────────────────────────────────────────────
_TIMESTAMP_LINE = re.compile(r"^\s*[\[(]?\d{1,2}:\d{2}(?::\d{2})?[\])]?\s*[-–:]?\s*")
_SPEAKER = re.compile(
    r"^\s*\**(?:profesor|profesora|alumno|alumna|estudiante|hablante \d+)\**\s*:\s*", re.I
)


def clean_generic_output(text: str) -> str:
    """Quita lo que un modelo general a veces agrega: títulos, negritas, tiempos, hablantes."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            lines.append("")
        elif not line.startswith("#") and not line.lower().startswith(
            ("transcripción", "aquí tienes")
        ):
            lines.append(_SPEAKER.sub("", _TIMESTAMP_LINE.sub("", line)).replace("**", ""))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_VOCAB_TOKEN = re.compile(r"[0-9A-Za-zÁÉÍÓÚáéíóúÜüÑñ]+")


def strip_vocabulary_echo(text: str, vocabulary: list[str] | None) -> tuple[str, bool]:
    """Elimina el prefijo cuando Transcribe recita ``custom_vocabulary`` sobre silencio inicial.

    En pruebas reales con ``gemini-transcribe-1``, un silencio largo al inicio de un tramo
    puede provocar que el modelo emita la lista de vocabulario al comienzo de la salida.
    Solo recorta cuando al menos 4 palabras iniciales (o la lista completa si tiene 3+
    palabras) coinciden exactamente en orden con los términos enviados."""
    if not text or not vocabulary:
        return text, False
    vocab_words = [
        token.lower() for term in vocabulary for token in _VOCAB_TOKEN.findall(str(term or ""))
    ]
    spans = list(_VOCAB_TOKEN.finditer(text))
    if len(vocab_words) < 3 or len(spans) < 3:
        return text, False
    matched = 0
    limit = min(len(vocab_words), len(spans))
    while matched < limit and spans[matched].group(0).lower() == vocab_words[matched]:
        matched += 1
    if matched < min(len(vocab_words), 4):
        return text, False
    return text[spans[matched - 1].end() :].lstrip(" \t\r\n.,;:!?-–—/").strip(), True
