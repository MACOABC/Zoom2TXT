"""Buscar y resaltar dentro del texto que se muestra en pantalla."""

from __future__ import annotations

import re
from itertools import islice

from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QTextEdit

from zoom2txt.library import fold
from zoom2txt.search import root, words

MAX_FOUND = 2000

Span = tuple[int, int]  # (comienzo, final), en las posiciones que usa Qt


class ScreenText:
    """Un texto donde buscar sin distinguir tildes, mayúsculas ni saltos de línea."""

    def __init__(self, text: str):
        plain = {char: " " if char.isspace() else fold(char) for char in set(text)}
        letters: list[str] = []
        self._places: list[int] = []
        place = 0
        for char in text:
            for letter in plain[char]:
                if letter != " " or (letters and letters[-1] != " "):
                    letters.append(letter)
                    self._places.append(place)
            place += 1 + (char > "\uffff")  # Qt cuenta dos lugares para un emoji
        self._places.append(place)
        self._text = "".join(letters)

    def phrase(self, wanted: str) -> list[Span]:
        """Dónde está la frase entera."""
        text = " ".join(fold(wanted).split())
        return self._spans(re.escape(text)) if text else []

    def find(self, wanted: str) -> list[Span]:
        """Dónde está la frase o, si no aparece entera, cada una de sus palabras."""
        roots = "|".join(re.escape(root(word)) for word in words(wanted))
        return self.phrase(wanted) or (self._spans(rf"(?<!\w)(?:{roots})\w*") if roots else [])

    def _spans(self, pattern: str) -> list[Span]:
        found = islice(re.finditer(pattern, self._text), MAX_FOUND)
        return [(self._places[match.start()], self._places[match.end()]) for match in found]


def mark(view: QTextEdit, span: Span, background: str, text: str) -> QTextEdit.ExtraSelection:
    """Un tramo del texto pintado con esos colores."""
    cursor = QTextCursor(view.document())
    cursor.setPosition(span[0])
    cursor.setPosition(span[1], QTextCursor.MoveMode.KeepAnchor)
    colors = QTextCharFormat()
    colors.setBackground(QColor(background))
    colors.setForeground(QColor(text))
    selection = QTextEdit.ExtraSelection()
    selection.cursor, selection.format = cursor, colors
    return selection


def reveal(view: QTextEdit, position: int) -> None:
    """Desplaza el texto hasta dejar esa posición a la vista, con algo de lo anterior encima."""
    cursor = QTextCursor(view.document())
    cursor.setPosition(position)
    view.setTextCursor(cursor)
    bar = view.verticalScrollBar()
    bar.setValue(bar.value() + view.cursorRect(cursor).top() - view.viewport().height() // 3)
