"""La clave de Gemini en pantalla: escribirla, probarla y guardarla.

La usan el asistente inicial y Ajustes."""

from __future__ import annotations

import os

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.config import (
    AI_STUDIO_APIKEY_URL,
    Settings,
    load_gemini_api_key,
    stored_gemini_api_key,
    use_gemini_key,
)
from zoom2txt.gui import widgets
from zoom2txt.gui.workers import GeminiConnectionTestWorker

MIN_KEY_LENGTH = 20
_STEPS = (
    ("Abre Google AI Studio",
     "Entra con tu cuenta personal de Google: los correos institucionales suelen tenerlo bloqueado."),
    ("Crea tu clave",
     "Pulsa «Create API key». Si es tu primera vez, acepta los términos y elige un proyecto nuevo."),
    ("Pégala en Zoom2TXT",
     "Copia la clave, pégala en el campo «Clave de Gemini» y pulsa «Probar»."),
)  # fmt: skip


def open_ai_studio() -> None:
    QDesktopServices.openUrl(QUrl(AI_STUDIO_APIKEY_URL))


class KeyGuideDialog(QDialog):
    """Cómo conseguir la clave gratuita, en tres pasos."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cómo obtener tu clave de Gemini")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(14)
        title = QLabel("Tu clave en un minuto, sin costo ni tarjeta")
        title.setObjectName("h1")
        title.setWordWrap(True)
        lay.addWidget(title)
        for number, (name, text) in enumerate(_STEPS, start=1):
            lay.addWidget(widgets.Card(f"{number}. {name}", text))
        privacy = QLabel(
            "La clave se guarda cifrada solo en esta PC. En el plan gratuito, Google puede usar el "
            "audio y las preguntas que le envías para mejorar sus productos."
        )
        privacy.setObjectName("faint")
        privacy.setWordWrap(True)
        lay.addWidget(privacy)
        row = QHBoxLayout()
        close = widgets.button("Cerrar", None, "secondary")
        close.clicked.connect(self.reject)
        go = widgets.button("Abrir Google AI Studio", "external-link", "primary")
        go.clicked.connect(open_ai_studio)
        row.addStretch()
        row.addWidget(close)
        row.addWidget(go)
        lay.addLayout(row)


class GeminiKeyField(QWidget):
    """Campo de la clave con su prueba de conexión y su guía."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker: GeminiConnectionTestWorker | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        stored = stored_gemini_api_key()
        self.edit = QLineEdit(stored)
        self.edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit.setAccessibleName("Clave de Gemini")
        self.edit.setPlaceholderText(
            "Se usará GEMINI_API_KEY de este equipo (no se copia a disco)"
            if not stored and self._environment_key()
            else "Pega aquí tu clave (empieza con AIza…)"
        )
        self.edit.textChanged.connect(self.changed)
        self.test_btn = widgets.button("Probar", "zap", "secondary")
        self.test_btn.clicked.connect(self.test)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.edit, 1)
        row.addWidget(self.test_btn)
        lay.addLayout(row)
        links = QHBoxLayout()
        links.setSpacing(4)
        get_key = widgets.button("Obtener una clave gratuita", "external-link", "ghost")
        get_key.clicked.connect(open_ai_studio)
        guide = widgets.button("Ver cómo se hace", "circle-help", "ghost")
        guide.clicked.connect(lambda: KeyGuideDialog(self).exec())
        links.addWidget(get_key)
        links.addWidget(guide)
        links.addStretch()
        lay.addLayout(links)
        self.status = widgets.Banner()
        self.status.hide()
        lay.addWidget(self.status)

    @staticmethod
    def _environment_key() -> str:
        return os.environ.get("GEMINI_API_KEY", "").strip()

    def ready(self) -> bool:
        """¿Hay una clave con la que trabajar: la escrita o la de este equipo?"""
        typed = self.edit.text().strip()
        return len(typed) >= MIN_KEY_LENGTH if typed else bool(self._environment_key())

    def test(self) -> None:
        self.test_btn.setEnabled(False)
        self.status.show_message("Conectando con Google AI Studio…", "info")
        key = self.edit.text().strip() or load_gemini_api_key()
        self._worker = GeminiConnectionTestWorker(key, parent=self)
        self._worker.finished_test.connect(self._show_result)
        self._worker.start()

    def _show_result(self, ok: bool, message: str) -> None:
        self.test_btn.setEnabled(True)
        self.status.show_message(message, "success" if ok else "error")

    def save(self, settings: Settings) -> bool:
        """Guarda lo escrito. Si Windows no puede protegerlo, avisa y no guarda nada."""
        try:
            use_gemini_key(settings, self.edit.text().strip())
        except RuntimeError as exc:
            QMessageBox.warning(self, "No se pudo guardar la clave", str(exc))
            return False
        return True
