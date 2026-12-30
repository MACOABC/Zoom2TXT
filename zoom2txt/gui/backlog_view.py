"""Semanas: compara las grabaciones publicadas con las sesiones que tiene cada curso."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.config import Settings
from zoom2txt.gui import widgets
from zoom2txt.workflow import WorkLedger

USUAL_SESSIONS = 2


def week_status(row: dict) -> tuple[str, str]:
    """Qué se puede afirmar de una semana de un curso: (texto, tono)."""
    if row["error"]:
        return "No se pudo revisar", "warning"
    if row["expected"] is None:
        return "Indica tu horario", "neutral"
    if row["expected"] == 0:
        return "Sin comparar", "neutral"
    if not row["closed"]:
        return "Semana en curso", "neutral"
    if not row["fresh"]:
        return "Busca para comprobar", "neutral"
    if row["missing"]:
        return f"Falta{'n' if row['missing'] > 1 else ''} {row['missing']}", "warning"
    return "Completas", "success"


class BacklogView(QWidget):
    scan_requested = Signal()
    changed = Signal()

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        card = QFrame()
        card.setObjectName("card")
        top = QHBoxLayout(card)
        top.setContentsMargins(16, 14, 16, 14)
        top.setSpacing(10)
        self.summary = QLabel()
        self.summary.setObjectName("h3")
        self.summary.setWordWrap(True)
        self.plan_btn = widgets.button("Mi horario…", "calendar-days", "secondary")
        self.plan_btn.clicked.connect(self.configure_plan)
        scan_btn = widgets.button("Buscar clases nuevas", "search", "primary")
        scan_btn.clicked.connect(self.scan_requested)
        top.addWidget(self.summary, 1)
        top.addWidget(self.plan_btn)
        top.addWidget(scan_btn)
        lay.addWidget(card)

        self.table = widgets.data_table(
            (("Curso", 0), ("Semana", 82), ("Publicadas", 100), ("Tu horario", 100),
             ("Por transcribir", 124), ("Grabaciones", 200)),
            status=5,
            rows=5,
        )  # fmt: skip
        self.empty = widgets.EmptyState(
            "calendar-clock",
            "Todavía no hay semanas que comparar",
            "Busca tus clases e indica el inicio del ciclo en la página Clases.",
        )
        self.empty.setObjectName("card")
        lay.addWidget(self.table, 1)
        lay.addWidget(self.empty, 1)
        note = QLabel(
            "Un feriado, un cambio de horario o dos sesiones en una sola grabación también "
            "explican una diferencia."
        )
        note.setObjectName("faint")
        note.setWordWrap(True)
        lay.addWidget(note)

    def refresh(self) -> None:
        ledger = WorkLedger(self._settings)
        rows = sorted(ledger.weekly(), key=lambda row: (-row["week"], row["course"]))
        missing = sum(row["missing"] or 0 for row in rows)
        if missing:
            sessions = "1 sesión" if missing == 1 else f"{missing} sesiones"
            self.summary.setText(f"{sessions} de tu horario sin grabación publicada.")
        elif any(row["expected"] for row in rows):
            self.summary.setText("No falta ninguna grabación en las semanas ya revisadas.")
        else:
            self.summary.setText(
                "Indica cuántas sesiones tiene cada curso y la app te avisa si falta una grabación."
            )
        self.plan_btn.setEnabled(bool(ledger.courses()))
        self.table.setVisible(bool(rows))
        self.empty.setVisible(not rows)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            expected = "—" if row["expected"] is None else row["expected"]
            values = (row["course"], f"S{row['week']}", row["published"], expected, row["pending"])
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                if column:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                else:
                    cell.setToolTip(row["course"])
                self.table.setItem(index, column, cell)
            text, tone = week_status(row)
            self.table.setItem(index, 5, widgets.status_item(text, tone, row["error"]))

    def configure_plan(self) -> None:
        ledger = WorkLedger(self._settings)
        dialog = QDialog(self)
        dialog.setWindowTitle("Mi horario")
        dialog.resize(560, 380)
        lay = QVBoxLayout(dialog)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(12)
        info = QLabel("¿Cuántas sesiones por semana tiene cada curso? Usa 0 para no compararlo.")
        info.setWordWrap(True)
        lay.addWidget(info)
        host = QWidget()
        form = QFormLayout(host)
        form.setSpacing(12)
        fields: dict[str, QSpinBox] = {}
        for course in ledger.courses():
            plan = ledger.store.get("weekly_plan", course["id"])
            same_term = plan.get("term_start") == self._settings.term_start
            field = QSpinBox()
            field.setRange(0, 14)
            field.setValue(plan["count"] if same_term else USUAL_SESSIONS)
            field.setAccessibleName(f"Sesiones por semana de {course['name']}")
            label = QLabel(course["name"])
            label.setWordWrap(True)
            form.addRow(label, field)
            fields[course["id"]] = field
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(host)
        lay.addWidget(scroll, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        lay.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            for course_id, field in fields.items():
                ledger.set_expected(course_id, field.value())
            self.refresh()
            self.changed.emit()
