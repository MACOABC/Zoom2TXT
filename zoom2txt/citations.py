"""Las citas de una respuesta: la frase exacta de tus fuentes que respalda cada afirmación.

El modelo cita trozos de unas 650 palabras. Aquí se busca, dentro del trozo, la frase que más se
parece a lo que afirma la respuesta: esa es la que se muestra y se resalta en el lector."""

from __future__ import annotations

import re
from collections import Counter

from zoom2txt.context import Passage
from zoom2txt.search import key_words, root

_MARKER = re.compile(r"( ?)\[(\d{1,3}(?:\s*(?:[,;–-]|\by\b)\s*\d{1,3})*)\]")
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]+`", re.S)
_BREAK = re.compile(r"(?<=[.!?…])\s+|\n\s*\n")
_TOKEN = re.compile(r"\S+")
_TIME_MARK = re.compile(r"\s*\[~?\d{1,2}:\d{2}(?::\d{2})?\]\s*")
QUOTE_WORDS = 6  # una frase más corta («¿Me explico?») se completa con la de al lado
LONG_WORDS = 40  # lo que no tiene puntos se corta cada tantas palabras
BEFORE, AFTER = 260, 420  # letras que acompañan a la frase al mostrarla


def cite(answer: str, passages: list[Passage]) -> tuple[str, list[dict]]:
    """La respuesta con sus citas numeradas en orden de aparición, y qué respalda cada una. Un
    número que no corresponde a ningún pasaje se quita."""
    by_number = {passage.number: passage for passage in passages}
    code = [match.span() for match in _CODE.finditer(answer)]
    citations: list[dict] = []
    known: dict[tuple[int, int], int] = {}  # (pasaje, comienzo de la frase) → número de cita
    parts = []
    done = 0
    for marker in _MARKER.finditer(answer):
        if any(start <= marker.start() < end for start, end in code):
            continue  # «lista[1]» en un ejemplo de código no es una cita
        claim = _claim(answer[: marker.start()])
        numbers = []
        for passage in filter(None, map(by_number.get, _numbers(marker[2]))):
            start, end = (0, 0) if passage.quoted else _quote(passage.text, *claim)
            place = (passage.number, start)
            if place not in known:
                known[place] = len(citations) + 1
                citations.append(citation(passage, start, end, known[place]))
            numbers.append(known[place])
        shown = "".join(f"[{number}]" for number in dict.fromkeys(numbers))
        parts += [answer[done : marker.start()], marker[1] + shown if shown else ""]
        done = marker.end()
    return "".join([*parts, answer[done:]]), citations


def cite_item(claim: str, passage: Passage, number: int) -> dict:
    """La cita de una tarjeta o de una pregunta de simulacro."""
    return citation(passage, *_quote(passage.text, claim), number)


def locate(claim: str, passage: Passage) -> dict:
    """La frase del pasaje que respalda eso, lo que la rodea y en qué minuto o página está."""
    return _excerpt(passage, *_quote(passage.text, claim))


def without_marks(text: str) -> str:
    """El texto sin sus citas, para que un número viejo no se confunda con uno nuevo."""
    return _MARKER.sub("", text)


def _numbers(listed: str) -> list[int]:
    """«2, 5-7» → 2, 5, 6 y 7."""
    numbers = []
    for part in re.split(r"[,;]|\by\b", listed):
        first, *rest = map(int, re.findall(r"\d+", part))
        last = rest[-1] if rest else first
        numbers += range(first, last + 1) if first <= last <= first + 12 else [first, last]
    return numbers


def _claim(before: str) -> tuple[str, str]:
    """La frase que termina en una cita y lo que la precede en su línea, que ayuda a ubicarla si
    es muy corta («Es obligatorio»)."""
    lines = [line for line in without_marks(before).splitlines() if line.strip()] or [""]
    *earlier, claim = re.split(r"(?<=[.!?…])\s+", lines[-1].strip())
    return claim, " ".join(earlier)


def _sentences(text: str) -> list[tuple[int, int, int]]:
    """(comienzo, final, párrafo) de cada frase."""
    found = []
    start = paragraph = 0
    for stop in [*_BREAK.finditer(text), None]:
        end = stop.start() if stop else len(text)
        mark = _TIME_MARK.match(text, start, end)
        tokens = [match.span() for match in _TOKEN.finditer(text, mark.end() if mark else start, end)]
        for i in range(0, len(tokens), LONG_WORDS):
            group = tokens[i : i + LONG_WORDS]
            found.append((group[0][0], group[-1][1], paragraph))
        if stop:
            start = stop.end()
            paragraph += stop[0].count("\n") > 1
    return found


def _points(claim: str, sentences: list[str]) -> list[float]:
    """Cuánto comparte cada frase con lo que se afirma. Una palabra que aparece en pocas frases
    vale más que una que está en todas."""
    wanted = set(map(root, key_words(claim)))
    shared = [wanted & set(map(root, key_words(sentence))) for sentence in sentences]
    seen_in = Counter(word for found in shared for word in found)
    return [sum(1 / seen_in[word] for word in found) for found in shared]


def _quote(text: str, claim: str, around: str = "") -> tuple[int, int]:
    """Comienzo y final de la frase que mejor respalda la afirmación. Lo que la rodea en la
    respuesta solo decide entre frases que calzan igual."""
    sentences = _sentences(text)
    if not sentences:
        return 0, len(text)
    texts = [text[start:end] for start, end, _ in sentences]
    scores = list(zip(_points(claim, texts), _points(around, texts), strict=True))
    first = last = max(range(len(scores)), key=scores.__getitem__)
    while len(text[sentences[first][0] : sentences[last][1]].split()) < QUOTE_WORDS:
        beside = [
            i
            for i in (last + 1, first - 1)
            if 0 <= i < len(sentences) and sentences[i][2] == sentences[first][2]
        ]
        if not beside:
            break
        best = max(beside, key=scores.__getitem__)
        first, last = min(first, best), max(last, best)
    return sentences[first][0], sentences[last][1]


def citation(passage: Passage, start: int, end: int, number: int) -> dict:
    """Lo que se guarda con la respuesta para mostrar la cita y abrir la fuente en ese lugar."""
    source = passage.source
    return {
        "n": number,
        "source_id": source["id"],
        "course_id": source["course_id"],
        "course_name": source["course_name"],
        "source_title": source["title"],
        "source_type": source["source_type"],
        "path": source["file_path"],
        **(passage.quoted or _excerpt(passage, start, end)),
    }


def _excerpt(passage: Passage, start: int, end: int) -> dict:
    text = passage.text
    opening = 0 if start <= BEFORE else text.index(" ", start - BEFORE) + 1
    closing = len(text) if end + AFTER >= len(text) else max(end, text.rfind(" ", end, end + AFTER))
    return {
        "locator": passage.place(start),
        "quote": text[start:end],
        "snippet": ("… " if opening else "") + text[opening:closing] + (" …" if closing < len(text) else ""),
    }
