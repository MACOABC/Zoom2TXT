"""Biblioteca: tus transcripciones, para encontrarlas por nombre, curso o por lo que se dijo.

Cada una se lee en el lector integrado o se lleva al asistente."""

from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import class_cards, library
from zoom2txt.assistant import Assistant
from zoom2txt.config import Settings
from zoom2txt.gui import files, widgets
from zoom2txt.gui.charts import BarChart
from zoom2txt.gui.command_palette import highlight_snippet
from zoom2txt.gui.workers import CardsWorker
from zoom2txt.knowledge import sync_transcripts
from zoom2txt.search import find_text
from zoom2txt.security import redact
from zoom2txt.storage import StateStore

PATH_ROLE = Qt.ItemDataRole.UserRole
SEARCH_ROLE = Qt.ItemDataRole.UserRole + 2  # el texto por el que se encuentra la fila
MIN_CONTENT_QUERY = 3


class LibraryLoader(QThread):
    loaded = Signal(object)
    without_card = Signal(object)  # las clases que todavía no tienen ficha
    failed = Signal(str)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = copy.copy(settings)

    def run(self):
        try:
            self.loaded.emit(library.scan_library(self._settings, self.isInterruptionRequested))
            sync_transcripts(self._settings, cancelled=self.isInterruptionRequested)
            self.without_card.emit(class_cards.missing(StateStore(self._settings)))
        except Exception as exc:  # noqa: BLE001 — la pantalla muestra el motivo
            self.failed.emit(redact(exc))


class _HitRow(QWidget):
    """Una coincidencia dentro del texto de una clase."""

    def __init__(self, hit: dict):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(2)
        title = library.friendly_title(hit["title"], is_class=hit["source_type"] == "transcript")
        head = widgets.ElidedLabel(
            " · ".join(filter(None, (title, hit["course_name"], hit["locator"])))
        )
        head.setObjectName("h3")
        excerpt = QLabel(highlight_snippet(hit["snippet"]))
        excerpt.setTextFormat(Qt.TextFormat.RichText)
        excerpt.setObjectName("muted")
        excerpt.setWordWrap(True)
        lay.addWidget(head)
        lay.addWidget(excerpt)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)


class LibraryView(QWidget):
    ask_requested = Signal(str)
    read_requested = Signal(str, object)  # (ruta, opciones del lector)

    def __init__(
        self,
        settings: Settings,
        make_assistant: Callable[[Settings, StateStore], Assistant] = Assistant,
    ):
        super().__init__()
        self._settings = settings
        self._make_assistant = make_assistant
        self._loader: LibraryLoader | None = None
        self._cards_worker: CardsWorker | None = None
        self._without_card: list[dict] = []
        self._store = StateStore(settings)
        self._hits: list[dict] = []
        self._count = ""  # lo que se dice cuando no hay una clase elegida
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        lay.addLayout(self._build_filters())
        self.cards_banner = widgets.Banner("", "info", "Preparar fichas")
        self.cards_banner.action.clicked.connect(self._prepare_or_stop)
        self.cards_banner.hide()
        lay.addWidget(self.cards_banner)

        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.card_txt = widgets.KpiCard("file-check", "Transcripciones", "SUCCESS")
        self.card_words = widgets.KpiCard("text-search", "Palabras", "LINK")
        self.card_videos = widgets.KpiCard("hard-drive", "Videos en disco", "INFO")
        for card in (self.card_txt, self.card_words, self.card_videos):
            cards.addWidget(card, 1)
        self.cards = QWidget()
        cards.setContentsMargins(0, 0, 0, 0)
        self.cards.setLayout(cards)
        lay.addWidget(self.cards)

        self.table = widgets.data_table(
            (("Clase", 0), ("Curso", 0), ("Palabras", 100), ("Guardada", 120)), rows=6, select=True
        )
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(self._read)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        lay.addWidget(self.table, 3)
        self.empty = widgets.EmptyState(
            "library",
            "Tu biblioteca está vacía",
            "Cuando transcribas una clase, su texto aparecerá aquí para leerlo, buscar en él y "
            "consultarlo con el asistente.",
        )
        self.empty.setObjectName("card")
        self.empty.hide()
        lay.addWidget(self.empty, 3)
        lay.addLayout(self._build_actions())

        self.hits_title = QLabel("Dentro de tus clases")
        self.hits_title.setObjectName("eyebrow")
        self.hits_list = QListWidget()
        self.hits_list.setObjectName("palette")
        self.hits_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.hits_list.setMinimumHeight(180)
        self.hits_list.itemActivated.connect(self._open_hit)
        self.hits_list.itemClicked.connect(self._open_hit)
        self.hits_title.hide()
        self.hits_list.hide()
        lay.addWidget(self.hits_title)
        lay.addWidget(self.hits_list, 2)

        charts = QHBoxLayout()
        charts.setContentsMargins(0, 0, 0, 0)
        charts.setSpacing(12)
        self.chart_week = BarChart("Clases por semana", [])
        self.chart_course = BarChart("Clases por curso", [], accent="VIOLET")
        charts.addWidget(self.chart_week, 1)
        charts.addWidget(self.chart_course, 1)
        self.charts = QWidget()
        self.charts.setLayout(charts)
        lay.addWidget(self.charts)

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(180)
        self._filter_timer.timeout.connect(self._apply_filter)

    def _build_filters(self) -> QHBoxLayout:
        top = QHBoxLayout()
        top.setSpacing(8)
        self.search = widgets.SearchField("Buscar por nombre, curso o por algo dicho en clase…")
        self.search.textChanged.connect(lambda: self._filter_timer.start())
        self.course_filter = QComboBox()
        self.course_filter.setAccessibleName("Filtrar la biblioteca por curso")
        self.course_filter.setMinimumWidth(190)
        self.course_filter.currentIndexChanged.connect(lambda: self._apply_filter())
        folder = widgets.button("Abrir carpeta", "folder-open", "secondary")
        folder.clicked.connect(lambda: files.open_folder(self._settings.transcripts_dir))
        refresh = widgets.icon_button("refresh-cw", "Actualizar la biblioteca")
        refresh.clicked.connect(self.refresh)
        top.addWidget(self.search, 1)
        top.addWidget(self.course_filter)
        top.addWidget(folder)
        top.addWidget(refresh)
        return top

    def _build_actions(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        self.hint = QLabel()
        self.hint.setObjectName("muted")
        self.hint.setWordWrap(True)
        row.addWidget(self.hint, 1)
        self.actions = (
            ("Leer", "book-open", self._read),
            ("Preguntar al asistente", "sparkles", self._ask),
            ("Copiar el texto", "copy", self._copy),
            ("Mostrar en su carpeta", "folder-open", self._reveal),
        )
        self.action_buttons = []
        for text, icon, run in self.actions[:2]:
            button = widgets.button(text, icon, "secondary")
            button.clicked.connect(run)
            button.hide()
            row.addWidget(button)
            self.action_buttons.append(button)
        return row

    # ── Estado ────────────────────────────────────────────────────
    def busy(self) -> bool:
        return self._loading() or self._preparing()

    def _loading(self) -> bool:
        return self._loader is not None and self._loader.isRunning()

    def _preparing(self) -> bool:
        return self._cards_worker is not None and self._cards_worker.isRunning()

    def stop(self) -> None:
        if self._loader is not None:
            self._loader.requestInterruption()
        if self._cards_worker is not None:
            self._cards_worker.cancel()

    def settings_changed(self) -> None:
        previous, self._store = self._store, StateStore(self._settings)
        if self._store.namespace != previous.namespace:  # nada de la otra cuenta queda a la vista
            self._show_without_card([])
            self._loaded(library.LibraryStats())
        if self.isVisible():
            self.refresh()

    # ── Datos ─────────────────────────────────────────────────────
    def refresh(self) -> None:
        if self._loading():
            return
        if not self.table.rowCount():
            self.hint.setText("Leyendo tus transcripciones…")
        self._loader = LibraryLoader(self._settings, self)
        self._loader.loaded.connect(self._loaded)
        self._loader.without_card.connect(self._show_without_card)
        self._loader.failed.connect(
            lambda text: self.hint.setText("No se pudo leer la biblioteca: " + text)
        )
        self._loader.start()

    def _loaded(self, stats: library.LibraryStats) -> None:
        count = len(stats.items)
        words = widgets.number(stats.total_words)
        average = round(stats.total_words / count) if count else 0
        courses = len(stats.by_course)
        self.card_txt.set_value(str(count), f"de {courses} curso{'s' if courses != 1 else ''}")
        self.card_words.set_value(words, f"unas {average} por clase" if count else "")
        self.card_videos.set_value(str(stats.videos), library.human_size(stats.videos_size))
        self.chart_week.set_data([(f"S{week}", n) for week, n in sorted(stats.by_week.items())])
        self.chart_course.set_data(stats.by_course.most_common())
        self._fill_courses(stats)
        self._fill_table(stats)
        self._apply_filter()

    def _fill_courses(self, stats: library.LibraryStats) -> None:
        previous = self.course_filter.currentData()
        self.course_filter.blockSignals(True)
        self.course_filter.clear()
        self.course_filter.addItem("Todos los cursos", "")
        for name, count in sorted(stats.by_course.items(), key=lambda row: library.fold(row[0])):
            self.course_filter.addItem(f"{name} ({count})", name)
        self.course_filter.setCurrentIndex(max(0, self.course_filter.findData(previous)))
        self.course_filter.blockSignals(False)

    def _fill_table(self, stats: library.LibraryStats) -> None:
        selected = self._selected_path()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(stats.items))
        for row, item in enumerate(sorted(stats.items, key=lambda x: x.modified, reverse=True)):
            title = library.friendly_title(item.name)
            name = widgets.SortItem(title, item.order)
            name.setToolTip(item.name)
            name.setData(PATH_ROLE, str(item.path))
            name.setData(SEARCH_ROLE, f"{title} {item.name} {item.course}")
            course = QTableWidgetItem(item.course)
            course.setToolTip(item.course)
            words = widgets.SortItem(widgets.number(item.words), item.words)
            saved = widgets.SortItem(f"{item.modified:%d/%m/%Y}", item.modified)
            for column, cell in enumerate((name, course, words, saved)):
                self.table.setItem(row, column, cell)
        self.table.setSortingEnabled(True)
        for row in range(self.table.rowCount()):
            if selected and self.table.item(row, 0).data(PATH_ROLE) == selected:
                self.table.selectRow(row)

    # ── Fichas que faltan ─────────────────────────────────────────
    def _show_without_card(self, sources: list[dict]) -> None:
        if self._preparing():
            return
        self._without_card = sources
        self.cards_banner.hide()
        self.cards_banner.action.setText("Preparar fichas")
        if sources and self._settings.class_cards:
            count = widgets.plural(len(sources), "clase todavía no tiene", "clases todavía no tienen")
            self.cards_banner.show_message(
                f"{count} ficha: su resumen, sus temas con el minuto y las tareas y fechas que "
                "mencionó el profesor. Gemini las prepara con el texto que ya tienes."
            )

    def _prepare_or_stop(self) -> None:
        if self._preparing():
            self._cards_worker.cancel()
            self.cards_banner.setText("Deteniendo…")
            return
        ai = self._make_assistant(self._settings, self._store)
        self._cards_worker = CardsWorker(ai, self._without_card, self)
        self._cards_worker.progress.connect(self._show_cards_progress)
        self._cards_worker.done.connect(self._on_cards_done)
        self._cards_worker.start()
        self.cards_banner.action.setText("Detener")

    def _show_cards_progress(self, number: int, total: int, title: str) -> None:
        name = library.friendly_title(title, with_course=True)
        self.cards_banner.show_message(f"Preparando la ficha {number} de {total}: {name}…")

    def _on_cards_done(self, made: int, problem: str) -> None:
        self._cards_worker.wait()
        self._show_without_card(class_cards.missing(self._store))
        if problem:
            ready = widgets.plural(made, "ficha lista", "fichas listas")
            self.cards_banner.show_message(f"{ready}. Las demás quedan pendientes: {problem}", "warning")
        self._selection_changed()

    # ── Filtro y búsqueda de contenido ────────────────────────────
    def _apply_filter(self) -> None:
        query = self.search.text().strip()
        course = self.course_filter.currentData()
        total = self.table.rowCount()
        visible = 0
        for row in range(total):
            text = self.table.item(row, 0).data(SEARCH_ROLE)
            match = library.matches(query, text) and (
                not course or self.table.item(row, 1).text() == course
            )
            self.table.setRowHidden(row, not match)
            visible += match
        self._search_content(query)
        self.table.setVisible(total > 0)
        self.empty.setVisible(not total)
        self.cards.setVisible(total > 0 and not query)
        self.charts.setVisible(total > 0 and not query)
        if not total:
            self._count = ""
        elif query or course:
            self._count = f"{visible} de {total} transcripciones."
        else:
            self._count = "Elige una clase para ver de qué trató, o ábrela con doble clic."
        self._selection_changed()

    def _search_content(self, query: str) -> None:
        self._hits = []
        self.hits_list.clear()
        if len(query) >= MIN_CONTENT_QUERY:
            self._hits = find_text(self._store, query, limit=20)
        for hit in self._hits:
            item = QListWidgetItem(self.hits_list)
            row = _HitRow(hit)
            item.setSizeHint(QSize(0, max(56, row.sizeHint().height())))
            self.hits_list.setItemWidget(item, row)
        self.hits_title.setVisible(bool(self._hits))
        self.hits_list.setVisible(bool(self._hits))

    # ── Acciones sobre la clase elegida ───────────────────────────
    def _selected_path(self) -> str:
        rows = self.table.selectionModel().selectedRows()
        return rows[0].data(PATH_ROLE) if rows else ""

    def _selection_changed(self) -> None:
        """Los botones de la clase elegida y, si ya tiene ficha, de qué trató."""
        path = self._selected_path()
        for button in self.action_buttons:
            button.setVisible(bool(path))
        card = class_cards.find(self._store, path) if path else {}
        self.hint.setText(card.get("summary", "") or self._count)

    def _read(self) -> None:
        self.read_requested.emit(self._selected_path(), {"find": self.search.text().strip()})

    def _ask(self) -> None:
        self.ask_requested.emit(self._selected_path())

    def _copy(self) -> None:
        try:
            text = Path(self._selected_path()).read_text(encoding="utf-8", errors="replace")
        except OSError:
            self.hint.setText("No se pudo copiar: el archivo ya no está ahí o lo usa otro programa.")
            return
        QApplication.clipboard().setText(text)

    def _reveal(self) -> None:
        files.reveal(Path(self._selected_path()))

    def _open_hit(self, item: QListWidgetItem) -> None:
        hit = self._hits[self.hits_list.row(item)]
        options = {
            "find": self.search.text().strip(),
            "quote": hit["quote"],
            "source_id": hit["source_id"],
        }
        self.read_requested.emit(hit["path"], options)

    def _context_menu(self, position) -> None:
        index = self.table.indexAt(position)
        if not index.isValid():
            return
        self.table.selectRow(index.row())
        menu = QMenu(self)
        for text, _, run in self.actions:
            menu.addAction(text, run)
        menu.exec(self.table.viewport().mapToGlobal(position))
