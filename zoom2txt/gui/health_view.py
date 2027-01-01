"""Estado: qué está listo, qué hay que corregir y un informe sin datos privados."""

from __future__ import annotations

import copy
import json
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import APP_NAME, __version__
from zoom2txt.gui import widgets
from zoom2txt.health import CHECKS, HealthResult, full_health
from zoom2txt.security import redact
from zoom2txt.storage import atomic_write

LABELS = {
    "ok": ("Correcto", "success"),
    "warning": ("Atención", "warning"),
    "error": ("Por corregir", "error"),
}


class HealthWorker(QThread):
    loaded = Signal(list)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = copy.copy(settings)

    def run(self) -> None:
        self.loaded.emit(full_health(self._settings))


class HealthView(QWidget):
    settings_requested = Signal()

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._worker: HealthWorker | None = None
        self._results: list[HealthResult] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        card = QFrame()
        card.setObjectName("card")
        top = QHBoxLayout(card)
        top.setContentsMargins(20, 16, 20, 16)
        top.setSpacing(16)
        copy = QVBoxLayout()
        copy.setSpacing(4)
        self.headline = QLabel()
        self.headline.setObjectName("h2")
        self.headline.setWordWrap(True)
        self.description = QLabel()
        self.description.setObjectName("muted")
        self.description.setWordWrap(True)
        copy.addWidget(self.headline)
        copy.addWidget(self.description)
        top.addLayout(copy, 1)
        self.refresh_button = widgets.button("Comprobar", "refresh-cw", "primary")
        self.refresh_button.clicked.connect(self.refresh)
        top.addWidget(self.refresh_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(card)

        self.table = widgets.data_table(
            (("Qué se revisa", 190), ("Estado", 150), ("Resultado", 0)), status=1, rows=len(CHECKS)
        )
        # Un detalle largo ocupa las líneas que necesite en lugar de cortarse.
        self.table.setWordWrap(True)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.setAccessibleName("Comprobaciones de la app")
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        note = QLabel("El informe nunca incluye contraseñas, cookies ni claves.")
        note.setObjectName("faint")
        footer.addWidget(note, 1)
        self.export_button = widgets.button("Guardar informe", "download", "secondary")
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self._export)
        settings_button = widgets.button("Abrir ajustes", "settings", "secondary")
        settings_button.clicked.connect(self.settings_requested)
        footer.addWidget(self.export_button)
        footer.addWidget(settings_button)
        layout.addLayout(footer)

    def busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def stop(self) -> None:
        """No hay nada que detener: cada comprobación tiene su propio límite de tiempo."""

    def refresh(self) -> None:
        if self.busy():
            return
        self.refresh_button.setEnabled(False)
        self.headline.setText("Comprobando…")
        self.description.setText("Carpetas, herramientas, Blackboard y Gemini.")
        self._worker = HealthWorker(self._settings, self)
        self._worker.loaded.connect(self._loaded)
        self._worker.start()

    def _loaded(self, results: list[HealthResult]) -> None:
        self._results = results
        self.refresh_button.setEnabled(True)
        self.export_button.setEnabled(True)
        self.table.setRowCount(len(results))
        for row, result in enumerate(results):
            self.table.setItem(row, 0, QTableWidgetItem(result.title))
            self.table.setItem(row, 1, widgets.status_item(*LABELS[result.status]))
            text = " — ".join(filter(None, (result.summary, result.detail)))
            detail = QTableWidgetItem(text)
            detail.setToolTip(text)  # una ruta larga no tiene dónde partirse
            self.table.setItem(row, 2, detail)
        errors = sum(result.status == "error" for result in results)
        if errors:
            self.headline.setText(
                "Hay algo por corregir" if errors == 1 else f"Hay {errors} cosas por corregir"
            )
            self.description.setText("Lo que ya transcribiste está a salvo.")
        elif any(result.status == "warning" for result in results):
            self.headline.setText("Puedes trabajar, con algo por revisar")
            self.description.setText("Nada impide transcribir.")
        else:
            self.headline.setText("Todo listo")
            self.description.setText("La app puede descargar y transcribir tus clases.")

    def _export(self) -> None:
        default = Path.home() / f"Zoom2TXT-informe-{datetime.now(UTC):%Y-%m-%d}.json"
        selected, _ = QFileDialog.getSaveFileName(
            self, "Guardar informe", str(default), "Informe (*.json)"
        )
        if not selected:
            return
        payload = {
            "app": APP_NAME,
            "version": __version__,
            "generated_utc": datetime.now(UTC).isoformat(),
            "system": platform.platform(),
            "python_bundled": bool(getattr(sys, "frozen", False)),
            "checks": [result.public() for result in self._results],
        }
        try:
            atomic_write(
                Path(selected).with_suffix(".json"),
                json.dumps(payload, ensure_ascii=False, indent=2),
            )
        except OSError as exc:
            QMessageBox.warning(self, "No se pudo guardar", "Elige otra carpeta. " + redact(exc))
