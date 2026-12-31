"""Buscar en el texto de las clases y los materiales, sin conexión ni clave.

SQLite (FTS5) ya ignora tildes y mayúsculas. Aquí se añade lo que le falta para el español:
«derivadas» también encuentra «derivada» y «calcular» encuentra «calcula»."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from zoom2txt.documents import locator, shared_words, skip_words
from zoom2txt.library import fold
from zoom2txt.storage import StateStore

MAX_TERMS = 24
_EMPTY = frozenset(
    """a acerca al algo aquel aquella asi aun como con cual cuales cualquier cuando cuanto cuantos de
    del desde dice dijo donde dos e el ella ellas ellos en entonces entre era eran es esa esas ese
    eso esos esta estaba estan estas este esto estos explica explicame explico fue fueron habla
    hablo hace hacia hasta hay la las le les lo los mas me menciona menciono mi mis muy ni no nos
    nuestra nuestro o otra otro para pero por porque profesor profesora pues que quien quienes se
    segun ser si sin sino sobre son su sus tambien te tiene tienen trata tu tus u un una unas uno
    unos y ya""".split()
)
_ENDINGS = ("es", "as", "os", "ar", "er", "ir", "a", "e", "o", "s")
_ROOT = 5  # letras: una raíz más corta encontraría palabras de otra familia
_QUOTED = re.compile(r'["“«]([^"“”«»]{2,})["”»]')


@dataclass(frozen=True)
class Chunk:
    """Un trozo de una fuente, tal como se guardó en la base."""

    id: int
    source_id: int
    index: int
    text: str
    metadata: dict = field(default_factory=dict)


# ── Palabras ──────────────────────────────────────────────────────
def key_words(text: str) -> list[str]:
    """Las palabras y los números que dicen de qué trata un texto, sin tildes ni repetidos."""
    return [word for word in _all_words(text) if word not in _EMPTY]


def words(text: str) -> list[str]:
    """Como ``key_words``, pero si no hay ninguna («¿y eso?») devuelve las que haya."""
    return key_words(text) or _all_words(text)


def _all_words(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[^\W_]{2,}|\d", fold(text))))


def root(word: str) -> str:
    """Lo que comparten singular y plural, masculino y femenino o las formas de un verbo:
    «derivadas» → «derivad». Una palabra corta se queda como está."""
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= _ROOT:
            return word[: -len(ending)]
    return word


def _word_query(word: str) -> str:
    """Condición de FTS5 para una palabra y sus variantes."""
    if any(char.isdigit() for char in word) or len(word) < 3:
        return f'"{word}"'
    short = root(word)
    if short != word or len(word) > _ROOT + 1:
        forms = {f'"{short}"*'}
    else:  # «redes» y «red» se buscan enteras: «red*» también traería «reducir»
        singular = {word, word.removesuffix("s"), word.removesuffix("es")}
        forms = {f'"{form}{ending}"' for form in singular for ending in ("", "s", "es")}
    if word.endswith("ces"):
        forms.add(f'"{word[:-3]}z"')
    elif word.endswith("z"):
        forms.add(f'"{word[:-1]}ces"')
    return "(" + " OR ".join(sorted(forms)) + ")"


def fts_query(terms: Iterable[str]) -> str:
    """Encuentra los trozos que tienen al menos uno de los términos. De un término de varias
    palabras, como «regresión logística», deben estar todas."""
    parts = (" AND ".join(map(_word_query, words(term))) for term in terms)
    unique = dict.fromkeys(f"({part})" for part in parts if part)
    return " OR ".join(list(unique)[:MAX_TERMS])


# ── Trozos ────────────────────────────────────────────────────────
_COLUMNS = "kc.id, kc.source_id, kc.chunk_index, kc.content, kc.metadata_json"
_IN_SOURCES = "kc.source_id IN (SELECT value FROM json_each(?))"


def _chunk(row) -> Chunk:
    return Chunk(row[0], row[1], row[2], row[3], json.loads(row[4] or "{}"))


def rank(store: StateStore, terms: Iterable[str], source_ids: list[int], limit: int) -> list[Chunk]:
    """Los trozos de esas fuentes que mejor calzan con los términos, del mejor al peor."""
    query = fts_query(terms)
    if not query:
        return []
    with store.connect() as db:
        rows = db.execute(
            f"SELECT {_COLUMNS} FROM knowledge_chunks_fts "  # noqa: S608 — columnas fijas
            "JOIN knowledge_chunks kc ON kc.id = knowledge_chunks_fts.rowid "
            f"WHERE knowledge_chunks_fts MATCH ? AND {_IN_SOURCES} "
            "ORDER BY bm25(knowledge_chunks_fts) LIMIT ?",
            (query, json.dumps(source_ids), limit),
        ).fetchall()
    return [_chunk(row) for row in rows]


def fuse(*rankings: list[Chunk]) -> list[Chunk]:
    """Une varias búsquedas: gana lo que aparece arriba en más de una."""
    points: dict[int, float] = defaultdict(float)
    chunks: dict[int, Chunk] = {}
    for ranking in rankings:
        for place, chunk in enumerate(ranking):
            points[chunk.id] += 1 / (10 + place)
            chunks[chunk.id] = chunk
    return sorted(chunks.values(), key=lambda chunk: -points[chunk.id])


def pick(ranked: list[Chunk], limit: int) -> list[Chunk]:
    """Los mejores, sin que una sola clase ocupe más de un tercio si otras también calzan."""
    share, chosen, rest = max(3, limit // 3), [], []
    taken: dict[int, int] = defaultdict(int)
    for chunk in ranked:
        taken[chunk.source_id] += 1
        (chosen if taken[chunk.source_id] <= share else rest).append(chunk)
    return (chosen + rest)[:limit]


def beside(store: StateStore, chunks: list[Chunk]) -> list[Chunk]:
    """Los trozos de antes y después de estos: lo que se venía explicando y cómo siguió."""
    around = [[chunk.source_id, chunk.index + step] for chunk in chunks for step in (-1, 1)]
    with store.connect() as db:
        rows = db.execute(
            f"SELECT {_COLUMNS} FROM json_each(?) place JOIN knowledge_chunks kc "  # noqa: S608
            "ON kc.source_id = place.value ->> 0 AND kc.chunk_index = place.value ->> 1",
            (json.dumps(around),),
        ).fetchall()
    return [_chunk(row) for row in rows]


def load(store: StateStore, source_ids: list[int]) -> dict[int, list[Chunk]]:
    """Todos los trozos de cada fuente, en su orden."""
    with store.connect() as db:
        rows = db.execute(
            f"SELECT {_COLUMNS} FROM knowledge_chunks kc WHERE {_IN_SOURCES} "  # noqa: S608
            "ORDER BY kc.source_id, kc.chunk_index",
            (json.dumps(source_ids),),
        ).fetchall()
    found: dict[int, list[Chunk]] = {source_id: [] for source_id in source_ids}
    for row in rows:
        found[row[1]].append(_chunk(row))
    return found


def without_repeats(chunks: list[Chunk]) -> list[tuple[Chunk, str]]:
    """Cada trozo de una fuente con su texto, sin el comienzo que repite del trozo anterior."""
    result = []
    previous: Chunk | None = None
    for chunk in chunks:
        repeated = 0
        if previous is not None and chunk.index == previous.index + 1:
            repeated = chunk.metadata.get("overlap", -1)
            if repeated < 0:  # lo guardó una versión que no anotaba ese dato
                repeated = shared_words(previous.text, chunk.text)
        text = skip_words(chunk.text, repeated)
        if text:
            result.append((chunk, text))
        previous = chunk
    return result


# ── Buscador de la app ────────────────────────────────────────────
def _snippets(store: StateStore, query: str, limit: int) -> list[tuple]:
    with store.connect() as db:
        return db.execute(
            """
            SELECT ks.id, ks.title, ks.course_name, ks.source_type, ks.file_path,
                   kc.metadata_json, snippet(knowledge_chunks_fts, 0, '[[', ']]', ' … ', 28)
            FROM knowledge_chunks_fts
            JOIN knowledge_chunks kc ON kc.id = knowledge_chunks_fts.rowid
            JOIN knowledge_sources ks ON ks.id = kc.source_id
            WHERE knowledge_chunks_fts MATCH ? AND ks.namespace IN (?, '')
            ORDER BY bm25(knowledge_chunks_fts) LIMIT ?
            """,
            (query, store.namespace, limit),
        ).fetchall()


def find_text(store: StateStore, text: str, limit: int = 40) -> list[dict]:
    """Dónde se dijo algo, en todo lo guardado: un extracto con las coincidencias entre ``[[`` y
    ``]]`` (``snippet``) y el mismo texto tal como está en la fuente (``quote``).

    Una frase entre comillas se busca tal cual. De lo demás deben estar todas las palabras y, si
    nada las tiene, vale con algunas."""
    phrases = [f'"{phrase}"' for phrase in _QUOTED.findall(text)]
    loose = key_words(_QUOTED.sub(" ", text))
    exact = " AND ".join([*phrases, *map(_word_query, loose)]) if phrases else ""
    for query in (exact, fts_query([text]), fts_query(words(text))):
        rows = _snippets(store, query, limit) if query else []
        if rows:
            break
    return [
        {
            "source_id": source_id,
            "title": title,
            "course_name": course,
            "source_type": kind,
            "path": path,
            "locator": locator(json.loads(metadata or "{}"), kind),
            "snippet": snippet,
            "quote": snippet.replace("[[", "").replace("]]", "").strip(" …"),
        }
        for source_id, title, course, kind, path, metadata, snippet in rows
    ]
