"""Historial: los trabajos guardados y las clases que omitiste."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.blackboard.registry import Registry
from zoom2txt.gui import widgets
from zoom2txt.library import friendly_title
from zoom2txt.storage import StateStore, file_ok
from zoom2txt.work_items import item_from_job, job_status

OMITTED = {
    "omitted": "Omitida por ti",
    "duplicate": "Otra grabación del mismo día",
    "legacy_review": "Omitida en una versión anterior",
}
SHOWN_WARNINGS = 3


def _date(row: dict) -> widgets.SortItem:
    moment = float(row["updated"])
    return widgets.SortItem(f"{datetime.fromtimestamp(moment):%d/%m/%Y}", moment)


def _problem(job: dict) -> str:
    """Por qué falló y qué partes del texto conviene revisar."""
    warnings = job.get("gemini_warnings") or []
    review = "; ".join(warnings[:SHOWN_WARNINGS]) + ("…" if len(warnings) > SHOWN_WARNINGS else "")
    parts = (job.get("error"), review and f"Conviene revisar: {review}")
    return " · ".join(filter(None, parts))


class HistoryDialog(QDialog):
    resume = Signal(list)  # entradas para la cola
    copies_requested = Signal()
    read_requested = Signal(str, str)  # (ruta, título)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._registry = Registry(settings)
        self._store = StateStore(settings)
        self.setWindowTitle("Historial")
        self.resize(1080, 660)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(14)
        title = QLabel("Historial")
        title.setObjectName("h1")
        outer.addWidget(title)

        self.jobs = widgets.data_table(
            (("Clase", 400), ("Estado", 180), ("Fecha", 116), ("Detalle", 0)), status=1, select=True
        )
        self.omitted = widgets.data_table(
            (("Clase", 0), ("Motivo", 250), ("Fecha", 116)), select=True
        )
        self.read_btn = widgets.button("Leer", "book-open", "secondary")
        self.read_btn.clicked.connect(self._read)
        self.resume_btn = widgets.button("Continuar", "play", "primary")
        self.resume_btn.clicked.connect(self._resume)
        self.copies_btn = widgets.button(
            "Reintentar copias", "refresh-cw", "secondary",
            "Copia otra vez a Drive y a NotebookLM lo que quedó pendiente.",
        )  # fmt: skip
        self.copies_btn.clicked.connect(self._retry_copies)
        self.restore_btn = widgets.button(
            "Restaurar", "undo-2", "primary", "Vuelven a aparecer entre tus clases por transcribir."
        )
        self.restore_btn.clicked.connect(self._restore)
        self.tabs = QTabWidget()
        self.tabs.addTab(
            self._page(self.jobs, self.copies_btn, self.read_btn, self.resume_btn), "Trabajos"
        )
        self.tabs.addTab(self._page(self.omitted, self.restore_btn), "Omitidas")
        outer.addWidget(self.tabs, 1)
        self.jobs.itemSelectionChanged.connect(self._update_buttons)
        self.jobs.doubleClicked.connect(self._read)
        self.omitted.itemSelectionChanged.connect(self._update_buttons)
        self.refresh()

    @staticmethod
    def _page(table: QWidget, *buttons: QWidget) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 12, 0, 0)
        lay.setSpacing(12)
        lay.addWidget(table, 1)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch()
        for button in buttons:
            row.addWidget(button)
        lay.addLayout(row)
        return page

    def refresh(self) -> None:
        self._jobs = self._store.list("job")  # de la más reciente a la más antigua
        self._omitted = [row for row in self._registry.records() if row.get("status") in OMITTED]
        self.jobs.setRowCount(len(self._jobs))
        for index, job in enumerate(self._jobs):
            text, tone = job_status(job)
            if tone == "success" and not file_ok(job.get("txt")):
                text, tone = "Falta su TXT", "warning"
            cells = (
                self._name(job),
                widgets.status_item(text, tone),
                _date(job),
                QTableWidgetItem(_problem(job)),
            )
            for column, cell in enumerate(cells):
                self.jobs.setItem(index, column, cell)
            cells[-1].setToolTip(cells[-1].text())
        self.omitted.setRowCount(len(self._omitted))
        for index, row in enumerate(self._omitted):
            self.omitted.setItem(index, 0, self._name(row))
            self.omitted.setItem(index, 1, QTableWidgetItem(OMITTED[row["status"]]))
            self.omitted.setItem(index, 2, _date(row))
        self.tabs.setTabText(1, f"Omitidas ({len(self._omitted)})")
        self.copies_btn.setVisible(any(job.get("status") == "sync_pending" for job in self._jobs))
        self._update_buttons()

    @staticmethod
    def _name(row: dict) -> QTableWidgetItem:
        name = row.get("display_name") or row.get("name") or "Clase"
        cell = QTableWidgetItem(friendly_title(name, with_course=True))
        cell.setToolTip(name)
        return cell

    # ── Acciones ──────────────────────────────────────────────────
    @staticmethod
    def _selected(table, rows: list[dict]) -> list[dict]:
        return [rows[index.row()] for index in table.selectionModel().selectedRows()]

    def _unfinished(self) -> list[dict]:
        """De lo seleccionado, lo que no tiene su TXT."""
        return [
            job
            for job in self._selected(self.jobs, self._jobs)
            if job_status(job)[1] != "success" or not file_ok(job.get("txt"))
        ]

    def _update_buttons(self) -> None:
        jobs = self._selected(self.jobs, self._jobs)
        self.read_btn.setEnabled(len(jobs) == 1 and file_ok(jobs[0].get("txt")))
        self.resume_btn.setEnabled(bool(self._unfinished()))
        self.restore_btn.setEnabled(bool(self._selected(self.omitted, self._omitted)))

    def _read(self) -> None:
        if self.read_btn.isEnabled():
            (job,) = self._selected(self.jobs, self._jobs)
            name = job.get("display_name") or job.get("name") or Path(job["txt"]).stem
            self.read_requested.emit(job["txt"], friendly_title(name, with_course=True))

    def _resume(self) -> None:
        items = [item_from_job(job) for job in self._unfinished()]
        self.accept()
        self.resume.emit(items)

    def _retry_copies(self) -> None:
        self.accept()
        self.copies_requested.emit()

    def _restore(self) -> None:
        for row in self._selected(self.omitted, self._omitted):
            self._registry.restore(row["id"])
        self.refresh()
