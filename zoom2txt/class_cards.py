"""La ficha de una clase: de qué trató, sus temas y lo que el profesor pidió o anunció.

Gemini la prepara leyendo la transcripción entera. Cada tema y cada aviso guarda la frase de la
clase de donde salió, así que se comprueba con un clic. De los avisos sale la agenda de Inicio y,
con los temas, el asistente puede hablar de un ciclo que no cabe entero."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlencode

from zoom2txt.blackboard import weeks
from zoom2txt.citations import locate
from zoom2txt.context import Context, Passage, spread, study_order
from zoom2txt.library import friendly_title
from zoom2txt.question_scope import source_date
from zoom2txt.storage import StateStore

CARD = "class_card"
KINDS = ("examen", "entrega", "tarea", "aviso")
MIN_WORDS = 150  # con menos no hay nada que resumir
MAX_LINES = 600  # las citas llegan hasta el 999
RECENT = timedelta(days=14)  # hasta cuándo recordar una tarea sin fecha

PROMPT = (
    "Tomas los mejores apuntes del salón. Preparas la ficha de una clase universitaria a partir de "
    "su transcripción automática: usa solo lo que se dijo en ella, interpreta con criterio las "
    "palabras mal reconocidas y escribe en español claro. Las fórmulas van en texto simple (x², √x, "
    "≤, Σ), nunca en LaTeX."
)
_TASK = (
    "TAREA:\nPrepara la ficha de esta clase y devuélvela en JSON.\n"
    "«resumen»: de qué trató, en dos o tres frases útiles para quien no asistió.\n"
    "«temas»: de 3 a 10, en el orden en que se explicaron. «titulo», de 2 a 6 palabras. «idea», lo que "
    "hay que saber del tema en una frase: la definición, la regla o la conclusión, sin decir «se "
    "explicó». «pasaje», el número del pasaje donde se explica.\n"
    "«avisos»: solo lo que el profesor pidió o anunció: exámenes, entregas, tareas, lecturas, cambios "
    "de horario y lo que dijo que entra en una evaluación. «tipo»: examen, entrega, tarea o aviso. "
    "«texto», una frase que se entienda sin haber asistido. «pasaje», el número donde lo dijo. Si no "
    "hubo ninguno, deja la lista vacía.\n"
)
_DATES = (
    "«fecha» de un aviso: el día en que ocurre o vence, como AAAA-MM-DD, si se dijo o se deduce con el "
    "calendario («el próximo jueves»). Si solo se dijo la semana («en la semana 8»), el lunes de esa "
    "semana, y «semana» en true; en los demás casos, false. Si no se sabe, déjala vacía: no la "
    "supongas.\n\n"
)
_NO_DATES = "No se sabe qué día fue la clase: deja vacía la «fecha» de los avisos."

_STRING, _INTEGER = {"type": "string"}, {"type": "integer"}


def _list(fields: dict[str, dict], required: tuple[str, ...]) -> dict:
    entry = {"type": "object", "properties": fields, "required": list(required)}
    return {"type": "array", "items": entry}


SCHEMA = {
    "type": "object",
    "properties": {
        "resumen": _STRING,
        "temas": _list(
            {"titulo": _STRING, "idea": _STRING, "pasaje": _INTEGER}, ("titulo", "idea", "pasaje")
        ),
        "avisos": _list(
            {
                "tipo": {"type": "string", "enum": list(KINDS)},
                "texto": _STRING,
                "fecha": _STRING,
                "semana": {"type": "boolean"},
                "pasaje": _INTEGER,
            },
            ("tipo", "texto", "fecha", "semana", "pasaje"),
        ),
    },
    "required": ["resumen", "temas", "avisos"],
}


# ── Lo que se pide y lo que vuelve ────────────────────────────────
def task(source: dict, term_start: str) -> str:
    """Lo que se le pide a Gemini para esa clase."""
    held = source_date(source)
    return _TASK + (_DATES + _calendar(held, weeks.parse_start(term_start)) if held else _NO_DATES)


def _calendar(held: date, first_week: date | None) -> str:
    """Los días que siguen a la clase: un modelo ligero se equivoca si tiene que calcularlos."""
    monday = held - timedelta(days=held.weekday())
    lines = [f"La clase fue el {weeks.DAYS[held.weekday()]} {held}.", "CALENDARIO:"]
    for ahead in range(weeks.WEEKS_IN_TERM):
        start = monday + timedelta(weeks=ahead)
        name = {0: "Esta semana", 1: "La próxima semana"}.get(ahead, f"En {ahead} semanas")
        number = weeks.current_week(first_week, start) if first_week else None
        days = (f"{day} {start + timedelta(days=i)}" for i, day in enumerate(weeks.DAYS))
        lines.append(f"{name}{f' (semana {number})' if number else ''}: {', '.join(days)}")
    return "\n".join(lines)


def parse(payload, passages: list[Passage], source: dict) -> dict:
    """Lo utilizable de lo que devolvió el modelo, con la frase de la clase que lo respalda."""
    by_number = {passage.number: passage for passage in passages}
    held = source_date(source)

    def placed(item: dict, claim: str) -> dict:
        number = str(item.get("pasaje"))
        passage = by_number.get(int(number)) if number.isdecimal() else None
        return locate(claim, passage) if passage else {"locator": "", "quote": "", "snippet": ""}

    payload = payload if isinstance(payload, dict) else {}
    topics, notices = [], []
    for item in _entries(payload, "temas"):
        title, idea = _text(item, "titulo", 80), _text(item, "idea", 400)
        if title and idea:
            topics.append({"title": title, "idea": idea, **placed(item, f"{title} {idea}")})
    for item in _entries(payload, "avisos"):
        if text := _text(item, "texto", 400):
            whole_week = item.get("semana") is True
            notices.append(
                {
                    "kind": item["tipo"] if item.get("tipo") in KINDS else "aviso",
                    "text": text,
                    "date": _date(item.get("fecha"), whole_week, held),
                    "whole_week": whole_week,
                    **placed(item, text),
                }
            )
    summary = _text(payload, "resumen", 900)
    if not summary or not topics:
        raise ValueError("El modelo no devolvió una ficha completa.")
    return {"summary": summary, "topics": topics, "notices": notices}


def _entries(payload: dict, key: str) -> list[dict]:
    listed = payload.get(key)
    return [item for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []


def _text(item: dict, key: str, limit: int) -> str:
    return " ".join(str(item.get(key) or "").split())[:limit]


def _date(value, whole_week: bool, held: date | None) -> str:
    """La fecha de un aviso si es creíble: desde el día de la clase hasta fin de ciclo."""
    try:
        day = date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return ""
    if whole_week:
        day -= timedelta(days=day.weekday())
    latest = held and held + timedelta(weeks=weeks.WEEKS_IN_TERM + 4)
    return day.isoformat() if held and held <= _last_day(day, whole_week) <= latest else ""


def _last_day(day: date, whole_week: bool) -> date:
    return day + timedelta(days=6) if whole_week else day


# ── Guardarlas ────────────────────────────────────────────────────
def _id(path: str | Path) -> str:
    """El nombre del TXT: no cambia aunque se mueva la carpeta de transcripciones."""
    return Path(path).name


def save(store: StateStore, source: dict, card: dict, model: str) -> dict:
    return store.put(CARD, _id(source["file_path"]), **card, model=model, text_hash=source["file_hash"])


def find(store: StateStore, path: str | Path) -> dict:
    """La ficha de ese TXT, o un diccionario vacío."""
    return store.get(CARD, _id(path))


def missing(store: StateStore) -> list[dict]:
    """Las clases sin ficha o cuyo texto cambió desde que se hizo."""
    cards = store.get_many(CARD)
    return [
        source
        for source in store.list_knowledge_sources(all_courses=True)
        if source["source_type"] == "transcript"
        and source["word_count"] >= MIN_WORDS
        and cards.get(_id(source["file_path"]), {}).get("text_hash") != source["file_hash"]
    ]


# ── Agenda ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Upcoming:
    """Algo que el profesor pidió o anunció y todavía no pasa."""

    notice: dict
    source: dict
    index: int  # qué aviso es dentro de su ficha
    day: date | None  # None si no dijo cuándo


def agenda(store: StateStore, today: date) -> list[Upcoming]:
    """Lo que viene, de lo más cercano a lo más lejano, y al final las tareas recientes sin fecha.
    Lo que un profesor recuerda en varias clases aparece una sola vez, como lo dijo la última."""
    cards = store.get_many(CARD)
    classes = [
        (held, source)
        for source in store.list_knowledge_sources(all_courses=True)
        if _id(source["file_path"]) in cards and (held := source_date(source))
    ]
    dated: dict[tuple, list[Upcoming]] = {}
    undated: list[Upcoming] = []
    for held, source in sorted(classes, key=lambda pair: pair[0]):
        told: dict[tuple, list[Upcoming]] = {}
        for index, notice in enumerate(cards[_id(source["file_path"])]["notices"]):
            day = date.fromisoformat(notice["date"]) if notice["date"] else None
            item = Upcoming(notice, source, index, day)
            if day and _last_day(day, notice["whole_week"]) >= today:
                told.setdefault((source["course_id"], notice["kind"], day), []).append(item)
            elif not day and notice["kind"] != "aviso" and today - held <= RECENT:
                undated.append(item)
        dated |= told
    found = sorted((item for group in dated.values() for item in group), key=lambda item: item.day)
    return [item for item in [*found, *reversed(undated)] if not item.notice.get("done")]


def set_done(store: StateStore, item: Upcoming, done: bool = True) -> None:
    """Quita un aviso de la agenda, o lo devuelve."""
    card = find(store, item.source["file_path"])
    if item.index < len(card.get("notices", [])):
        card["notices"][item.index]["done"] = done
        store.put(CARD, card["id"], notices=card["notices"])


def calendar_url(item: Upcoming) -> str:
    """Google Calendar con el aviso ya escrito, de día completo; se guarda solo si el estudiante
    lo confirma ahí."""
    notice, source = item.notice, item.source
    end = _last_day(item.day, notice["whole_week"]) + timedelta(days=1)
    told = f"Lo dijo el profesor en: {friendly_title(source['title'], with_course=False)}"
    if notice["locator"]:
        told += f" ({notice['locator']})"
    event = {
        "action": "TEMPLATE",
        "text": f"{notice['kind'].capitalize()} · {source['course_name']}",
        "dates": f"{item.day:%Y%m%d}/{end:%Y%m%d}",
        "details": f"{notice['text']}\n\n{told}",
    }
    return "https://calendar.google.com/calendar/render?" + urlencode(event)


# ── Para el asistente ─────────────────────────────────────────────
def add_to(context: Context, store: StateStore) -> None:
    """Suma las fichas a lo que lee el modelo si las fuentes no caben enteras: siempre los avisos
    y, para un panorama, también los temas. Citar una ficha es citar la frase de la clase."""
    if context.mode not in ("retrieval", "sample"):
        return
    overview = context.mode == "sample"
    cards = store.get_many(CARD)
    lines = []
    for source in sorted(context.sources, key=study_order):
        card = cards.get(_id(source["file_path"]), {})
        for topic in card.get("topics", ()) if overview else ():
            lines.append((source, f"{topic['title']}: {topic['idea']}", topic))
        for notice in card.get("notices", ()):
            lines.append((source, _notice_line(notice), notice))
    if not lines:
        return
    context.passages = [
        *(
            Passage(number, source, text, quoted=_quoted(text, item))
            for number, (source, text, item) in enumerate(spread(lines, MAX_LINES), start=1)
        ),
        *(replace(p, number=p.number + min(len(lines), MAX_LINES)) for p in context.passages),
    ]
    if overview:
        context.mode = "cards"
        context.note = (
            f"{context.note} Las fichas resumen cada clase entera; de las transcripciones solo hay "
            "partes. Cubre todas las clases con las fichas y toma de las transcripciones los detalles."
        ).strip()


def _quoted(line: str, item: dict) -> dict:
    return {
        "locator": item["locator"],
        "quote": item["quote"],
        "snippet": item["snippet"] or line,
    }


def _notice_line(notice: dict) -> str:
    day = notice["date"] and f" · {'semana del ' if notice['whole_week'] else ''}{notice['date']}"
    return f"Aviso del profesor ({notice['kind']}{day}): {notice['text']}"


# ── Exportar ──────────────────────────────────────────────────────
def to_markdown(title: str, card: dict) -> str:
    """La ficha para pegarla en tus apuntes."""
    lines = [f"# {title}", "", card["summary"], "", "## Temas"]
    for topic in card["topics"]:
        place = f" ({topic['locator']})" if topic["locator"] else ""
        lines.append(f"- **{topic['title']}**{place}: {topic['idea']}")
    if card["notices"]:
        lines += ["", "## Lo que pidió o anunció el profesor"]
        lines += [f"- {_notice_line(notice).removeprefix('Aviso del profesor ')}" for notice in card["notices"]]
    return "\n".join(lines) + "\n"
