"""Lector: muestra una clase o un material, resalta lo que citó el asistente y busca en el texto.
Junto a una clase va su ficha, que sirve de índice. No modifica el archivo."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QDesktopServices,
    QFont,
    QKeySequence,
    QShortcut,
    QTextBlockFormat,
    QTextCursor,
)
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QTextBrowser, QVBoxLayout

from zoom2txt import class_cards
from zoom2txt.assistant import Assistant
from zoom2txt.documents import extract_sections_from_file
from zoom2txt.gui import files, style, widgets
from zoom2txt.gui.class_card import PANEL_WIDTH, ClassCardPanel
from zoom2txt.gui.highlight import ScreenText, Span, mark, reveal
from zoom2txt.gui.workers import CardsWorker
from zoom2txt.knowledge import belongs_to_another, class_source, source_text, source_title
from zoom2txt.library import TXT_SUFFIX, friendly_title
from zoom2txt.security import redact
from zoom2txt.storage import StateStore, file_ok
from zoom2txt.transcription.timing import spoken_words

READING_WPM = 200
FONT_SIZES = (12, 24)
WITH_CARD = PANEL_WIDTH + 560  # el ancho desde el que caben la ficha y el texto


def load_text(path: Path, store: StateStore | None = None, source_id: int | None = None) -> str:
    """El texto de un archivo. Si es un PDF o unas diapositivas que el asistente ya leyó, o si el
    archivo ya no está, se usa lo que guardó."""
    saved = ""
    if source_id is not None and not (path.suffix.lower() in (".txt", ".md") and path.is_file()):
        saved = source_text(store, source_id)
    if saved or not path.is_file():
        return saved
    return "\n\n".join(section.text for section in extract_sections_from_file(path))


class ReaderDialog(widgets.WaitForWorkers, QDialog):
    ask_requested = Signal(str)  # ruta de lo que se está leyendo

    def __init__(
        self,
        path: Path,
        *,
        find: str = "",
        quote: str = "",
        store: StateStore | None = None,
        source_id: int | None = None,
        ai: Assistant | None = None,
        parent=None,
    ):
        """``quote`` es la frase que se resalta y a la que se desplaza el texto; ``find``, lo que
        queda escrito en el buscador; ``ai``, quien prepara la ficha si es una clase."""
        super().__init__(parent)
        self.path = path
        self._ai = ai
        self._font_px = 15
        self._matches: list[Span] = []
        self._current = 0
        self._build(friendly_title(source_title(path), with_course=True))
        foreign = source_id is not None and belongs_to_another(store, source_id)
        self.open_file.setVisible(path.suffix.lower() != ".py")  # abrirlo lo ejecutaría
        self.open_file.setEnabled(not foreign and path.is_file())
        self.open_folder.setEnabled(not foreign and path.parent.is_dir())
        text = problem = ""
        try:
            text = "" if foreign else load_text(path, store, source_id).strip()
        except Exception as exc:  # noqa: BLE001 — cada formato falla a su manera
            problem = f"No se pudo leer este archivo: {redact(exc)}"
        self._show(text, problem)
        self._screen = ScreenText(self.view.toPlainText() if text else "")
        self._quote = next(iter(self._screen.phrase(quote)), None)
        self._from = self._quote[0] if self._quote else 0  # desde dónde se busca
        self.search.setText(find)
        self._search_timer.stop()
        self._run_search()
        is_class = path.name.endswith(TXT_SUFFIX) and bool(text) and ai is not None
        self.card_button.setVisible(is_class)
        self.card_button.setChecked(is_class and self.width() >= WITH_CARD)
        if is_class:
            self._show_card()

    def _build(self, title: str) -> None:
        self.setWindowTitle(f"{title} · Lector")
        self.resize(940, 720)
        if self.parent() is not None:
            size = self.parentWidget().size()
            self.resize(min(1180, size.width() - 80), max(520, size.height() - 60))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title_label = widgets.ElidedLabel(title)
        self.title_label.setObjectName("h1")
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("muted")
        self.meta_label.setWordWrap(True)
        titles.addWidget(self.title_label)
        titles.addWidget(self.meta_label)
        head.addLayout(titles, 1)
        self.ask_button = widgets.button(
            "Preguntar al asistente",
            "sparkles",
            "primary",
            "Abre el Asistente IA solo con esta fuente marcada.",
        )
        self.ask_button.clicked.connect(self._ask)
        head.addWidget(self.ask_button, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.search = widgets.SearchField("Buscar en el texto…")
        self.count_label = QLabel("")
        self.count_label.setObjectName("faint")
        self.count_label.setMinimumWidth(64)
        self.count_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.copy_button = widgets.button("Copiar todo", "copy", "secondary")
        self.copy_button.clicked.connect(self._copy_all)

        def tool(icon: str, tooltip: str, action) -> widgets.QPushButton:
            button = widgets.icon_button(icon, tooltip)
            button.clicked.connect(action)
            return button

        self.card_button = widgets.icon_button(
            "notebook-pen", "Mostrar u ocultar la ficha de la clase", checkable=True
        )
        self.open_file = tool("external-link", "Abrir con su programa habitual", self._open_file)
        self.open_folder = tool(
            "folder-open", "Mostrar en su carpeta", lambda: files.reveal(self.path)
        )
        bar.addWidget(self.search, 1)
        for widget in (
            self.count_label,
            tool("chevron-up", "Anterior (Mayús+Enter)", lambda: self._step(-1)),
            tool("chevron-down", "Siguiente (Enter)", lambda: self._step(1)),
            tool("minus", "Letra más pequeña", lambda: self._zoom(-1)),
            tool("plus", "Letra más grande", lambda: self._zoom(1)),
            self.copy_button,
            self.open_file,
            self.open_folder,
            self.card_button,
        ):
            bar.addWidget(widget)
        lay.addLayout(bar)

        self.card = ClassCardPanel(title)
        self.card.hide()
        self.card.quote_requested.connect(self._go_to)
        self.card.prepare_requested.connect(self._prepare_card)
        self.card_button.toggled.connect(self.card.setVisible)
        self.view = QTextBrowser()
        self.view.setObjectName("reader")
        self.view.setOpenLinks(False)
        body = QHBoxLayout()
        body.setSpacing(12)
        body.addWidget(self.card)
        body.addWidget(self.view, 1)
        lay.addLayout(body, 1)

        self._search_timer = QTimer(self, singleShot=True, interval=160)
        self._search_timer.timeout.connect(self._run_search)
        self.search.textChanged.connect(lambda: self._search_timer.start())
        self.search.returnPressed.connect(lambda: self._step(1))
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self._focus_search)
        QShortcut(QKeySequence("Shift+Return"), self, activated=lambda: self._step(-1))
        QShortcut(QKeySequence("F3"), self, activated=lambda: self._step(1))
        QShortcut(QKeySequence("Shift+F3"), self, activated=lambda: self._step(-1))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)
        QTimer.singleShot(0, self._reveal)  # ya con el tamaño definitivo

    # ── Texto ─────────────────────────────────────────────────────
    def _show(self, text: str, problem: str) -> None:
        self.ask_button.setEnabled(bool(text))
        self.copy_button.setEnabled(bool(text))
        if not text:
            self.meta_label.setText(problem)
            self.view.setPlainText(
                "No hay texto que mostrar. Puede que el archivo se haya movido, esté vacío o solo "
                "tenga imágenes."
            )
            return
        count = spoken_words(text)
        minutes = max(1, round(count / READING_WPM))
        kind = self.path.suffix.lstrip(".").upper()
        self.meta_label.setText(
            f"{widgets.number(count)} palabras · {minutes} min de lectura · {kind}"
        )
        self.view.setPlainText(text)
        self._apply_typography()

    def _apply_typography(self) -> None:
        font = QFont(self.font())
        font.setPixelSize(self._font_px)
        self.view.document().setDefaultFont(font)
        cursor = QTextCursor(self.view.document())
        cursor.select(QTextCursor.SelectionType.Document)
        block = QTextBlockFormat()
        block.setLineHeight(155, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        block.setBottomMargin(4)
        cursor.mergeBlockFormat(block)

    def _zoom(self, step: int) -> None:
        smallest, largest = FONT_SIZES
        self._font_px = max(smallest, min(largest, self._font_px + step))
        self._apply_typography()
        self._reveal()

    # ── Búsqueda ──────────────────────────────────────────────────
    def _focus_search(self) -> None:
        self.search.setFocus()
        self.search.selectAll()

    def _run_search(self) -> None:
        """Busca desde donde se está leyendo, no desde el comienzo."""
        term = self.search.text().strip()
        self._matches = self._screen.find(term) if len(term) > 1 else []
        following = (i for i, (_, end) in enumerate(self._matches) if end > self._from)
        self._current = next(following, 0)
        self._paint()
        self._reveal()

    def _step(self, step: int) -> None:
        if self._search_timer.isActive():  # se pulsó Enter antes de que terminara de buscar
            self._search_timer.stop()
            self._run_search()
        elif self._matches:
            self._current = (self._current + step) % len(self._matches)
            self._paint()
            self._reveal()

    def _paint(self) -> None:
        quoted = [mark(self.view, self._quote, style.MARKER, style.TEXT)] if self._quote else []
        found = [mark(self.view, span, style.WARNING_BG, style.WARNING) for span in self._matches]
        if found:
            current = self._matches[self._current]
            found.append(mark(self.view, current, style.ACCENT, style.ON_ACCENT))
        self.view.setExtraSelections(quoted + found)
        if self._matches:
            self.count_label.setText(f"{self._current + 1}/{len(self._matches)}")
        else:
            self.count_label.setText("0" if self.search.text().strip() else "")

    def _reveal(self) -> None:
        place = self._matches[self._current] if self._matches else self._quote
        if place:
            self._from = place[0]
            reveal(self.view, place[0])

    # ── Ficha de la clase ─────────────────────────────────────────
    def _show_card(self) -> None:
        card = class_cards.find(self._ai.store, self.path)
        if card:
            changed = self.path.is_file() and not file_ok(self.path, card["text_hash"], cached=True)
            self.card.show_card(card, outdated=changed)
        else:
            self.card.show_missing(self._ai.ready())

    def _go_to(self, quote: str) -> None:
        """Lleva el texto a una frase, en lugar de lo que se estuviera buscando."""
        self.search.clear()
        self._search_timer.stop()
        self._matches = []
        self._quote = next(iter(self._screen.phrase(quote)), None)
        self._paint()
        self._reveal()

    def _prepare_card(self) -> None:
        source = class_source(self._ai.settings, self._ai.store, self.path)
        if source is None:
            self.card.show_note("No se pudo leer esta clase para preparar su ficha.")
            return
        self.card.set_busy(True)
        worker = CardsWorker(self._ai, [source], self)
        worker.done.connect(self._on_card_ready)
        worker.start()

    def _on_card_ready(self, made: int, problem: str) -> None:
        self.card.set_busy(False)
        self._show_card()
        if not made:
            self.card.show_note(problem or "La ficha no se preparó.")

    # ── Acciones ──────────────────────────────────────────────────
    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self.view.toPlainText())
        self.copy_button.setText("Copiado")
        QTimer.singleShot(1600, self.copy_button, lambda: self.copy_button.setText("Copiar todo"))

    def _open_file(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.path)))

    def _ask(self) -> None:
        self.ask_requested.emit(str(self.path))
        self.accept()
