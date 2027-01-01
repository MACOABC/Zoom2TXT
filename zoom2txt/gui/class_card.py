"""La ficha de una clase en pantalla: el panel del lector y las filas de la agenda."""

from __future__ import annotations

from datetime import date, timedelta

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.ai_models import model_label
from zoom2txt.blackboard.weeks import short_date
from zoom2txt.class_cards import Upcoming, calendar_url, to_markdown
from zoom2txt.gui import widgets
from zoom2txt.library import friendly_title

KINDS = {  # tipo de aviso → (nombre, ícono, color)
    "examen": ("Examen", "file-check", "ERROR"),
    "entrega": ("Entrega", "upload", "WARNING"),
    "tarea": ("Tarea", "pencil", "LINK"),
    "aviso": ("Aviso", "bell", "INFO"),
}
PANEL_WIDTH = 330


def day_text(day: date, whole_week: bool) -> str:
    return f"semana del {day:%d/%m}" if whole_week else short_date(day, year=False)


def due(day: date, whole_week: bool, today: date) -> tuple[str, str]:
    """(cuánto falta, color) de algo con fecha."""
    if whole_week:
        left = (day - today + timedelta(days=today.weekday())).days // 7
        return {0: ("esta semana", "warning"), 1: ("próxima semana", "info")}.get(
            left, (day_text(day, True), "")
        )
    left = (day - today).days
    if left < 7:
        return {0: ("hoy", "error"), 1: ("mañana", "warning")}.get(left, (f"en {left} días", "warning"))
    return day_text(day, False), "info" if left < 14 else ""


def _text(text: str, name: str = "", wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


class CardRow(widgets.Clickable):
    """Un tema o un aviso: al pulsarlo se va a la frase de la clase de donde salió."""

    def __init__(self, title: str, text: str, place: str = "", icon: tuple[str, str] | None = None):
        super().__init__()
        self.setObjectName("cardRow")
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(8, 7, 8, 7)
        self.row.setSpacing(9)
        if icon:
            self.row.addWidget(widgets.icon_label(*icon, 16), 0, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout()
        column.setSpacing(2)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(_text(title, "h3"), 1)
        if place:
            head.addWidget(_text(place, "faint", wrap=False), 0, Qt.AlignmentFlag.AlignTop)
        column.addLayout(head)
        column.addWidget(_text(text, "muted"))
        self.row.addLayout(column, 1)
        self.setAccessibleName(f"{title}. {text}")


class AgendaRow(CardRow):
    """Algo que viene: qué es, de qué curso y cuánto falta."""

    done = Signal()

    def __init__(self, item: Upcoming, today: date):
        notice, source = item.notice, item.source
        name, icon, tone = KINDS[notice["kind"]]
        told = friendly_title(source["title"])
        super().__init__(
            notice["text"], f"{name} · {source['course_name']} · {told}", icon=(icon, tone)
        )
        left, color = due(item.day, notice["whole_week"], today) if item.day else ("sin fecha", "")
        chip = widgets.chip(left, color)
        if item.day:
            chip.setToolTip(day_text(item.day, notice["whole_week"]))
        self.row.addWidget(chip, 0, Qt.AlignmentFlag.AlignTop)
        if item.day:
            save = widgets.icon_button("calendar-days", "Agregar a tu Google Calendar")
            save.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(calendar_url(item))))
            self.row.addWidget(save, 0, Qt.AlignmentFlag.AlignTop)
        finish = widgets.icon_button("check", "Listo: quitarlo de la agenda")
        finish.clicked.connect(self.done)
        self.row.addWidget(finish, 0, Qt.AlignmentFlag.AlignTop)
        self.set_clickable()
        self.setToolTip("Leer lo que se dijo en clase")


class ClassCardPanel(QScrollArea):
    """Resumen, temas y avisos de la clase que se está leyendo."""

    quote_requested = Signal(str)  # llevar el texto a esa frase
    prepare_requested = Signal()

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self._title = title
        self._card: dict = {}
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedWidth(PANEL_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        content = QWidget()
        content.setObjectName("plain")
        self._lay = QVBoxLayout(content)
        self._lay.setContentsMargins(0, 0, 10, 0)
        self._lay.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(2)
        head.addWidget(_text("FICHA DE LA CLASE", "eyebrow", wrap=False), 1)
        self.copy_btn = widgets.icon_button("copy", "Copiar la ficha para pegarla en tus apuntes")
        self.copy_btn.clicked.connect(self._copy)
        self.redo_btn = widgets.icon_button("refresh-cw", "Volver a preparar la ficha")
        self.redo_btn.clicked.connect(self.prepare_requested)
        head.addWidget(self.copy_btn)
        head.addWidget(self.redo_btn)
        self._lay.addLayout(head)
        self.note = _text("", "muted")
        self._lay.addWidget(self.note)
        self.prepare_btn = widgets.button("Preparar la ficha", "sparkles", "secondary")
        self.prepare_btn.clicked.connect(self.prepare_requested)
        self._lay.addWidget(self.prepare_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self._body = QVBoxLayout()
        self._body.setSpacing(4)
        self._lay.addLayout(self._body)
        self._lay.addStretch()
        self.setWidget(content)

    def show_card(self, card: dict, outdated: bool = False) -> None:
        self._card = card
        self._clear()
        self.copy_btn.show()
        self.redo_btn.setVisible(True)
        self.prepare_btn.hide()
        self.note.setVisible(outdated)
        self.note.setText("El texto cambió después de preparar esta ficha. Puedes rehacerla.")
        self._body.addWidget(_text(card["summary"]))
        self._section("Temas")
        for topic in card["topics"]:
            self._row(CardRow(topic["title"], topic["idea"], topic["locator"]), topic)
        if card["notices"]:
            self._section("Lo que pidió o anunció")
        for notice in card["notices"]:
            name, icon, tone = KINDS[notice["kind"]]
            if notice["date"]:
                name += f" · {day_text(date.fromisoformat(notice['date']), notice['whole_week'])}"
            self._row(CardRow(name, notice["text"], notice["locator"], (icon, tone)), notice)
        self._body.addSpacing(6)
        self._body.addWidget(
            _text(
                f"La preparó {model_label(card['model'])} y puede equivocarse. Pulsa un tema para "
                "leer lo que se dijo en clase.",
                "faint",
            )
        )

    def show_missing(self, ready: bool) -> None:
        """Esta clase todavía no tiene ficha."""
        self._card = {}
        self._clear()
        self.copy_btn.hide()
        self.redo_btn.hide()
        self.prepare_btn.setVisible(ready)
        self.show_note(
            "Un resumen, los temas con su minuto y las tareas y fechas que mencionó el profesor."
            if ready
            else "Para preparar la ficha hace falta tu clave de Gemini. Agrégala en Ajustes → Cuentas."
        )

    def show_note(self, text: str) -> None:
        self.note.setText(text)
        self.note.show()

    def set_busy(self, busy: bool) -> None:
        self.prepare_btn.setEnabled(not busy)
        self.redo_btn.setEnabled(not busy)
        if busy:
            self.show_note("Leyendo la clase para preparar la ficha…")

    def _section(self, title: str) -> None:
        self._body.addSpacing(10)
        self._body.addWidget(_text(title, "h2"))

    def _row(self, row: CardRow, item: dict) -> None:
        if item["quote"]:
            row.set_clickable()
            row.setToolTip("Leer lo que se dijo")
            row.clicked.connect(lambda: self.quote_requested.emit(item["quote"]))
        self._body.addWidget(row)

    def _clear(self) -> None:
        while self._body.count():
            widget = self._body.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _copy(self) -> None:
        QApplication.clipboard().setText(to_markdown(self._title, self._card))
