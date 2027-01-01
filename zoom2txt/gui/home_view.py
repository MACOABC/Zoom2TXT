"""Inicio: el ciclo de un vistazo y el siguiente paso recomendado.

Lee solo lo guardado en esta PC; no se conecta a Blackboard, Zoom ni Gemini."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import class_cards
from zoom2txt.blackboard import weeks
from zoom2txt.config import Settings, credentials_status
from zoom2txt.gui import widgets
from zoom2txt.gui.activity_dock import summarize
from zoom2txt.gui.class_card import AgendaRow
from zoom2txt.gui.queue_controller import QueueController, entry_status
from zoom2txt.library import friendly_title
from zoom2txt.storage import StateStore
from zoom2txt.work_items import job_status, setup_notice
from zoom2txt.workflow import WorkLedger, local_now

PAGE_CLASSES, PAGE_LIBRARY, PAGE_ASSISTANT = 0, 3, 6
SHOWN = 6  # clases que caben en «Próximas por transcribir»
AGENDA_SHOWN = 4
WIDE = 900


def _clear(layout: QVBoxLayout) -> None:
    while layout.count():
        widget = layout.takeAt(0).widget()
        widget.hide()
        widget.deleteLater()


class _PendingRow(QWidget):
    def __init__(self, course: str, when: str, status: str, tone: str):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 7, 0, 7)
        lay.setSpacing(10)
        lay.addWidget(widgets.icon_label("video", "FAINT", 16), 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(1)
        text.addWidget(widgets.ElidedLabel(course))
        label = QLabel(when)
        label.setObjectName("faint")
        text.addWidget(label)
        lay.addLayout(text, 1)
        if tone != "neutral":  # todas están por transcribir: solo se dice lo que es distinto
            lay.addWidget(widgets.chip(status, tone), 0, Qt.AlignmentFlag.AlignVCenter)


class HomeView(QWidget):
    scan_requested = Signal()
    continue_requested = Signal(list)
    navigate_requested = Signal(int)
    setup_requested = Signal()
    read_requested = Signal(str, str, object)  # (ruta, título, opciones del lector)

    def __init__(self, settings: Settings, queue: QueueController, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._queue = queue
        self._wide: bool | None = None
        self.fixed_notice = ""  # la demostración explica aquí qué se está viendo
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        lay.addWidget(self._build_hero())
        self.setup_banner = widgets.Banner("", "warning", "Completar")
        self.setup_banner.action.clicked.connect(self.setup_requested)
        self.setup_banner.hide()
        lay.addWidget(self.setup_banner)

        kpis = QHBoxLayout()
        kpis.setSpacing(12)
        self.kpi_pending = widgets.KpiCard("inbox", "Por transcribir", "WARNING")
        self.kpi_done = widgets.KpiCard("circle-check", "Clases transcritas", "SUCCESS")
        self.kpi_sources = widgets.KpiCard("sparkles", "Fuentes en el asistente", "VIOLET")
        for card, page in (
            (self.kpi_pending, PAGE_CLASSES),
            (self.kpi_done, PAGE_LIBRARY),
            (self.kpi_sources, PAGE_ASSISTANT),
        ):
            card.set_clickable(True)
            card.clicked.connect(lambda page=page: self.navigate_requested.emit(page))
            kpis.addWidget(card, 1)
        lay.addLayout(kpis)

        self.lower = QGridLayout()
        self.lower.setSpacing(12)
        self.lower.addWidget(self._build_cycle(), 0, 0)
        self.lower.addWidget(self._build_agenda(), 1, 0)
        self._build_next()
        lay.addLayout(self.lower)
        lay.addStretch()
        queue.changed.connect(self._refresh_hero)
        self._overview = WorkLedger(settings).overview()

    def _build_hero(self) -> QFrame:
        hero = QFrame()
        hero.setObjectName("cardAccent")
        row = QHBoxLayout(hero)
        row.setContentsMargins(22, 20, 22, 20)
        row.setSpacing(18)
        copy = QVBoxLayout()
        copy.setSpacing(4)
        self.eyebrow = QLabel()
        self.eyebrow.setObjectName("eyebrow")
        self.headline = QLabel()
        self.headline.setObjectName("h1")
        self.headline.setWordWrap(True)
        self.summary = QLabel()
        self.summary.setObjectName("muted")
        self.summary.setWordWrap(True)
        for label in (self.eyebrow, self.headline, self.summary):
            copy.addWidget(label)
        row.addLayout(copy, 1)
        actions = QVBoxLayout()
        actions.setSpacing(8)
        self.main_btn = widgets.button("", "play", "primary")
        self.main_btn.setMinimumWidth(210)
        self.main_btn.clicked.connect(lambda: self._main_action())
        self.scan_btn = widgets.button("Buscar clases nuevas", "search", "secondary")
        self.scan_btn.clicked.connect(self.scan_requested)
        actions.addWidget(self.main_btn)
        actions.addWidget(self.scan_btn)
        row.addLayout(actions)
        return hero

    def _build_cycle(self) -> widgets.Card:
        self.cycle_card = widgets.Card("Avance por semana")
        self.week_strip = widgets.WeekStrip(weeks.WEEKS_IN_TERM)
        self.cycle_card.body.addWidget(self.week_strip)
        legend = QHBoxLayout()
        legend.setSpacing(8)
        legend.addWidget(widgets.chip("Completa", "success"))
        legend.addWidget(widgets.chip("Con pendientes", "warning"))
        legend.addWidget(widgets.chip("Sin clases publicadas"))
        legend.addStretch()
        self.cycle_card.body.addLayout(legend)
        return self.cycle_card

    def _build_agenda(self) -> widgets.Card:
        self.agenda_card = widgets.Card("Lo que viene")
        self.agenda_btn = widgets.button("Ver todo", None, "ghost")
        self.agenda_btn.setCheckable(True)
        self.agenda_btn.toggled.connect(self._refresh_agenda)
        self.agenda_card.add_action(self.agenda_btn)
        self.agenda_list = QVBoxLayout()
        self.agenda_list.setSpacing(0)
        self.agenda_card.body.addLayout(self.agenda_list)
        self.agenda_empty = widgets.EmptyState(
            "calendar-clock",
            "Nada a la vista",
            "Cuando un profesor mencione un examen, una entrega o una tarea, aparecerá aquí.",
        )
        self.agenda_card.body.addWidget(self.agenda_empty)
        self.agenda_card.body.addStretch()
        return self.agenda_card

    def _build_next(self) -> None:
        self.next_card = widgets.Card("Próximas por transcribir")
        self.next_btn = widgets.button("Ver todas", "arrow-right", "ghost")
        self.next_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.next_btn.clicked.connect(lambda: self.navigate_requested.emit(PAGE_CLASSES))
        self.next_card.add_action(self.next_btn)
        self.next_list = QVBoxLayout()
        self.next_list.setSpacing(0)
        self.next_card.body.addLayout(self.next_list)
        self.next_empty = widgets.EmptyState(
            "circle-check", "Nada pendiente", "Aquí aparecen las clases que falta transcribir."
        )
        self.next_card.body.addWidget(self.next_empty)
        self.next_card.body.addStretch()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        wide = self.width() >= WIDE
        if wide != self._wide:
            self._wide = wide
            place = (0, 1, 2, 1) if wide else (2, 0, 1, 1)
            self.lower.addWidget(self.next_card, *place)
            self.lower.setColumnStretch(0, 3)
            self.lower.setColumnStretch(1, 2 if wide else 0)

    # ── Datos ─────────────────────────────────────────────────────
    def refresh(self, overview: dict | None = None) -> None:
        ledger = WorkLedger(self._settings)
        self._overview = overview or ledger.overview()
        self._refresh_hero()
        self._refresh_setup()
        pending = self._overview["pending"]
        published = self._overview["inventory"]
        stats = ledger.store.knowledge_stats()
        self.kpi_pending.set_value(str(len(pending)), "en la última búsqueda")
        self.kpi_done.set_value(
            str(self._overview["transcribed"]), f"de {published} publicadas en el ciclo"
        )
        words = f"{widgets.number(stats['words'])} palabras para consultar"
        self.kpi_sources.set_value(
            str(stats["sources"]), words if stats["words"] else "se añaden solas"
        )
        has_term = weeks.parse_start(self._settings.term_start) is not None
        self.week_strip.set_data(self._overview["by_week"], self._overview["current_week"])
        self.week_strip.setVisible(has_term)
        self.cycle_card.set_subtitle(
            "Clases transcritas sobre publicadas en cada semana."
            if has_term
            else "Indica el inicio de clases en la página Clases para ver tu avance."
        )
        self._refresh_next(pending, ledger)
        self._refresh_agenda()

    def _refresh_agenda(self) -> None:
        store = StateStore(self._settings)
        today = local_now().date()
        items = class_cards.agenda(store, today)
        _clear(self.agenda_list)
        for item in items if self.agenda_btn.isChecked() else items[:AGENDA_SHOWN]:
            if self.agenda_list.count():
                self.agenda_list.addWidget(widgets.divider())
            row = AgendaRow(item, today)
            row.clicked.connect(lambda item=item: self._open_notice(item))
            row.done.connect(lambda item=item: self._finish_notice(item))
            self.agenda_list.addWidget(row)
        self.agenda_empty.setVisible(not items)
        self.agenda_btn.setVisible(len(items) > AGENDA_SHOWN)
        self.agenda_btn.setText("Ver menos" if self.agenda_btn.isChecked() else f"Ver los {len(items)}")
        self.agenda_card.set_subtitle(
            "Lo que pidieron o anunciaron tus profesores en clase." if items else ""
        )

    def _open_notice(self, item: class_cards.Upcoming) -> None:
        title = friendly_title(item.source["title"], with_course=True)
        self.read_requested.emit(item.source["file_path"], title, {"quote": item.notice["quote"]})

    def _finish_notice(self, item: class_cards.Upcoming) -> None:
        class_cards.set_done(StateStore(self._settings), item)
        self._refresh_agenda()

    def _refresh_next(self, pending: list[dict], ledger: WorkLedger) -> None:
        _clear(self.next_list)
        monday = weeks.parse_start(self._settings.term_start)
        jobs = ledger.store.get_many("job")
        for index, record in enumerate(pending[:SHOWN]):
            if index:
                self.next_list.addWidget(widgets.divider())
            entry = self._queue.find(record["id"])
            status, tone = (
                entry_status(entry, self._queue.step)
                if entry
                else job_status(jobs.get(record["id"], {}))
            )
            day = date.fromisoformat(record["start_time"][:10])
            week = weeks.week_of_str(monday, record["start_time"]) if monday else None
            when = f"{day:%d/%m/%Y}" + (f" · Semana {week}" if week else "")
            self.next_list.addWidget(_PendingRow(record["course_name"], when, status, tone))
        self.next_empty.setVisible(not pending)
        self.next_btn.setVisible(len(pending) > SHOWN)
        self.next_card.set_subtitle("Primero las más antiguas" if pending else "")

    def _refresh_setup(self) -> None:
        if self.fixed_notice:
            self.setup_banner.show_message(self.fixed_notice, "info")
            self.setup_banner.action.hide()
            return
        missing = credentials_status(self._settings)
        self.setup_banner.setVisible(bool(missing))
        if missing:
            self.setup_banner.show_message(setup_notice(missing), "warning")

    def _refresh_hero(self) -> None:
        """El estado de hoy y un solo botón principal: lo que más conviene hacer ahora."""
        current = self._overview["current_week"]
        self.eyebrow.setText(f"SEMANA {current} DE {weeks.WEEKS_IN_TERM}" if current else "TU CICLO")
        pending = len(self._overview["pending"])
        unfinished = self._queue.unfinished()
        self.scan_btn.show()
        if self._queue.running():
            state = summarize(self._queue)
            self._show(state.title, state.text, "Ver el avance", "activity", self._open_classes)
        elif unfinished:
            state = summarize(self._queue)
            self._show(
                state.title,
                state.text,
                "Continuar",
                "play",
                lambda: self.continue_requested.emit(unfinished),
            )
        elif pending:
            noun = "clase por transcribir" if pending == 1 else "clases por transcribir"
            partial = " La última búsqueda no pudo revisar todos los cursos."
            self._show(
                f"Tienes {pending} {noun}",
                "Elige cuáles y la app hace el resto: puedes minimizarla mientras trabaja."
                + (partial if self._overview["partial"] else ""),
                "Elegir clases",
                "list-checks",
                self._open_classes,
            )
        else:
            known = bool(self._overview["courses"])
            self.scan_btn.hide()
            self._show(
                "Estás al día" if known else "Empieza buscando tus clases",
                "Busca de nuevo cuando tus profesores publiquen grabaciones."
                if known
                else "La app entra a tu Blackboard y encuentra las grabaciones de cada curso.",
                "Buscar clases nuevas",
                "search",
                self.scan_requested.emit,
            )

    def _show(
        self, headline: str, summary: str, button: str, icon: str, action: Callable[[], None]
    ) -> None:
        self.headline.setText(headline)
        self.summary.setText(summary)
        self.main_btn.setText(button)
        widgets.set_icon(self.main_btn, icon, "ON_ACCENT")
        self._main_action = action

    def _open_classes(self) -> None:
        self.navigate_requested.emit(PAGE_CLASSES)
