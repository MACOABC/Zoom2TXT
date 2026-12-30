"""Términos del curso que se envían a Gemini para que los escriba bien."""

from __future__ import annotations

import re
from collections import Counter

_ACRONYM = re.compile(r"^[A-Z][A-Z0-9]{1,5}$")
_ENGLISH_MARK = re.compile(r"(k|w|sh|th|ck|ss|tt|ff|pp|oo|dg|ing$|ness$|lier$)")
_NOT_TERMS = set(
    "the and with for from this that are was were have has will their there which what when where "
    "who how your you they them web link click week semana ppt pdf www http https html".split()
)
_SPANISH_CAPS = set(
    "DE LA EL LOS LAS Y EN UN UNA POR PARA CON DEL AL QUE SE NO SI ES LO SU O A E I II III IV V VI".split()
)


def extract_vocabulary(texts: list[str], limit: int = 80, min_count: int = 2) -> list[str]:
    """Términos que Gemini suele oír mal en una clase en español: siglas (IQR, RMSE) y
    palabras técnicas en inglés (lasso, ridge, overfitting). Se toman del material del curso,
    que los escribe bien; YouTube y Gemini sin ayuda escribieron «lazo» en vez de «lasso»."""
    counts: Counter = Counter()
    for text in texts:
        for raw in re.findall(r"[A-Za-zÁÉÍÓÚáéíóúÑñ][A-Za-z0-9ÁÉÍÓÚáéíóúÑñ\-]{1,30}", text or ""):
            word = raw.strip("-")
            if _ACRONYM.match(word) and word not in _SPANISH_CAPS:
                counts[word] += 1
            elif (
                word.isascii()
                and len(word) >= 4
                and word.lower() not in _NOT_TERMS
                and _ENGLISH_MARK.search(word.lower())
            ):
                counts[word.lower()] += 1
    return [word for word, count in counts.most_common() if count >= min_count][:limit]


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
