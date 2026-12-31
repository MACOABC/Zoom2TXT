"""Material: los archivos que cada curso publicó en Blackboard y los que faltan bajar."""

from __future__ import annotations

import copy

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.config import Settings, credentials_status
from zoom2txt.gui import style, widgets
from zoom2txt.gui.blackboard_login import connect_blackboard
from zoom2txt.gui.workers import MaterialDownloadWorker, MaterialScanWorker

INTRO = "Baja a tu PC los PDF, Word y presentaciones de todos tus cursos."


def _files(count: int) -> str:
    return "1 archivo" if count == 1 else f"{count} archivos"


class MaterialView(QWidget):
    log = Signal(str)
    folder_requested = Signal()
    account_needed = Signal()  # para revisar falta configurar la cuenta de Blackboard
    busy_changed = Signal(str)  # qué está haciendo; vacío al terminar
    notify = Signal(str, str, str)  # título, mensaje y tono

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._worker: MaterialScanWorker | MaterialDownloadWorker | None = None
        self._login_pending = False
        self._missing: list[dict] = []
        self._account = settings.blackboard_url, settings.zoom_user
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        card = QFrame()
        card.setObjectName("card")
        top = QHBoxLayout(card)
        top.setContentsMargins(16, 14, 16, 14)
        top.setSpacing(10)
        self.status = QLabel(INTRO)
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        open_btn = widgets.button("Abrir carpeta", "folder-open", "secondary")
        open_btn.clicked.connect(self.folder_requested)
        self.scan_btn = widgets.button("Buscar material", "search", "secondary")
        self.scan_btn.clicked.connect(self.scan)
        self.download_btn = widgets.button("Descargar", "download", "primary")
        self.download_btn.clicked.connect(self.download)
        self.cancel_btn = widgets.button("Cancelar", "x", "secondary")
        self.cancel_btn.clicked.connect(self.stop)
        top.addWidget(self.status, 1)
        for button in (open_btn, self.scan_btn, self.download_btn, self.cancel_btn):
            top.addWidget(button)
        lay.addWidget(card)

        self.table = widgets.data_table(
            (("Curso", 0), ("Publicados", 104), ("En esta PC", 104), ("Faltan", 104),
             ("Revisión", 170)),
            status=4,
            rows=4,
        )  # fmt: skip
        self.empty = widgets.EmptyState(
            "folder-down",
            "Todavía no se ha revisado el material",
            "Pulsa «Buscar material» para ver qué publicó cada curso y qué te falta bajar.",
        )
        self.empty.setObjectName("card")
        lay.addWidget(self.table, 1)
        lay.addWidget(self.empty, 1)
        self.table.hide()
        self._set_busy("")

    # ── Estado ────────────────────────────────────────────────────
    def busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def downloading(self) -> bool:
        return self.busy() and isinstance(self._worker, MaterialDownloadWorker)

    def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self.cancel_btn.setEnabled(False)

    def settings_changed(self) -> None:
        """Con otra cuenta, lo que se había revisado ya no corresponde."""
        account = self._settings.blackboard_url, self._settings.zoom_user
        if account == self._account:
            return
        self._account = account
        self._missing = []
        self._set_busy("")
        self.status.setText(INTRO)
        self.table.hide()
        self.empty.show()

    def _set_busy(self, text: str) -> None:
        self.scan_btn.setVisible(not text)
        self.cancel_btn.setVisible(bool(text))
        self.cancel_btn.setEnabled(True)
        self.download_btn.setVisible(not text and bool(self._missing))
        self.download_btn.setText(f"Descargar lo que falta ({len(self._missing)})")
        if text:
            self.status.setText(text)
        self.busy_changed.emit(text)

    # ── Revisión ──────────────────────────────────────────────────
    def scan(self) -> None:
        if self.busy():
            return
        if "blackboard" in credentials_status(self._settings):
            self.account_needed.emit()
            return
        self._login_pending = False
        worker = MaterialScanWorker(copy.copy(self._settings), self)
        self._worker = worker
        worker.log.connect(self.log)
        worker.needs_login.connect(self._on_needs_login)
        worker.progress.connect(
            lambda done, total: self._set_busy(f"Revisando el material… {done} de {total} cursos")
        )
        worker.found.connect(self._on_found)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_scan_finished)
        worker.start()
        self._set_busy("Revisando el material de tus cursos…")

    def _on_needs_login(self) -> None:
        self._login_pending = True

    def _on_scan_finished(self) -> None:
        cancelled = self._worker.cancel_event.is_set()
        self._set_busy("")
        if cancelled:
            self.status.setText("Revisión cancelada.")
        elif self._login_pending:
            self.status.setText("Conecta Blackboard para revisar el material.")
            if connect_blackboard(self.window(), self._settings, self.log.emit):
                self.scan()

    def _on_failed(self, error: str) -> None:
        self.log.emit(f"[!] Material: {error}")
        self._set_busy("")
        self.status.setText(f"No se pudo revisar el material: {error}")

    def _on_found(self, rows: list[dict], missing: list[dict]) -> None:
        self._missing = missing
        self._set_busy("")
        self.empty.hide()
        self.table.show()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            self.table.setItem(index, 0, QTableWidgetItem(row["course"]))
            for column, value in enumerate(
                (row["total"], row["total"] - row["missing"], row["missing"]), start=1
            ):
                cell = QTableWidgetItem(str(value))
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if column == 3 and value:
                    cell.setForeground(QColor(style.WARNING))
                self.table.setItem(index, column, cell)
            text, tone = ("Incompleta", "warning") if row["error"] else ("Revisado", "success")
            self.table.setItem(index, 4, widgets.status_item(text, tone, row["note"]))
        problems = sum(row["error"] for row in rows)
        verb = "Falta" if len(missing) == 1 else "Faltan"
        text = (
            f"{verb} {_files(len(missing))}." if missing else "Tienes todo el material publicado."
        )
        if problems:
            courses = "1 curso" if problems == 1 else f"{problems} cursos"
            text += f" En {courses} no se pudo revisar todo: deja el cursor sobre «Incompleta»."
        self.status.setText(text)

    # ── Descarga ──────────────────────────────────────────────────
    def download(self) -> None:
        if self.busy() or not self._missing:
            return
        total = len(self._missing)
        worker = MaterialDownloadWorker(copy.copy(self._settings), self._missing, self)
        self._worker = worker
        worker.log.connect(self.log)
        worker.progress.connect(
            lambda done, _: self._set_busy(f"Descargando material… {done} de {total}")
        )
        worker.finished_all.connect(self._on_downloaded)
        worker.finished.connect(self._on_download_finished)
        worker.start()
        self._set_busy(f"Descargando material… 0 de {total}")

    def _on_downloaded(self, ok: int, failed: int) -> None:
        text = f"{_files(ok)} en tu PC"
        if failed:
            text += f" y {failed} con problemas"
        self.log.emit(f"[+] Material: {text}.")
        self.notify.emit("Material de cursos", f"{text}.", "warning" if failed else "success")

    def _on_download_finished(self) -> None:
        if self._worker.cancel_event.is_set():
            self._set_busy("")
            self.status.setText("Descarga cancelada. Lo ya descargado se conserva.")
        else:
            self.scan()  # confirma qué quedó en la PC y qué falta todavía
