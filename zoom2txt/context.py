"""Qué parte de tus fuentes lee el modelo antes de responder.

Si todo cabe, lo lee entero. Si no, lee completas las clases que nombra la pregunta; para un
panorama, una muestra pareja de todas; y para algo concreto, los trozos que mejor calzan."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from zoom2txt.documents import SOURCE_KINDS, TARGET_WORDS, locator, minute_at
from zoom2txt.question_scope import (
    QuestionScope,
    is_broad,
    parse_question,
    source_week,
    with_previous,
)
from zoom2txt.search import Chunk, beside, fuse, key_words, load, pick, rank, without_repeats
from zoom2txt.storage import StateStore

# En palabras (~1,6 tokens cada una): por debajo de los 250 000 tokens por minuto gratuitos.
FULL_WORDS = {"chat": 60_000, "deep": 120_000}
SAMPLE_WORDS = {"chat": 40_000, "deep": 100_000}
SEARCH_CHUNKS = {"chat": 24, "deep": 60}
WIDENED = 8  # los mejores trozos llevan también lo de antes y lo de después
MAX_TITLES = 80

# Lo que Gemini aporta a una búsqueda: si la pregunta es amplia y con qué otras palabras se dijo.
Hint = tuple[bool, list[str]]


@dataclass(frozen=True)
class Passage:
    """Un trozo de una fuente con el número que el modelo usa para citarlo."""

    number: int
    source: dict
    text: str
    metadata: dict = field(default_factory=dict)
    quoted: dict | None = None  # en una línea de una ficha, la frase de la clase que la respalda

    def place(self, position: int = 0) -> str:
        """Minuto, página o diapositiva de lo que hay en esa posición del texto."""
        if self.quoted:
            return self.quoted["locator"]
        kind = self.source["source_type"]
        metadata = self.metadata
        if kind == "transcript":
            metadata = minute_at(self.text, position, metadata)
        return locator(metadata, kind)


@dataclass
class Context:
    mode: str = "none"  # full | retrieval | sample | cards (con las fichas) | none
    passages: list[Passage] = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)  # de qué fuentes se eligió
    scope: str = ""  # clases a las que se acotó: «semanas 10 y 11»
    note: str = ""  # aclaración para el modelo
    titles: list[str] = field(default_factory=list)  # todo lo que hay, si no se leyó entero

    def words(self) -> int:
        return sum(len(passage.text.split()) for passage in self.passages)

    def block(self) -> str:
        """Los pasajes numerados, tal como los recibe el modelo."""
        lines = ["<fuentes>"]
        current = None
        for passage in self.passages:
            source = passage.source
            section = source["id"], passage.quoted is None
            if section != current:
                current = section
                kind = SOURCE_KINDS.get(source["source_type"], "Archivo")
                if passage.quoted:
                    kind = "Ficha de la clase"
                lines.append(f"### {kind}: {source['title']} · Curso: {source['course_name']}")
            place = passage.place()
            lines.append(f"[{passage.number}]{f' ({place})' if place else ''}\n{passage.text}\n")
        return "\n".join([*lines, "</fuentes>"])


def choose(
    store: StateStore,
    sources: list[dict],
    question: str,
    history: list[dict] | None = None,
    *,
    deep: bool = False,
    overview: bool | None = None,
    terms: Iterable[str] = (),
    whole: bool = True,
    hint: Callable[[], Hint] = lambda: (False, []),
) -> Context:
    """Elige qué leer de esas fuentes para responder.

    ``overview`` dice si hace falta un panorama (None: lo decide la pregunta), ``terms`` son
    palabras fijas que buscar y ``whole=False`` lee solo partes, y pocas."""
    if not sources:
        return Context()
    size = "deep" if deep else "chat"
    text = with_previous(question, history or [])
    scope = parse_question(question) or parse_question(text)
    named = scope.select(sources)
    note = _scope_note(scope, sources, named)
    if whole and _fits(store, sources, FULL_WORDS[size]):
        return Context("full", _whole(store, sources), sources, note=note)
    context = Context(scope=scope.label if named else "", note=note, titles=_titles(sources))
    context.sources = sources = named or sources
    if named and whole and _fits(store, sources, FULL_WORDS[size]):
        context.mode, context.passages = "full", _whole(store, sources)
        return context

    rankings: list[list[Chunk]] = []
    ids = [source["id"] for source in sources]
    limit = SEARCH_CHUNKS[size]
    if terms:
        rankings.append(rank(store, terms, ids, limit * 2))
    elif not (is_broad(text) if overview is None else overview):
        broad, synonyms = hint()
        if overview is not None or not broad:
            rankings += [rank(store, found, ids, limit * 2) for found in (key_words(text), synonyms)]
    if any(rankings):
        context.mode = "retrieval"
        context.passages = _found(store, sources, pick(fuse(*rankings), limit))
        return context
    if rankings:
        context.note = (
            f"{note} Ningún fragmento contiene las palabras de la pregunta: esto es solo una "
            "muestra de las fuentes. Si no la responde, dilo."
        ).strip()
    context.mode = "sample"
    context.passages = _sample(store, sources, SAMPLE_WORDS[size if whole else "chat"])
    return context


# ── Aclaraciones ──────────────────────────────────────────────────
def _scope_note(scope: QuestionScope, sources: list[dict], named: list[dict]) -> str:
    if not scope:
        return ""
    if not named:
        return (
            f"El estudiante pregunta por: {scope.label}. Ninguna fuente marcada corresponde a "
            "eso; dilo con claridad antes de responder."
        )
    note = f"La pregunta se refiere a: {scope.label}. Céntrate en esas clases."
    if missing := ", ".join(map(str, scope.missing_weeks(sources))):
        note += f" No hay fuentes marcadas de la semana {missing}: acláralo."
    return note


def _titles(sources: list[dict]) -> list[str]:
    """Qué clases y materiales existen, aunque aquí solo vaya una parte."""
    lines = [
        f"{SOURCE_KINDS.get(source['source_type'], 'Archivo')}: {source['title']}"
        for source in sorted(sources, key=study_order)
    ]
    extra = len(lines) - MAX_TITLES
    return [*lines[:MAX_TITLES], f"… y {extra} más"] if extra > 0 else lines


# ── Pasajes ───────────────────────────────────────────────────────
def study_order(source: dict) -> tuple:
    """Por curso, semana y nombre."""
    title = source["title"].casefold()
    return source["course_name"].casefold(), source_week(source) or 99, title


def _fits(store: StateStore, sources: list[dict], budget: int) -> bool:
    total = sum(source["word_count"] for source in sources)
    uncounted = [source["id"] for source in sources if not source["word_count"]]
    if total <= budget and uncounted:  # leídas por una versión que no las contaba
        chunks = load(store, uncounted).values()
        total += sum(len(chunk.text.split()) for group in chunks for chunk in group)
    return total <= budget


def _number(sources: list[dict], chunks: dict[int, list[Chunk]]) -> list[Passage]:
    """Numera los trozos de cada fuente, en el orden en que se dan las fuentes."""
    found = [
        (source, chunk, text)
        for source in sources
        for chunk, text in without_repeats(chunks.get(source["id"], []))
    ]
    return [
        Passage(number, source, text, chunk.metadata)
        for number, (source, chunk, text) in enumerate(found, start=1)
    ]


def _whole(store: StateStore, sources: list[dict]) -> list[Passage]:
    chunks = load(store, [source["id"] for source in sources])
    return _number(sorted(sources, key=study_order), chunks)


def _found(store: StateStore, sources: list[dict], best: list[Chunk]) -> list[Passage]:
    """Los trozos encontrados, juntos por fuente: primero la que mejor calza."""
    chunks: dict[int, dict[int, Chunk]] = {chunk.source_id: {} for chunk in best}
    for chunk in [*best, *beside(store, best[:WIDENED])]:
        chunks[chunk.source_id][chunk.index] = chunk
    by_id = {source["id"]: source for source in sources}
    in_order = {key: [group[i] for i in sorted(group)] for key, group in chunks.items()}
    return _number([by_id[key] for key in chunks], in_order)


def _sample(store: StateStore, sources: list[dict], words: int) -> list[Passage]:
    """Partes repartidas a lo largo de cada fuente, tantas en una como en otra. Si hay más
    fuentes que lugares, primero las clases."""
    ordered = sorted(sources, key=study_order)
    classes = [source for source in ordered if source["source_type"] == "transcript"]
    materials = [source for source in ordered if source["source_type"] != "transcript"]
    places = words // TARGET_WORDS
    chosen = spread(classes, places)
    chosen += spread(materials, places - len(chosen))
    chunks = load(store, [source["id"] for source in chosen])
    share = dict.fromkeys(chunks, 0)
    while places > 0 and any(share[key] < len(chunks[key]) for key in chunks):
        for key in chunks:
            if places > 0 and share[key] < len(chunks[key]):
                share[key] += 1
                places -= 1
    return _number(
        sorted(chosen, key=study_order),
        {key: spread(group, share[key]) for key, group in chunks.items()},
    )


def spread(items: list, count: int) -> list:
    """``count`` elementos repartidos de comienzo a fin."""
    if count >= len(items):
        return list(items)
    return [items[int((i + 0.5) * len(items) / count)] for i in range(count)]
