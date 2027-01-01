"""Tiempos por palabra: párrafos con su minuto, huecos por reparar y subtítulos.

Gemini Transcribe 1 devuelve cuándo empieza y termina cada palabra (medido el
30-dic-2026 con audio de inicio conocido: error mediano de 0,12 s). Con eso la app
puede hacer dos cosas que antes no podía:

* poner en el TXT el minuto real de cada párrafo, no uno estimado;
* descubrir que el modelo se saltó una parte: hay voz en el audio y ninguna palabra
  en ese rato. En las pruebas, un pedido de 46 minutos con tiempos perdió siempre
  los últimos 7 sin avisar.

Los respaldos no dan tiempos: sus palabras se reparten sobre los ratos con voz y sus
marcas llevan «~». Todos los tiempos están en segundos desde el inicio de la clase."""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from typing import NamedTuple

# Un hueco se vuelve a pedir si dura esto y contiene al menos esta voz.
GAP_SECONDS = 20.0
GAP_SPEECH_SECONDS = 15.0
PARAGRAPH_SECONDS = 75.0
PARAGRAPH_MAX_SECONDS = 150.0
PAUSE_SECONDS = 4.0
PAUSE_MIN_WORDS = 25
# Una «palabra» dentro de un silencio casi absoluto así de largo no la dijo nadie.
SILENT_SECONDS = 2.0
SILENT_MARGIN = 0.4
WORD_SECONDS = 10.0  # nadie tarda más en decir una: un final absurdo taparía un hueco
MISPLACED_SHARE = 0.1  # con más palabras que esto fuera de lugar, los tiempos no sirven
MARK = re.compile(r"\[~?\d+:\d{2}\]")
MARK_SECONDS = 300.0  # cada cuánto se marca un texto cuyos tiempos se estiman

Span = tuple[float, float]


class Word(NamedTuple):
    start: float
    end: float
    text: str


def speech_between(start: float, end: float, silences: list[Span]) -> float:
    """Segundos con voz entre dos instantes."""
    quiet = sum(max(0.0, min(end, b) - max(start, a)) for a, b in silences)
    return max(0.0, (end - start) - quiet)


def _seconds(value) -> float | None:
    """«12.340s», 12.34 o un timedelta, en segundos."""
    if hasattr(value, "total_seconds"):
        return float(value.total_seconds())
    try:
        seconds = float(str(value).strip().removesuffix("s"))
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) else None


def read_words(transcriptions: list) -> list[Word] | None:
    """Palabras con su tiempo, o None si a alguna parte del texto le faltan."""
    words: list[Word] = []
    for part in transcriptions:
        items = getattr(part, "words", None)
        text = str(getattr(part, "text", "") or "")
        if not isinstance(items, list | tuple):
            if text.strip():
                return None
            continue
        part_words: list[Word] = []
        for item in items:
            start, end = _seconds(item.start_offset), _seconds(item.end_offset)
            if start is None:  # Google omite el cero, y a veces el tiempo de alguna palabra
                previous = part_words or words
                start = previous[-1].end if previous else 0.0
            token = " ".join(str(item.word or "").split())
            if token:
                part_words.append(Word(start, max(start, end or start), token))
        # Si el texto trae más de lo que dicen sus palabras, no se puede confiar en ellas.
        if len(text.split()) > 1.1 * len(part_words) + 3:
            return None
        words.extend(part_words)
    return words or None


def _in_order(values: list[float]) -> set[int]:
    """Posiciones de la serie creciente más larga. Las que quedan fuera están mal puestas."""
    tops: list[float] = []  # en qué valor termina la mejor serie de cada largo
    last: list[int] = []  # y en qué posición
    before: list[int] = []
    for position, value in enumerate(values):
        length = bisect_right(tops, value)
        before.append(last[length - 1] if length else -1)
        tops[length : length + 1] = [value]
        last[length : length + 1] = [position]
    kept = set()
    position = last[-1] if last else -1
    while position >= 0:
        kept.add(position)
        position = before[position]
    return kept


def tidy(words: list[Word], duration: float) -> list[Word] | None:
    """Los mismos tiempos, en orden y dentro del audio; None si vinieron demasiado revueltos.

    Una palabra fuera de lugar se pone justo después de la anterior. Si se creyera su tiempo,
    parecería que falta un rato de clase, o se perdería al juntar las partes."""
    in_place = _in_order([word.start for word in words])
    in_place = {i for i in in_place if -1.0 <= words[i].start <= duration + 1.0}
    if len(words) - len(in_place) > MISPLACED_SHARE * len(words):
        return None
    latest = max(0.0, duration - 0.01)  # el final exacto ya es del tramo siguiente
    tidied: list[Word] = []
    for position, word in enumerate(words):
        start, end = word.start, word.end
        if position not in in_place:
            start = end = tidied[-1].end if tidied else 0.0
        earliest = tidied[-1].start if tidied else 0.0
        start = min(max(start, earliest), latest)
        tidied.append(Word(start, min(max(start, end), start + WORD_SECONDS, duration), word.text))
    return tidied


def plain_text(words: list[Word]) -> str:
    return " ".join(w.text for w in words)


def shift(words: list[Word], offset: float) -> list[Word]:
    return [Word(w.start + offset, w.end + offset, w.text) for w in words]


def drop_silent_words(words: list[Word], quiet: list[Span]) -> list[Word]:
    """Quita lo que el modelo «oyó» donde no hay ningún sonido (por ejemplo, la lista de
    vocabulario recitada sobre el silencio inicial)."""
    holes = [(a + SILENT_MARGIN, b - SILENT_MARGIN) for a, b in quiet if b - a >= SILENT_SECONDS]
    if not holes:
        return words
    kept = []
    index = 0
    for word in words:
        while index < len(holes) and holes[index][1] <= word.start:
            index += 1
        inside = index < len(holes) and holes[index][0] <= word.start and word.end <= holes[index][1]
        if not inside:
            kept.append(word)
    return kept


def find_gaps(words: list[Word], start: float, end: float, silences: list[Span]) -> list[Span]:
    """Ratos con voz de los que no volvió ninguna palabra."""
    gaps = []
    cursor = start
    for word in [*words, Word(end, end, "")]:
        if (
            word.start - cursor >= GAP_SECONDS
            and speech_between(cursor, word.start, silences) >= GAP_SPEECH_SECONDS
        ):
            gaps.append((cursor, word.start))
        cursor = max(cursor, word.end)
    return gaps


def _ends_sentence(text: str) -> bool:
    return text.rstrip("\"'»”’)]").endswith((".", "?", "!", "…"))


def paragraphs(words: list[Word]) -> list[list[Word]]:
    """Corta al terminar una frase: cada ~75 s, o antes si hubo una pausa larga."""
    groups: list[list[Word]] = []
    current: list[Word] = []
    for word in words:
        if current:
            elapsed = word.start - current[0].start
            pause = word.start - current[-1].end
            long_pause = pause >= PAUSE_SECONDS and (
                len(current) >= PAUSE_MIN_WORDS or pause >= GAP_SECONDS
            )
            closed = _ends_sentence(current[-1].text)
            if (closed and (elapsed >= PARAGRAPH_SECONDS or long_pause)) or (
                elapsed >= PARAGRAPH_MAX_SECONDS
            ):
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)
    return groups


def mark(seconds: float, exact: bool = True) -> str:
    """Marca de tiempo del TXT: ``[1:05]`` exacta, ``[~1:05]`` aproximada."""
    minutes = max(0, int(seconds // 60))
    return f"[{'' if exact else '~'}{minutes // 60}:{minutes % 60:02d}]"


def render(words: list[Word], marks: bool = True) -> str:
    """Texto en párrafos, cada uno con su minuto exacto si ``marks``."""
    lines = []
    last = ""
    for group in paragraphs(words):
        label = mark(group[0].start)
        text = plain_text(group)
        lines.append(f"{label} {text}" if marks and label != last else text)
        last = label
    return "\n\n".join(lines)


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")


def _speech_intervals(start: float, end: float, silences: list[Span]) -> list[Span]:
    """Ratos con voz: lo que queda entre ``start`` y ``end`` al quitar los silencios."""
    intervals = []
    cursor = start
    for a, b in sorted(silences):
        if b <= start or a >= end:
            continue
        if a > cursor:
            intervals.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < end:
        intervals.append((cursor, end))
    return intervals or [(start, end)]


def approximate_marks(
    text: str, start: float, duration: float, silences: list[Span], every: float = MARK_SECONDS
) -> str:
    """Marcas ``[~H:MM]`` estimadas para un texto sin tiempos: sus palabras se reparten
    sobre los ratos con voz y se marca la primera frase de cada ``every`` segundos."""
    sentences = [s for s in _SENTENCE_SPLIT.split(text.strip()) if s]
    total = sum(len(s.split()) for s in sentences)
    if not total:
        return text
    intervals = _speech_intervals(start, start + duration, silences)
    speech = sum(b - a for a, b in intervals)

    def moment(spoken: int) -> float:
        remaining = spoken * speech / total
        for a, b in intervals:
            if remaining < b - a:
                return a + remaining
            remaining -= b - a
        return intervals[-1][1]

    blocks: list[str] = []
    last = None
    spoken = 0
    for sentence in sentences:
        at = moment(spoken)
        if last is None or int(at // every) > last:
            blocks.append(f"{mark(at, exact=False)} {sentence}")
            last = int(at // every)
        else:
            blocks[-1] += f" {sentence}"
        spoken += len(sentence.split())
    return "\n\n".join(blocks)


def spoken_words(text: str) -> int:
    """Palabras dichas: las marcas de tiempo no cuentan."""
    return len(MARK.sub("", text).split())


# ── Subtítulos ────────────────────────────────────────────────────
CUE_SECONDS = 6.0
CUE_CHARS = 84


def _clock(seconds: float) -> str:
    millis = max(0, round(seconds * 1000))
    return (
        f"{millis // 3_600_000:02d}:{millis // 60_000 % 60:02d}:"
        f"{millis // 1000 % 60:02d},{millis % 1000:03d}"
    )


def to_srt(words: list[Word]) -> str:
    """Subtítulos .srt: frases cortas, de hasta 6 segundos y dos líneas."""
    cues: list[list[Word]] = []
    current: list[Word] = []
    for word in words:
        if current and (
            word.end - current[0].start > CUE_SECONDS
            or word.start - current[-1].end > 1.5
            or len(plain_text(current)) + len(word.text) >= CUE_CHARS
            or (_ends_sentence(current[-1].text) and len(current) >= 6)
        ):
            cues.append(current)
            current = []
        current.append(word)
    if current:
        cues.append(current)
    blocks = []
    for number, cue in enumerate(cues, 1):
        text = plain_text(cue)
        if len(text) > CUE_CHARS // 2:
            middle = min(
                (i for i, char in enumerate(text) if char == " "),
                key=lambda i: abs(i - len(text) / 2),
                default=0,
            )
            text = f"{text[:middle]}\n{text[middle + 1 :]}" if middle else text
        following = cues[number][0].start if number < len(cues) else cue[-1].end + 1
        end = min(max(cue[-1].end, cue[0].start + 1.0), max(following, cue[0].start + 0.2))
        blocks.append(f"{number}\n{_clock(cue[0].start)} --> {_clock(end)}\n{text}\n")
    return "\n".join(blocks)
