"""Asistente inicial: campus, clave de Gemini y carpetas. Se abre la primera vez."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWizard,
    QWizardPage,
)

from zoom2txt.config import Settings
from zoom2txt.gui import widgets
from zoom2txt.gui.blackboard_login import AccountForm, connect_blackboard
from zoom2txt.gui.gemini_key import GeminiKeyField
from zoom2txt.gui.path_field import PathField


class _Page(QWizardPage):
    def __init__(self, title: str, text: str):
        super().__init__()
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(8, 8, 8, 8)
        self.lay.setSpacing(14)
        heading = QLabel(title)
        heading.setObjectName("h1")
        heading.setWordWrap(True)
        intro = QLabel(text)
        intro.setObjectName("muted")
        intro.setWordWrap(True)
        self.lay.addWidget(heading)
        self.lay.addWidget(intro)


class WelcomePage(_Page):
    def __init__(self):
        super().__init__(
            "Te damos la bienvenida a Zoom2TXT",
            "Convierte tus clases grabadas en texto que puedes leer, buscar y consultar. La "
            "configuración toma unos dos minutos y se hace una sola vez.",
        )
        for icon, title, text in (
            ("graduation-cap", "Tu campus", "Para encontrar solo tus grabaciones de Blackboard."),
            ("key-round", "Tu clave de Gemini", "Es gratuita y hace la transcripción."),
            ("folder-open", "Tus carpetas", "Dónde se guardan los videos y los textos."),
        ):
            row = QHBoxLayout()
            row.setSpacing(12)
            row.addWidget(widgets.icon_badge(icon, "LINK", 36))
            copy = QVBoxLayout()
            copy.setSpacing(1)
            name = QLabel(title)
            name.setObjectName("h3")
            detail = QLabel(text)
            detail.setObjectName("muted")
            copy.addWidget(name)
            copy.addWidget(detail)
            row.addLayout(copy, 1)
            self.lay.addLayout(row)
        privacy = QLabel(
            "Tus contraseñas y tu clave se guardan cifradas en esta PC. El audio de cada clase se "
            "envía a Gemini en tramos y la app pide a Google borrarlo al terminar cada uno."
        )
        privacy.setObjectName("faint")
        privacy.setWordWrap(True)
        self.lay.addStretch()
        self.lay.addWidget(privacy)


class AccountPage(_Page):
    def __init__(self, settings: Settings):
        super().__init__(
            "Conecta tu Blackboard",
            "La misma cuenta con la que entras a tu campus. Si solo vas a transcribir tus propios "
            "archivos, deja esto vacío y sigue.",
        )
        self._settings = settings
        self.account = AccountForm(settings)
        self.account.changed.connect(self._on_changed)
        self.lay.addWidget(self.account)
        self.connect_btn = widgets.button("Iniciar sesión ahora", "log-in", "secondary")
        self.connect_btn.clicked.connect(self._connect)
        row = QHBoxLayout()
        row.addWidget(self.connect_btn)
        row.addStretch()
        self.lay.addLayout(row)
        self.status = widgets.Banner(
            "También puedes hacerlo después: la app te lo pedirá al buscar clases. Si tu universidad "
            "usa verificación en dos pasos, se completa en su propia página."
        )
        self.lay.addWidget(self.status)
        self.lay.addStretch()
        self._on_changed()

    def _on_changed(self) -> None:
        self.connect_btn.setEnabled(self.isComplete() and bool(self.account.values()[1]))
        self.completeChanged.emit()

    def isComplete(self) -> bool:
        return not self.account.problem()

    def validatePage(self) -> bool:
        return self.account.save(self._settings)

    def _connect(self) -> None:
        if self.validatePage() and connect_blackboard(self, self._settings, lambda _: None):
            self.status.show_message("Listo: tu sesión quedó guardada.", "success")


class KeyPage(_Page):
    def __init__(self, settings: Settings):
        super().__init__(
            "Tu clave de Gemini",
            "Gemini hace la transcripción con tu propia clave gratuita de Google. Alcanza para "
            "varias clases al día y no pide tarjeta.",
        )
        self._settings = settings
        self.key = GeminiKeyField()
        self.key.changed.connect(self.completeChanged)
        self.lay.addWidget(self.key)
        note = QLabel("En el plan gratuito, Google puede usar lo que le envías para mejorar sus productos.")
        note.setObjectName("faint")
        note.setWordWrap(True)
        self.lay.addStretch()
        self.lay.addWidget(note)

    def isComplete(self) -> bool:
        return self.key.ready()

    def validatePage(self) -> bool:
        return self.key.save(self._settings)


class FoldersPage(_Page):
    def __init__(self, settings: Settings):
        super().__init__(
            "Tus carpetas",
            "Puedes dejar estas y cambiarlas cuando quieras en Ajustes.",
        )
        self._settings = settings
        form = widgets.Form()
        self.transcripts = PathField(str(settings.transcripts_dir))
        self.videos = PathField(str(settings.videos_dir))
        form.add("Transcripciones", self.transcripts)
        form.add("Videos", self.videos)
        self.lay.addLayout(form)
        self.lay.addStretch()

    def validatePage(self) -> bool:
        folders = Path(self.transcripts.text()), Path(self.videos.text())
        if not all(folder.is_absolute() for folder in folders):
            QMessageBox.warning(self, "Falta una carpeta", "Elige una carpeta completa para cada una.")
            return False
        self._settings.transcripts_dir, self._settings.videos_dir = folders
        return True


class SetupWizard(widgets.WaitForWorkers, QWizard):
    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self._settings = settings
        self.setWindowTitle("Configurar Zoom2TXT")
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.setOption(QWizard.WizardOption.NoBackButtonOnStartPage)
        self.setMinimumSize(600, 460)
        widgets.fit_screen(self, 680, 560)
        for button, text in (
            (QWizard.WizardButton.NextButton, "Siguiente"),
            (QWizard.WizardButton.BackButton, "Atrás"),
            (QWizard.WizardButton.FinishButton, "Empezar"),
            (QWizard.WizardButton.CancelButton, "Ahora no"),
        ):
            self.setButtonText(button, text)
        for button in (QWizard.WizardButton.NextButton, QWizard.WizardButton.FinishButton):
            self.button(button).setProperty("variant", "primary")
            widgets.repolish(self.button(button))  # Qt ya lo había dibujado como uno cualquiera
        for page in (
            WelcomePage(), AccountPage(settings), KeyPage(settings), FoldersPage(settings)
        ):  # fmt: skip
            self.addPage(page)

    def accept(self) -> None:
        self._settings.wizard_done = True
        self._settings.save()
        super().accept()
