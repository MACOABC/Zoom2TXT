"""El panel de fuentes del asistente: qué clases y materiales lee para responder."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from zoom2txt.context import FULL_WORDS, study_order
from zoom2txt.gui import lucide, style, widgets
from zoom2txt.gui.chat import source_badge, source_label
from zoom2txt.library import matches
from zoom2txt.question_scope import source_week
from zoom2txt.storage import StateStore

_ID = Qt.ItemDataRole.UserRole
_CHECKED, _UNCHECKED = Qt.CheckState.Checked, Qt.CheckState.Unchecked
LAST_MIDTERM_WEEK = 7


def _is_class(source: dict) -> bool:
    return source["source_type"] == "transcript"


def _midterm(source: dict) -> bool:
    """Lo que no tiene semana, como el sílabo, sirve para los dos exámenes."""
    week = source_week(source)
    return week is None or week <= LAST_MIDTERM_WEEK


def _final(source: dict) -> bool:
    week = source_week(source)
    return week is None or week > LAST_MIDTERM_WEEK


# Lo que ofrece «Marcar», en grupos.
CHOICES = (
    (("Todas", lambda _: True), ("Ninguna", lambda _: False)),
    (("Semanas 1 a 7 (parcial)", _midterm), ("Semanas 8 a 16 (final)", _final)),
    (("Solo clases", _is_class), ("Solo materiales", lambda source: not _is_class(source))),
)


class SourcesPanel(QFrame):
    """Lista con casillas. Lo que se marca se recuerda la próxima vez."""

    changed = Signal()  # se marcó o desmarcó algo
    read_requested = Signal(object)  # una fuente
    remove_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumWidth(240)
        self.setMaximumWidth(400)
        self._store: StateStore | None = None
        self._sources: dict[int, dict] = {}
        self._items: list[QTreeWidgetItem] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Fuentes")
        title.setObjectName("h2")
        self.count_chip = widgets.chip()
        header.addWidget(title)
        header.addStretch()
        header.addWidget(self.count_chip)
        lay.addLayout(header)

        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.search = widgets.SearchField("Filtrar…")
        self.search.textChanged.connect(self._filter)
        self.mark_btn = widgets.button(
            "Marcar", "square-check", "secondary", "Elige de una vez qué leerá el asistente."
        )
        self.mark_menu = QMenu(self)
        self.mark_menu.aboutToShow.connect(self._fill_mark_menu)
        self.mark_btn.setMenu(self.mark_menu)
        tools.addWidget(self.search, 1)
        tools.addWidget(self.mark_btn)
        lay.addLayout(tools)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(14)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.itemDoubleClicked.connect(self._read)
        lay.addWidget(self.tree, 1)

        self.empty = QLabel(
            "Aún no hay fuentes en este curso. Tus transcripciones se añaden solas; usa «Añadir» "
            "para sumar PDF, diapositivas o Word."
        )
        self.meter = QLabel("")
        for label in (self.empty, self.meter):
            label.setObjectName("faint")
            label.setWordWrap(True)
            lay.addWidget(label)

        # Marcar un curso entero cambia muchas casillas seguidas: se guardan juntas.
        self._save_timer = QTimer(self, singleShot=True, interval=0)
        self._save_timer.timeout.connect(self._save)
        self.tree.itemChanged.connect(lambda: self._save_timer.start())

    # ── Contenido ─────────────────────────────────────────────────
    def show_sources(self, store: StateStore, sources: list[dict], by_course: bool) -> None:
        """Muestra estas fuentes, agrupadas por curso si son de varios."""
        self._save()  # lo último que se marcó en la lista anterior
        self._store = store
        self._sources = {source["id"]: source for source in sources}
        self._items = []
        self.tree.blockSignals(True)
        self.tree.clear()
        self.tree.setRootIsDecorated(by_course)
        courses: dict[str, QTreeWidgetItem] = {}
        for source in sorted(sources, key=lambda s: (s["course_name"], not _is_class(s), study_order(s))):
            parent = self.tree
            if by_course:
                name = source["course_name"]
                parent = courses.get(name) or courses.setdefault(name, self._course_item(name))
            self._items.append(self._source_item(parent, source))
        for item in courses.values():
            item.setExpanded(True)
        self.tree.blockSignals(False)
        self._filter()
        self._show_counts()

    def _course_item(self, name: str) -> QTreeWidgetItem:
        item = QTreeWidgetItem(self.tree, [name])
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        item.setToolTip(0, name)
        return item

    @staticmethod
    def _source_item(parent, source: dict) -> QTreeWidgetItem:
        icon, kind = source_badge(source["source_type"])
        item = QTreeWidgetItem(parent, [source_label(source["title"], source["source_type"])])
        item.setData(0, _ID, source["id"])
        item.setCheckState(0, _CHECKED if source["is_active"] else _UNCHECKED)
        item.setIcon(0, lucide.icon(icon, style.FAINT, 15))
        item.setToolTip(
            0,
            f"{source['title']}\n{kind} · {source['course_name']} · "
            f"{widgets.number(source['word_count'])} palabras\n{source['file_path']}",
        )
        return item

    def items(self) -> list[tuple[QTreeWidgetItem, dict]]:
        return [(item, self._sources[item.data(0, _ID)]) for item in self._items]

    def sources(self) -> list[dict]:
        return list(self._sources.values())

    def active(self) -> list[dict]:
        """Las fuentes marcadas."""
        self._save()
        return [source for source in self._sources.values() if source["is_active"]]

    # ── Marcar ────────────────────────────────────────────────────
    def mark(self, wanted: Callable[[dict], bool]) -> None:
        """Marca las fuentes que cumplen la condición y desmarca las demás."""
        self.tree.blockSignals(True)
        for item, source in self.items():
            item.setCheckState(0, _CHECKED if wanted(source) else _UNCHECKED)
        self.tree.blockSignals(False)
        self.tree.viewport().update()
        self._save()

    def _save(self) -> None:
        self._save_timer.stop()
        states = {}
        for item, source in self.items():
            checked = item.checkState(0) == _CHECKED
            if checked != source["is_active"]:
                source["is_active"] = states[source["id"]] = checked
        if states:
            self._store.set_sources_active(states)
            self._show_counts()
            self.changed.emit()

    def _fill_mark_menu(self) -> None:
        self.mark_menu.clear()
        if self.search.text().strip():
            seen = {source["id"] for item, source in self.items() if not item.isHidden()}
            self.mark_menu.addAction(
                f"Solo las que se ven ({len(seen)})",
                lambda: self.mark(lambda source: source["id"] in seen),
            )
            self.mark_menu.addSeparator()
        for group in CHOICES:
            for text, wanted in group:
                self.mark_menu.addAction(text, lambda wanted=wanted: self.mark(wanted))
            self.mark_menu.addSeparator()

    def _show_counts(self) -> None:
        active = [source for source in self._sources.values() if source["is_active"]]
        words = sum(source["word_count"] for source in active)
        self.count_chip.setText(f"{len(active)}/{len(self._sources)} activas")
        widgets.set_tone(self.count_chip, "success" if active else "")
        self.empty.setVisible(not self._sources)
        self.tree.setVisible(bool(self._sources))
        if not active:
            text = "Sin fuentes marcadas, el asistente responde con conocimiento general y lo avisa."
        elif words <= FULL_WORDS["chat"]:
            text = (
                f"{widgets.number(words)} palabras: caben completas, el asistente leerá todo el texto."
            )
        else:
            text = (
                f"{widgets.number(words)} palabras: no caben enteras. Leerá completas las clases que "
                "nombres («semana 5», «la última clase») o los fragmentos que mejor calcen con tu "
                "pregunta."
            )
        self.meter.setText(text)

    # ── Filtrar y abrir ───────────────────────────────────────────
    def _filter(self) -> None:
        query = self.search.text()
        for item, source in self.items():
            item.setHidden(not matches(query, f"{item.text(0)} {source['title']}"))
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            if top.childCount():
                top.setHidden(all(top.child(j).isHidden() for j in range(top.childCount())))

    def _source_at(self, item: QTreeWidgetItem | None) -> dict | None:
        return self._sources.get(item.data(0, _ID)) if item else None

    def _read(self, item: QTreeWidgetItem) -> None:
        if source := self._source_at(item):
            self.read_requested.emit(source)

    def _context_menu(self, position) -> None:
        source = self._source_at(self.tree.itemAt(position))
        if source is None:
            return
        menu = QMenu(self)
        menu.addAction("Leer en Zoom2TXT", lambda: self.read_requested.emit(source))
        menu.addAction("Usar solo esta fuente", lambda: self.mark(lambda other: other is source))
        menu.addSeparator()
        menu.addAction(
            "Quitar del asistente (no borra el archivo)", lambda: self.remove_requested.emit(source)
        )
        menu.exec(self.tree.viewport().mapToGlobal(position))
