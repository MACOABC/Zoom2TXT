"""Una ruta con su botón «Examinar…»."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLineEdit, QWidget

from zoom2txt.gui import widgets


class PathField(QWidget):
    def __init__(self, value: str, placeholder: str = "", *, file: bool = False):
        super().__init__()
        self._file = file
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.edit = QLineEdit(value)
        self.edit.setPlaceholderText(placeholder)
        browse = widgets.button("Examinar…", None, "secondary")
        browse.clicked.connect(self._browse)
        row.addWidget(self.edit, 1)
        row.addWidget(browse)

    def text(self) -> str:
        return self.edit.text().strip()

    def _browse(self) -> None:
        start = self.text() or str(Path.home())
        if self._file:
            chosen, _ = QFileDialog.getOpenFileName(self, "Elige el programa", start)
        else:
            chosen = QFileDialog.getExistingDirectory(self, "Elige una carpeta", start)
        if chosen:
            self.edit.setText(chosen)
