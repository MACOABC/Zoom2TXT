"""Abrir carpetas y mostrar archivos con el explorador del sistema."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QMessageBox


def open_folder(folder: Path) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        QMessageBox.warning(
            QApplication.activeWindow(),
            "No se pudo abrir la carpeta",
            f"{folder}\n\nSi está en otro disco o en la nube, conéctalo y vuelve a intentarlo. "
            "También puedes elegir otra carpeta en Ajustes → Carpetas.",
        )
        return
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def reveal(path: Path) -> None:
    """Abre la carpeta de este archivo con él ya seleccionado."""
    if sys.platform == "win32" and path.exists():
        subprocess.Popen(["explorer", f"/select,{path}"])  # noqa: S603, S607
    elif path.parent.is_dir():
        open_folder(path.parent)
