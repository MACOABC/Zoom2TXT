"""Barra fija bajo las páginas: cómo va la cola y, desplegada, todos sus detalles."""

from __future__ import annotations

import html
from dataclasses import dataclass

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import logs
from zoom2txt.core.pipeline import STAGES
from zoom2txt.gui import style, widgets
from zoom2txt.gui.queue_controller import STEPS, Entry, QueueController, entry_status
from zoom2txt.library import friendly_title
from zoom2txt.security import redact

ROW_HEIGHT = 36
_TONE_COLORS = {"info": "ACCENT", "success": "SUCCESS", "warning": "WARNING", "error": "ERROR"}


@dataclass(frozen=True)
class Summary:
    title: str
    text: str = ""
    tone: str = "neutral"
    active: bool = False


def _count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number == 1 else plural}"


def summarize(queue: QueueController) -> Summary:
    """La cola en una línea: qué hace ahora, por qué espera o cómo terminó."""
    states = [entry.state for entry in queue.entries]
    name = friendly_title(queue.current.name, with_course=True) if queue.current else ""
    if queue.pausing:
        return Summary("Pausando…", "Se detiene al guardar lo que está haciendo.", "warning", True)
    if queue.waiting:
        seconds, reason = queue.waiting
        minutes, rest = divmod(seconds, 60)
        text = f"Vuelve a intentarlo en {minutes}:{rest:02d}"
        return Summary(reason, f"{text} · {name}" if name else text, "warning", True)
    if queue.running():
        number, total = queue.position()
        if not name:
            return Summary("Preparando la cola…", tone="info", active=True)
        step = STEPS[queue.step]
        if queue.fraction >= 0:
            step += f" {queue.fraction * 100:.0f} %"
        parts = [name, step, queue.step_detail]
        return Summary(
            f"Clase {number} de {total}", " · ".join(filter(None, parts)), "info", True
        )
    paused, failed, done = (states.count(state) for state in ("paused", "failed", "done"))
    if paused and queue.resume_at:
        return Summary(
            "Esperando la cuota de Google",
            f"{_count(paused, 'clase sigue sola', 'clases siguen solas')} a las "
            f"{queue.resume_time()} (Lima) si dejas la app abierta.",
            "warning",
        )
    pieces = [
        _count(done, "transcripción lista", "transcripciones listas") if done else "",
        _count(paused, "clase en pausa", "clases en pausa") if paused else "",
        _count(failed, "clase por resolver", "clases por resolver") if failed else "",
    ]
    text = " · ".join(filter(None, pieces))
    if failed:
        return Summary("Hay clases por resolver", text, "error")
    if paused:
        return Summary("Cola en pausa", text, "warning")
    if done:
        return Summary("Cola terminada", text, "success")
    return Summary("Sin clases en cola", "Elige qué transcribir y aquí verás el avance.")


class _QueueRow(QWidget):
    """Una clase de la cola: su nombre, cómo va y la acción que tiene sentido ahora."""

    discard = Signal(str)
    read = Signal(str)

    def __init__(self, entry: Entry, step: int):
        super().__init__()
        text, tone = entry_status(entry, step)
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 2, 4, 2)
        row.setSpacing(8)
        name = widgets.ElidedLabel(friendly_title(entry.name, with_course=True))
        if entry.detail:
            name.setToolTip(entry.detail)
        row.addWidget(name, 1)
        row.addWidget(widgets.chip(text, tone))
        if entry.state == "done":
            action = widgets.icon_button("book-open", "Leer la transcripción", size=14)
            action.clicked.connect(lambda: self.read.emit(entry.txt))
        else:
            action = widgets.icon_button("x", "Quitar de la cola (no borra lo ya hecho)", size=14)
            action.clicked.connect(lambda: self.discard.emit(entry.key))
            action.setEnabled(entry.state != "running")
        row.addWidget(action)


class ActivityDock(QFrame):
    read_requested = Signal(str)  # ruta del TXT
    folder_requested = Signal()
    continue_requested = Signal(list)
    details_toggled = Signal(bool)

    def __init__(self, queue: QueueController, expanded: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("dock")
        self._queue = queue
        self._pinned = True
        self._rows: tuple = ()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.bar = QProgressBar()
        self.bar.setProperty("thin", "true")
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("Avance de la cola")
        policy = self.bar.sizePolicy()
        policy.setRetainSizeWhenHidden(True)  # que la barra no salte al empezar o terminar
        self.bar.setSizePolicy(policy)
        lay.addWidget(self.bar)
        lay.addLayout(self._build_line())
        self.details = self._build_details()
        lay.addWidget(self.details)

        queue.changed.connect(self.refresh)
        queue.entry_changed.connect(lambda _: self._refresh_rows())
        queue.log.connect(self.log)
        self.set_expanded(expanded)
        self.refresh()

    def _build_line(self) -> QHBoxLayout:
        line = QHBoxLayout()
        line.setContentsMargins(18, 9, 14, 9)
        line.setSpacing(10)
        self.dot = widgets.StatusDot()
        self.title = QLabel()
        self.title.setObjectName("h3")
        self.text = widgets.ElidedLabel()
        self.text.setObjectName("muted")
        self.note = QLabel()  # otras tareas: buscar clases o bajar material
        self.note.setObjectName("faint")
        self.retry_btn = widgets.button("Reintentar ahora", "rotate-cw", "secondary")
        self.retry_btn.clicked.connect(self._queue.retry_now)
        self.stay_btn = widgets.button(
            "No seguir sola", "x", "ghost", "La cola queda en pausa hasta que pulses Continuar."
        )
        self.stay_btn.clicked.connect(self._queue.cancel_resume)
        self.folder_btn = widgets.button("Abrir carpeta", "folder-open", "secondary")
        self.folder_btn.clicked.connect(self.folder_requested)
        self.continue_btn = widgets.button("Continuar", "play", "primary")
        self.continue_btn.clicked.connect(
            lambda: self.continue_requested.emit(self._queue.unfinished())
        )
        self.pause_btn = widgets.button(
            "Pausar", "pause", "secondary", "Se conserva todo lo descargado y transcrito."
        )
        self.pause_btn.clicked.connect(self._queue.pause)
        self.toggle_btn = widgets.button("Detalles", "chevron-up", "ghost")
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.clicked.connect(self.toggle)
        for widget in (self.dot, self.title):
            line.addWidget(widget)
        line.addWidget(self.text, 1)
        for widget in (self.note, self.retry_btn, self.stay_btn, self.folder_btn,
                       self.continue_btn, self.pause_btn, self.toggle_btn):  # fmt: skip
            line.addWidget(widget)
        return line

    def _build_details(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("plain")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(18, 4, 18, 14)
        lay.setSpacing(10)
        self.stepper = widgets.PipelineStepper(STAGES)
        lay.addWidget(self.stepper)
        columns = QHBoxLayout()
        columns.setSpacing(12)
        self.list = QListWidget()
        self.list.setObjectName("queue")
        self.list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setAccessibleName("Clases en la cola")
        self.console = QPlainTextEdit()
        self.console.setObjectName("console")
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(1500)
        self.console.setAccessibleName("Registro de actividad")
        columns.addWidget(self.list, 2)
        columns.addWidget(self.console, 3)
        lay.addLayout(columns, 1)
        panel.setFixedHeight(280)
        return panel

    # ── Mostrar y ocultar ─────────────────────────────────────────
    def set_pinned(self, pinned: bool) -> None:
        """Fijada, se ve siempre; si no, solo cuando hay algo que contar."""
        self._pinned = pinned
        self._refresh_visibility()

    def set_expanded(self, expanded: bool) -> None:
        self.details.setVisible(expanded)
        self.toggle_btn.setChecked(expanded)
        widgets.set_icon(self.toggle_btn, "chevron-down" if expanded else "chevron-up")
        self._refresh_rows()
        self._refresh_visibility()

    def expanded(self) -> bool:
        return not self.details.isHidden()

    def toggle(self) -> None:
        self.set_expanded(not self.expanded())
        self.details_toggled.emit(self.expanded())

    def _refresh_visibility(self) -> None:
        self.setVisible(self._pinned or self.expanded() or bool(self._queue.entries))

    # ── Contenido ─────────────────────────────────────────────────
    def refresh(self) -> None:
        queue = self._queue
        summary = summarize(queue)
        self.title.setText(summary.title)
        self.text.setFullText(summary.text)
        self.dot.set_state(_TONE_COLORS.get(summary.tone, "FAINT"), summary.active)
        running = queue.running()
        unfinished = queue.unfinished()
        self.bar.setVisible(running)
        self.bar.setValue(round(queue.batch_progress() * 1000))
        self.retry_btn.setVisible(bool(queue.waiting))
        self.pause_btn.setVisible(running)
        self.pause_btn.setEnabled(not queue.pausing)
        self.continue_btn.setVisible(bool(unfinished) and not running)
        self.continue_btn.setText(f"Continuar ({len(unfinished)})")
        self.stay_btn.setVisible(bool(queue.resume_at) and not running)
        self.folder_btn.setVisible(
            not running and any(entry.state == "done" for entry in queue.entries)
        )
        self._refresh_steps()
        self._refresh_visibility()

    def _refresh_steps(self) -> None:
        queue = self._queue
        for index in range(len(STAGES)):
            if queue.current is None:
                state = "pending"
            elif index == queue.step:
                state = "active"
            else:
                state = "done" if index < queue.step else "pending"
            self.stepper.set_state(index, state)
        if queue.current is not None:
            fraction = queue.fraction if queue.fraction >= 0 else None
            self.stepper.set_progress(queue.step, fraction, queue.step_detail)

    def _refresh_rows(self) -> None:
        if not self.expanded():
            return
        step = self._queue.step
        rows = tuple((entry.key, entry_status(entry, step)) for entry in self._queue.entries)
        if rows == self._rows and self.list.count() == len(rows):
            return
        self._rows = rows
        self.list.clear()
        for entry in self._queue.entries:
            row = _QueueRow(entry, step)
            row.discard.connect(self._queue.discard)
            row.read.connect(self.read_requested)
            item = QListWidgetItem(self.list)
            item.setSizeHint(QSize(0, ROW_HEIGHT))
            self.list.setItemWidget(item, row)
        active = next((i for i, e in enumerate(self._queue.entries) if e.state == "running"), None)
        if active is not None:
            self.list.scrollToItem(self.list.item(active))

    def set_note(self, text: str) -> None:
        self.note.setText(text)

    def log(self, text: str) -> None:
        """Agrega una línea al registro en pantalla y al que se guarda en disco."""
        text = redact(text)
        stripped = text.lstrip()
        color = ""
        if stripped.startswith("[+]"):
            color = style.SUCCESS
        elif stripped.startswith("[!]"):
            color = style.ERROR
        elif stripped.startswith("[i]"):
            color = style.LINK
        line = html.escape(text).replace(" ", "&nbsp;") or "&nbsp;"
        self.console.appendHtml(f'<span style="color:{color};">{line}</span>' if color else line)
        if stripped:
            logs.write(text)
