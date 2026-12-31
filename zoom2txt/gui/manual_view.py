"""Manual: transcribir archivos propios o una grabación de Zoom de la que se tiene el enlace."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.config import Settings
from zoom2txt.download.zoom_downloader import is_zoom_url
from zoom2txt.gui import style, widgets
from zoom2txt.gui.classes_view import file_title
from zoom2txt.local_media import MEDIA_SUFFIXES, is_media, media_item
from zoom2txt.progress import human_bytes
from zoom2txt.workflow import WorkLedger


def media_files(data: QMimeData) -> list[Path]:
    """Los audios y videos que trae un arrastre."""
    paths = [Path(url.toLocalFile()) for url in data.urls() if url.isLocalFile()]
    return [path for path in paths if is_media(path)]


@dataclass
class _File:
    path: Path
    name: str
    size: int


class _DropZone(QFrame):
    dropped = Signal(list)
    browse = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("dropZone")
        self.setAcceptDrops(True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(14)
        lay.addWidget(widgets.icon_badge("upload", "LINK", 40))
        text = QVBoxLayout()
        text.setSpacing(2)
        title = QLabel("Arrastra aquí tus audios o videos")
        title.setObjectName("h3")
        hint = QLabel("MP4, M4A, MP3, WAV y otros. Se leen desde donde están y nunca se modifican.")
        hint.setObjectName("faint")
        hint.setWordWrap(True)
        text.addWidget(title)
        text.addWidget(hint)
        lay.addLayout(text, 1)
        button = widgets.button("Elegir archivos…", "folder-open", "secondary")
        button.clicked.connect(self.browse)
        lay.addWidget(button)

    def _highlight(self, active: bool) -> None:
        self.setProperty("active", "true" if active else "false")
        widgets.repolish(self)

    def dragEnterEvent(self, event) -> None:
        if media_files(event.mimeData()):
            event.acceptProposedAction()
            self._highlight(True)

    def dragLeaveEvent(self, event) -> None:
        self._highlight(False)

    def dropEvent(self, event) -> None:
        self._highlight(False)
        event.acceptProposedAction()
        self.dropped.emit(media_files(event.mimeData()))


class ManualView(QWidget):
    def __init__(self, settings: Settings, start: Callable[[list[dict]], bool], parent=None):
        super().__init__(parent)
        self._settings = settings
        self._start = start  # pone en cola; False si no se pudo
        self._files: list[_File] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        course_row = QHBoxLayout()
        course_row.setSpacing(10)
        label = QLabel("Curso")
        label.setObjectName("h3")
        self.course_combo = QComboBox()
        self.course_combo.setAccessibleName("Curso al que pertenece lo que vas a transcribir")
        label.setBuddy(self.course_combo)
        hint = QLabel("Opcional. Sirve para que el asistente y la biblioteca lo encuentren.")
        hint.setObjectName("faint")
        course_row.addWidget(label)
        course_row.addWidget(self.course_combo, 1)
        course_row.addWidget(hint, 1)
        lay.addLayout(course_row)
        lay.addWidget(self._build_files())
        lay.addWidget(self._build_link())
        lay.addStretch()
        self.settings_changed()
        self._show_files()

    def _build_files(self) -> QWidget:
        card = widgets.Card("Tus archivos")
        self.drop_zone = _DropZone()
        self.drop_zone.dropped.connect(self.add_files)
        self.drop_zone.browse.connect(self._browse)
        card.body.addWidget(self.drop_zone)
        self.table = widgets.data_table(
            (("Nombre de la clase (editable)", 0), ("Archivo", 0), ("Tamaño", 90), ("", 48))
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.AllEditTriggers)
        self.table.itemChanged.connect(self._renamed)
        card.body.addWidget(self.table)
        self.files_btn = widgets.button("Transcribir", "play", "primary")
        self.files_btn.clicked.connect(self._start_files)
        card.body.addWidget(self.files_btn, 0, Qt.AlignmentFlag.AlignLeft)
        return card

    def _build_link(self) -> QWidget:
        card = widgets.Card("Enlace de una grabación de Zoom")
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://us02web.zoom.us/rec/share/…")
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Ej.: Matematica_Clase01")
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Solo si la grabación pide una")
        fields = QHBoxLayout()
        fields.setSpacing(12)
        for text, field, stretch in (
            ("Enlace", self.url_edit, 3),
            ("Nombre de la clase", self.name_edit, 2),
            ("Contraseña de la grabación", self.password_edit, 2),
        ):
            column = QVBoxLayout()
            column.setSpacing(4)
            label = QLabel(text)
            label.setObjectName("h3")
            label.setBuddy(field)
            column.addWidget(label)
            column.addWidget(field)
            fields.addLayout(column, stretch)
        card.body.addLayout(fields)
        self.link_error = widgets.Banner(tone="warning")
        self.link_error.hide()
        card.body.addWidget(self.link_error)
        self.link_btn = widgets.button("Transcribir", "play", "primary")
        self.link_btn.clicked.connect(self._start_link)
        for field in (self.url_edit, self.name_edit, self.password_edit):
            field.returnPressed.connect(self._start_link)
        card.body.addWidget(self.link_btn, 0, Qt.AlignmentFlag.AlignLeft)
        return card

    def settings_changed(self) -> None:
        chosen = self.course_combo.currentData()
        self.course_combo.clear()
        self.course_combo.addItem("Sin curso", None)
        courses = WorkLedger(self._settings).course_choices()
        for course in sorted(courses, key=lambda c: c["name"].casefold()):
            self.course_combo.addItem(course["name"], course["id"])
        self.course_combo.setCurrentIndex(max(0, self.course_combo.findData(chosen)))

    def _course(self) -> dict[str, str]:
        course_id = self.course_combo.currentData()
        if course_id is None:
            return {"course_id": "", "course_name": ""}
        return {"course_id": course_id, "course_name": self.course_combo.currentText()}

    # ── Archivos ──────────────────────────────────────────────────
    def _browse(self) -> None:
        kinds = " ".join(f"*{suffix}" for suffix in MEDIA_SUFFIXES)
        chosen, _ = QFileDialog.getOpenFileNames(
            self, "Elige audios o videos", str(Path.home()), f"Audio y video ({kinds})"
        )
        self.add_files([Path(name) for name in chosen])

    def add_files(self, paths: list[Path]) -> None:
        known = {file.path for file in self._files}
        self._files += [
            _File(path, file_title(path.stem), path.stat().st_size)
            for path in dict.fromkeys(paths)  # sin repetidos
            if path not in known
        ]
        self._show_files()

    def _renamed(self, cell: QTableWidgetItem) -> None:
        if cell.column() == 0:
            file = self._files[cell.row()]
            file.name = file_title(cell.text()) or file.path.stem

    def _remove(self, file: _File) -> None:
        self._files.remove(file)
        self._show_files()

    def _show_files(self) -> None:
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.table.setRowCount(len(self._files))
        for row, file in enumerate(self._files):
            self.table.setItem(row, 0, QTableWidgetItem(file.name))
            for column, text in enumerate((file.path.name, human_bytes(file.size)), start=1):
                cell = QTableWidgetItem(text)
                cell.setFlags(Qt.ItemFlag.ItemIsEnabled)
                cell.setToolTip(str(file.path))
                self.table.setItem(row, column, cell)
            remove = widgets.icon_button("x", f"Quitar {file.path.name} de la lista", size=14)
            remove.clicked.connect(lambda _=False, file=file: self._remove(file))
            self.table.setCellWidget(row, 3, remove)
        self.table.blockSignals(False)
        count = len(self._files)
        self.table.setVisible(count > 0)
        self.table.setFixedHeight(style.HEADER_HEIGHT + min(count, 6) * style.ROW_HEIGHT + 2)
        self.files_btn.setVisible(count > 0)
        self.files_btn.setText("Transcribir 1 archivo" if count == 1 else f"Transcribir {count} archivos")

    def _start_files(self) -> None:
        self._files = [file for file in self._files if file.path.is_file()]
        course = self._course()
        if self._start([media_item(file.path, file.name, **course) for file in self._files]):
            self._files = []
        self._show_files()

    # ── Enlace ────────────────────────────────────────────────────
    def _start_link(self) -> None:
        url = self.url_edit.text().strip()
        name = file_title(self.name_edit.text())
        if not is_zoom_url(url):
            self.link_error.show_message("Pega el enlace completo de la grabación en Zoom.", "warning")
            return
        if not name:
            self.link_error.show_message("Escribe un nombre para la clase.", "warning")
            return
        self.link_error.hide()
        item = {
            "job_key": hashlib.sha256(url.encode()).hexdigest()[:24],
            "name": name,
            "play_url": url,
            "password": self.password_edit.text(),
            **self._course(),
        }
        if self._start([item]):
            for field in (self.url_edit, self.name_edit, self.password_edit):
                field.clear()
