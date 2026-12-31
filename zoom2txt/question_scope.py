"""Entiende a qué clases se refiere una pregunta («semanas 10, 11 y 12», «la última clase» o «la
clase del 24 de noviembre») y si pide un panorama o algo concreto.

Con muchas fuentes marcadas, buscar palabras sueltas no responde esas preguntas: hay que leer justo
esas clases. Todo se decide con el texto y los nombres de las fuentes, sin llamar a ningún modelo."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from zoom2txt.search import key_words

MAX_WEEK = 20

_NUMBER_WORDS = {
    "uno": 1, "una": 1, "primera": 1, "dos": 2, "segunda": 2, "tres": 3, "tercera": 3,
    "cuatro": 4, "cuarta": 4, "cinco": 5, "quinta": 5, "seis": 6, "sexta": 6, "siete": 7,
    "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14,
    "quince": 15, "dieciséis": 16, "dieciseis": 16,
}  # fmt: skip
_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
            "septiembre setiembre", "octubre", "noviembre", "diciembre",
        ),
        start=1,
    )
    for name in names.split()
}  # fmt: skip

_NUM = r"(?:\d{1,2}(?!\d)|" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")"
_JOIN = r"\s*(?:,\s*(?:y|e|o)?|\by\b|\be\b|\bo\b|&|\+|-|–|\bal?\b|\bhasta\b)\s*(?:las?\s+)?(?:semanas?\s+)?"
_WEEKS = re.compile(rf"\b(?:semanas?|sem\.?)\s*(?:n[°º.]\s*)?({_NUM}(?:{_JOIN}{_NUM})*)\b", re.I)
# «S9» solo cuenta si habla de clases o viene en lista: «S3 de AWS» no es una semana.
_SHORT_WEEK = re.compile(r"\bS(\d{1,2})\b")
_SHORT_CONTEXT = re.compile(
    r"\b(?:clases?|sesi[oó]n(?:es)?|material(?:es)?|transcripci[oó]n(?:es)?|resum\w*|temas?)\s+"
    r"(?:de\s+)?(?:la\s+)?S\d{1,2}\b",
    re.I,
)
_ORDINAL_WEEK = re.compile(
    r"\b(primera|segunda|tercera|cuarta|quinta|sexta)\s+semana\b", re.I
)
_RANGE = re.compile(rf"({_NUM})\s*(?:-|–|\bal?\b|\bhasta\b)\s*(?:las?\s+)?(?:semanas?\s+)?({_NUM})", re.I)
_LATEST = re.compile(
    rf"\b(?:las?\s+)?(?:últimas?|ultimas?|más\s+recientes?|mas\s+recientes?)\s+(?:({_NUM})\s+)?"
    r"(?:clases?|sesi[oó]n(?:es)?|grabaci[oó]n(?:es)?|semanas?)\b"
    r"|\b(?:clase|sesi[oó]n)\s+(?:pasada|anterior|más\s+reciente|mas\s+reciente)\b",
    re.I,
)
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})\s+de\s+({'|'.join(_MONTHS)})\b", re.I)
_SLASH_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_SOURCE_WEEK = re.compile(r"(?:semana|sem)[\s_-]*0*(\d{1,2})(?!\d)", re.I)


_FOLLOW_UP = re.compile(
    r"^(y|pero|entonces|adem[aá]s|tambi[eé]n|o sea)\b|"
    r"\b(eso|esto|esa|ese|aquello|lo anterior|lo mismo|ah[ií]|al respecto|"
    r"dame m[aá]s|expl[ií]ca(lo|me)? (m[aá]s|mejor)|(un|otro) ejemplo|"
    r"m[aá]s detalle|profundiza|contin[uú]a|sigue)\b",
    re.I,
)
_BROAD = {
    *_MONTHS,
    *"""clase clases claves clave completa completo contenido cuenta cuentame curso cursos dame
    detalle detalles estudiar general haz hazme idea ideas importante importantes lista listame
    material materiales primera principal principales punto puntos repasar repaso resume resumen
    resumeme resumir sem semana semanas sesion sesiones tema temas toda todas todo todos ultima
    ultimas vieron vimos vio visto""".split(),
}


def infer_source_week(value: str) -> int | None:
    """Número de semana (1-20) que aparece en el título o la ruta de una fuente."""
    # (?!\d) en vez de \b: en «Semana05_2026-09-22» el número va seguido de «_».
    match = _SOURCE_WEEK.search(str(value or ""))
    week = int(match.group(1)) if match else 0
    return week if 1 <= week <= MAX_WEEK else None


def source_date(source: dict) -> date | None:
    """Fecha de la clase según su nombre de archivo o su título."""
    for value in (source.get("title"), source.get("file_path")):
        match = _ISO_DATE.search(str(value or ""))
        if match:
            try:
                return date(*(int(g) for g in match.groups()))
            except ValueError:
                continue
    return None


def source_week(source: dict) -> int | None:
    return infer_source_week(source.get("title", "")) or infer_source_week(
        source.get("file_path", "")
    )


def _number(text: str) -> int:
    return int(text) if text.isdigit() else _NUMBER_WORDS[text.lower()]


def _join(items: list[str]) -> str:
    return " y ".join([", ".join(items[:-1]), items[-1]]) if len(items) > 1 else "".join(items)


@dataclass
class QuestionScope:
    weeks: list[int] = field(default_factory=list)
    days: list[tuple[int, int]] = field(default_factory=list)  # (mes, día)
    latest: int = 0

    def __bool__(self) -> bool:
        return bool(self.weeks or self.days or self.latest)

    @property
    def label(self) -> str:
        parts = []
        if self.weeks:
            noun = "semana " if len(self.weeks) == 1 else "semanas "
            parts.append(noun + _join([str(w) for w in self.weeks]))
        if self.days:
            parts.append("clase del " + _join([f"{day:02d}/{month:02d}" for month, day in self.days]))
        if self.latest:
            parts.append("última clase" if self.latest == 1 else f"últimas {self.latest} clases")
        return " y ".join(parts)

    def select(self, sources: list[dict]) -> list[dict]:
        """Fuentes a las que se refiere la pregunta, sin repetir y en su orden."""
        wanted: set[int] = set()
        for source in sources:
            when = source_date(source)
            if source_week(source) in self.weeks or (when and (when.month, when.day) in self.days):
                wanted.add(int(source["id"]))
        if self.latest:
            dated = [
                (when, int(s["id"]))
                for s in sources
                if s.get("source_type") == "transcript" and (when := source_date(s))
            ]
            wanted.update(sid for _, sid in sorted(dated, reverse=True)[: self.latest])
        return [s for s in sources if int(s["id"]) in wanted]

    def missing_weeks(self, sources: list[dict]) -> list[int]:
        present = {source_week(s) for s in sources}
        return [w for w in self.weeks if w not in present]


def parse_question(question: str) -> QuestionScope:
    """Semanas, fechas o «última clase» mencionadas en una pregunta."""
    text = " ".join((question or "").split())
    weeks: set[int] = set()
    for match in _WEEKS.finditer(text):
        listed = match.group(1)
        for first, last in _RANGE.findall(listed):
            low, high = _number(first), _number(last)
            if low < high:
                weeks.update(range(low, high + 1))
        weeks.update(_number(n) for n in re.findall(_NUM, listed, re.I))
    weeks.update(_number(m.group(1)) for m in _ORDINAL_WEEK.finditer(text))
    short = [int(n) for n in _SHORT_WEEK.findall(text)]
    if len(short) > 1 or _SHORT_CONTEXT.search(text):
        weeks.update(short)

    days = {(_MONTHS[m.group(2).lower()], int(m.group(1))) for m in _DAY_MONTH.finditer(text)}
    days |= {(int(m.group(2)), int(m.group(1))) for m in _SLASH_DATE.finditer(text)}
    latest = 0
    recent = _LATEST.search(text)
    if recent:
        latest = _number(recent.group(1)) if recent.group(1) else 1
    return QuestionScope(
        weeks=sorted(w for w in weeks if 1 <= w <= MAX_WEEK),
        days=sorted((m, d) for m, d in days if 1 <= m <= 12 and 1 <= d <= 31),
        latest=min(latest, 10),
    )


def with_previous(question: str, history: list[dict]) -> str:
    """La pregunta sola o, si es un seguimiento («¿y eso?», «dame un ejemplo»), con la anterior."""
    asked = [message["content"] for message in history if message["role"] == "user"]
    if asked and (len(question.split()) < 7 or _FOLLOW_UP.search(question)):
        return f"{question} {asked[-1]}"[:600]
    return question


def is_broad(question: str) -> bool:
    """¿Pide un panorama, como «resume las semanas 10 a 12», y no un dato que se pueda buscar?"""
    return all(word in _BROAD or word.isdigit() for word in key_words(question))
