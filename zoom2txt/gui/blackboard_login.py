"""La cuenta de Blackboard en pantalla: sus datos y el inicio de sesión."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLineEdit, QMessageBox, QWidget

from zoom2txt.auth.credentials import get_blackboard_password, set_blackboard_password
from zoom2txt.blackboard.client import BlackboardClient
from zoom2txt.config import (
    BB_COOKIES_FILE,
    Settings,
    clean_blackboard_url,
    validate_blackboard_url,
)
from zoom2txt.gui import widgets


def connect_blackboard(parent: QWidget, settings: Settings, log: Callable[[str], None]) -> bool:
    """Abre la página del campus y guarda la sesión. Con la contraseña guardada entra sola."""
    from zoom2txt.gui.login_webview import BlackboardLoginDialog

    dialog = BlackboardLoginDialog(settings.blackboard_url, parent, user=settings.zoom_user)
    entered = dialog.exec() == dialog.DialogCode.Accepted
    dialog.deleteLater()  # con ella se va todo un navegador
    if not entered:
        return False
    client = BlackboardClient(settings.blackboard_url, log)
    try:
        client.store_cookies(dialog.cookies)
    finally:
        client.session.close()
    log("[+] Sesión de Blackboard guardada.")
    return True


class AccountForm(QWidget):
    """Dirección del campus, usuario y contraseña opcional. Lo usan el asistente inicial y
    Ajustes. Vacío también vale: la app sirve para transcribir archivos propios."""

    changed = Signal()

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        form = widgets.Form(self)
        self.url_edit = QLineEdit(settings.blackboard_url)
        self.url_edit.setPlaceholderText("https://campus.example.edu")
        self.user_edit = QLineEdit(settings.zoom_user)
        self.user_edit.setPlaceholderText("Tu usuario del campus")
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        saved = settings.zoom_user and get_blackboard_password(
            settings.blackboard_url, settings.zoom_user
        )
        self.password_edit.setPlaceholderText(
            "•••••••• ya guardada; escribe solo para cambiarla"
            if saved
            else "Opcional: la app iniciará sesión sola"
        )
        form.add("Dirección de Blackboard", self.url_edit)
        form.add("Usuario", self.user_edit)
        form.add("Contraseña", self.password_edit)
        for edit in (self.url_edit, self.user_edit, self.password_edit):
            edit.textChanged.connect(self.changed)

    def values(self) -> tuple[str, str]:
        """(dirección, usuario), tal como se guardan."""
        return clean_blackboard_url(self.url_edit.text()), self.user_edit.text().strip()

    def problem(self) -> str:
        """Qué le falta al formulario; vacío si se puede guardar."""
        address, user = self.values()
        if not address and not user:
            return ""
        valid, message = validate_blackboard_url(address)
        if not valid:
            return message
        return "" if user else "Escribe tu usuario del campus."

    def differs(self, settings: Settings) -> bool:
        """¿Es otra cuenta que la de ``settings``? Con otra cuenta cambia también el historial."""
        return self.values() != (clean_blackboard_url(settings.blackboard_url), settings.zoom_user)

    def save(self, settings: Settings) -> bool:
        """Pasa los datos a ``settings`` (sin escribirlos en disco) y guarda la contraseña."""
        another = self.differs(settings)
        address, user = self.values() if another else (settings.blackboard_url, settings.zoom_user)
        if self.password_edit.text() and user:
            try:
                set_blackboard_password(address, user, self.password_edit.text())
            except Exception:  # noqa: BLE001 — cada llavero falla a su manera
                QMessageBox.warning(
                    self,
                    "No se pudo guardar la contraseña",
                    "El almacén seguro del sistema no está disponible y la app no guarda contraseñas "
                    "en texto plano. Borra la contraseña para continuar: podrás escribirla en la "
                    "página de tu campus.",
                )
                return False
        if another:
            settings.blackboard_url, settings.zoom_user = address, user
            BB_COOKIES_FILE.unlink(missing_ok=True)
        return True
