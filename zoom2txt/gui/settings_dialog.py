"""Ajustes, en pestañas. Nada cambia hasta pulsar «Guardar cambios»."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.ai_models import AUTO_MODEL, ModelRouter
from zoom2txt.auth.credentials import delete_blackboard_password
from zoom2txt.backup import export_history, restore_history
from zoom2txt.config import BB_COOKIES_FILE, DATA_DIR, MAX_BATCH, Settings, detect_drive_dir
from zoom2txt.gui import files, widgets
from zoom2txt.gui.blackboard_login import AccountForm
from zoom2txt.gui.gemini_key import GeminiKeyField
from zoom2txt.gui.path_field import PathField
from zoom2txt.security import redact
from zoom2txt.storage import StateStore

BACKUP_FILTER = "Respaldo Zoom2TXT (*.zip)"


class NotebookLMConnectionTestWorker(QThread):
    """Prueba la conexión con la CLI de notebooklm-py en segundo plano."""

    finished_test = Signal(bool, str)

    def __init__(self, cli: str, home: str, parent=None):
        super().__init__(parent)
        self._cli = cli
        self._home = home
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        from zoom2txt.notebooklm_upload import test_notebooklm_connection

        result = test_notebooklm_connection(self._cli, self._home, cancel=self._cancel)
        self.finished_test.emit(*result)


class _Page(QScrollArea):
    """Una pestaña: tarjetas una debajo de otra."""

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        self._cards = QVBoxLayout(body)
        self._cards.setContentsMargins(2, 14, 12, 8)
        self._cards.setSpacing(12)
        self._cards.addStretch()
        self.setWidget(body)

    def card(self, title: str, text: str = "") -> widgets.Card:
        card = widgets.Card(title, text)
        self._cards.insertWidget(self._cards.count() - 1, card)
        return card


def _form(card: widgets.Card) -> QFormLayout:
    form = QFormLayout()
    form.setVerticalSpacing(10)
    form.setHorizontalSpacing(16)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
    card.body.addLayout(form)
    return form


def _note(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("faint")
    label.setWordWrap(True)
    return label


def _option(card: widgets.Card, text: str, checked: bool, help_text: str = "") -> QCheckBox:
    """Casilla con su explicación debajo, siempre a la vista."""
    box = QCheckBox(text)
    box.setChecked(checked)
    column = QVBoxLayout()
    column.setSpacing(2)
    column.addWidget(box)
    if help_text:
        note = _note(help_text)
        note.setContentsMargins(26, 0, 0, 0)
        column.addWidget(note)
        box.setAccessibleDescription(help_text)
    card.body.addLayout(column)
    return box


def _choice(options: dict[str, str], current: str) -> QComboBox:
    combo = QComboBox()
    for value, text in options.items():
        combo.addItem(text, value)
    combo.setCurrentIndex(max(0, combo.findData(current)))
    return combo


class SettingsDialog(widgets.WaitForWorkers, QDialog):
    def __init__(
        self,
        settings: Settings,
        parent=None,
        *,
        section: str = "accounts",
        notice: str = "",
        account_locked: bool = False,
    ):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Ajustes")
        self.resize(820, 700)
        self.setMinimumSize(600, 440)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(12)
        title = QLabel("Ajustes")
        title.setObjectName("h1")
        outer.addWidget(title)
        if notice:
            outer.addWidget(widgets.Banner(notice, "warning"))
        self.tabs = QTabWidget()
        self._sections: dict[str, QWidget] = {}
        for key, name, build in (
            ("accounts", "Cuentas", lambda page: self._build_accounts(page, account_locked)),
            ("folders", "Carpetas", self._build_folders),
            ("transcription", "Transcripción", self._build_transcription),
            ("assistant", "Asistente IA", self._build_assistant),
            ("notebooklm", "NotebookLM", self._build_notebooklm),
            ("general", "General", self._build_general),
        ):
            page = _Page()
            build(page)
            self._sections[key] = page
            self.tabs.addTab(page, name)
        outer.addWidget(self.tabs, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        cancel = widgets.button("Cancelar", None, "secondary")
        cancel.clicked.connect(self.reject)
        save = widgets.button("Guardar cambios", None, "primary")
        save.setDefault(True)
        save.clicked.connect(self._save)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        outer.addLayout(buttons)
        self._open(section)

    def _open(self, section: str) -> None:
        self.tabs.setCurrentWidget(self._sections[section])

    # ── Pestañas ──────────────────────────────────────────────────
    def _build_accounts(self, page: _Page, locked: bool) -> None:
        campus = page.card(
            "Blackboard", "Para encontrar las grabaciones y el material de tus cursos."
        )
        self.account = AccountForm(self.settings)
        self.account.setEnabled(not locked)
        campus.body.addWidget(self.account)
        if locked:
            campus.body.addWidget(
                widgets.Banner("Para cambiar de cuenta, primero pausa lo que está en marcha.")
            )
        self.forget_btn = widgets.button("Olvidar sesión y contraseña", None, "danger")
        self.forget_btn.setEnabled(not locked)
        self.forget_btn.clicked.connect(self._forget_session)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.forget_btn)
        campus.body.addLayout(row)
        gemini = page.card(
            "Clave de Gemini",
            "Transcribe tus clases y responde en el asistente. Es gratuita y se guarda cifrada en "
            "esta PC.",
        )
        self.key = GeminiKeyField()
        gemini.body.addWidget(self.key)

    def _build_folders(self, page: _Page) -> None:
        local = page.card("En esta PC")
        form = _form(local)
        self.transcripts = PathField(str(self.settings.transcripts_dir))
        self.videos = PathField(str(self.settings.videos_dir))
        self.materials = PathField(str(self.settings.materials_dir))
        form.addRow("Transcripciones", self.transcripts)
        form.addRow("Videos", self.videos)
        form.addRow("Material de cursos", self.materials)
        self.delete_video_chk = _option(
            local,
            "Borrar el video cuando su transcripción esté lista",
            self.settings.delete_local_video,
            "Libera espacio. Solo se borra lo que descargó la app, nunca tus propios archivos.",
        )
        cloud = page.card(
            "Segunda copia",
            "Cada transcripción se copia también aquí. Si eliges una carpeta de Google Drive o "
            "OneDrive, ese programa se encarga de subirla.",
        )
        self.drive = PathField(self.settings.drive_dir, "Opcional")
        _form(cloud).addRow("Carpeta", self.drive)
        find = widgets.button(
            "Usar mi Google Drive", "hard-drive", "ghost",
            "Busca Google Drive para escritorio y prepara una carpeta para tus transcripciones.",
        )  # fmt: skip
        find.clicked.connect(self._use_google_drive)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(find)
        cloud.body.addLayout(row)

    def _build_transcription(self, page: _Page) -> None:
        settings = self.settings
        search = page.card("Búsqueda de clases")
        self.scan_chk = _option(
            search, "Buscar clases nuevas al abrir la app", settings.scan_on_start
        )
        self.auto_start_chk = _option(
            search,
            "Transcribir en ese momento las que queden marcadas",
            settings.transcribe_on_start,
            "La cola empieza sola, sin que pulses nada.",
        )
        self.auto_start_chk.setEnabled(settings.scan_on_start)
        self.scan_chk.toggled.connect(self.auto_start_chk.setEnabled)
        self.longest_chk = _option(
            search,
            "Marcar solo la grabación más larga de cada día",
            settings.longest_per_day,
            "Evita repetir cuando un profesor publica varias partes. Las demás siguen en la lista.",
        )
        self.batch = QSpinBox()
        self.batch.setRange(1, MAX_BATCH)
        self.batch.setMaximumWidth(110)
        self.batch.setValue(settings.batch_size)
        _form(search).addRow("Clases que quedan marcadas al buscar", self.batch)

        text = page.card("Texto")
        self.time_marks_chk = _option(
            text,
            "Escribir el minuto de cada párrafo, por ejemplo [0:35]",
            settings.txt_time_marks,
            "Es exacto con Gemini Transcribe 1. Con los modelos de respaldo es aproximado y se "
            "escribe con una tilde: [~0:35].",
        )

        quota = page.card("Cuota gratuita de Gemini")
        self.fallback_chk = _option(
            quota,
            "Seguir con otro modelo si se agota la cuota del día",
            settings.transcribe_fallback,
            "Una clase de 2 horas usa unos 6 pedidos de Gemini Transcribe 1. Si se agotan, la app "
            "sigue con Gemini 3.5 Transcribe y luego con Gemini 3.1 Flash-Lite, que tienen cuota "
            "propia pero son menos precisos.",
        )
        self.auto_resume_chk = _option(
            quota,
            "Continuar sola cuando Google renueve la cuota",
            settings.auto_resume_quota,
            "Si dejas la app abierta, la cola sigue alrededor de las 3:00 de Lima.",
        )
        page.card(
            "Privacidad",
            "El audio se envía a Gemini en tramos de unos 20 minutos y la app pide a Google "
            "borrarlo al terminar cada tramo. Si ese pedido falla, Google lo elimina a las 48 horas.",
        )

    def _build_assistant(self, page: _Page) -> None:
        settings = self.settings
        router = ModelRouter(StateStore(settings))
        card = page.card("Respuestas", f"{router.usage_summary()}.")
        form = _form(card)
        self.model_combo = _choice(
            {
                AUTO_MODEL: "Automático (recomendado)",
                **{model.id: model.label for model in router.available()},
            },
            settings.gemini_model,
        )
        form.addRow("Modelo", self.model_combo)
        self.grounding_combo = _choice(
            {
                "strict": "Solo con mis fuentes (recomendado)",
                "tutor": "Con mis fuentes y conocimiento general, señalado aparte",
            },
            settings.ai_grounding,
        )
        form.addRow("Responder", self.grounding_combo)
        card.body.addWidget(
            _note(
                "Automático usa un modelo rápido para conversar y uno más capaz para guías y "
                "simulacros, y evita los que agotaron su cuota."
            )
        )
        self.cards_chk = _option(
            page.card("Ficha de cada clase"),
            "Preparar una ficha al terminar cada transcripción",
            settings.class_cards,
            "Un resumen, los temas con su minuto y las tareas y fechas que mencionó el profesor, que "
            "pasan a la agenda de Inicio. Es un pedido más por clase, a un modelo con mucha cuota.",
        )
        search = page.card("Búsqueda en tus fuentes")
        self.smart_search_chk = _option(
            search,
            "Encontrar ideas parecidas, no solo las mismas palabras",
            settings.smart_search,
            "Cuando tus fuentes no caben enteras, Gemini sugiere con qué otras palabras pudo decirlo "
            "el profesor. Es un pedido corto más por pregunta, a un modelo con mucha cuota.",
        )

    def _build_notebooklm(self, page: _Page) -> None:
        settings = self.settings
        compendium = page.card(
            "Un documento por curso",
            "Junta todas las clases de un curso en un solo archivo, para usarlo como una única fuente "
            "en NotebookLM.",
        )
        self.compendium_chk = _option(
            compendium,
            "Mantener el documento de cada curso en la segunda carpeta",
            settings.notebooklm_compendium,
            "Necesita una carpeta en Carpetas → Segunda copia.",
        )
        upload = page.card("NotebookLM (experimental, no oficial)")
        self.upload_chk = _option(
            upload, "Subir cada clase a NotebookLM automáticamente", settings.notebooklm_upload
        )
        form = _form(upload)
        self.nlm_cli = PathField(settings.notebooklm_cli, "Detección automática", file=True)
        self.nlm_home = PathField(settings.notebooklm_home, "Detección automática")
        form.addRow("Programa notebooklm-py", self.nlm_cli)
        form.addRow("Carpeta de su sesión", self.nlm_home)
        self.nlm_test_btn = widgets.button("Probar conexión", "zap", "secondary")
        self.nlm_test_btn.clicked.connect(self._test_notebooklm)
        row = QHBoxLayout()
        row.addWidget(self.nlm_test_btn)
        row.addStretch()
        upload.body.addLayout(row)
        self.nlm_status = widgets.Banner()
        self.nlm_status.hide()
        upload.body.addWidget(self.nlm_status)
        upload.body.addWidget(
            _note(
                "Usa una herramienta comunitaria que Google puede cambiar o bloquear sin aviso. La "
                "sesión de Google queda en esa carpeta de esta PC; Zoom2TXT nunca lee sus cookies. "
                "Para iniciar sesión, ejecuta una vez «notebooklm login --browser msedge» con "
                "NOTEBOOKLM_HOME apuntando a esa carpeta."
            )
        )

    def _build_general(self, page: _Page) -> None:
        look = page.card("Apariencia")
        self.theme_combo = _choice({"dark": "Oscuro", "light": "Claro"}, self.settings.theme)
        _form(look).addRow("Tema", self.theme_combo)
        backup = page.card(
            "Respaldo del historial",
            "Para llevar tu historial y tus preferencias a otra PC. No incluye videos, "
            "transcripciones, contraseñas ni claves.",
        )
        row = QHBoxLayout()
        row.setSpacing(8)
        for text, icon, run in (
            ("Exportar", "upload", self._export_history),
            ("Restaurar", "download", self._restore_history),
        ):
            button = widgets.button(text, icon, "secondary")
            button.clicked.connect(run)
            row.addWidget(button)
        row.addStretch()
        backup.body.addLayout(row)
        data = page.card(
            "Datos de la app", "El historial, el índice del asistente y el registro de errores."
        )
        folder = widgets.button("Abrir carpeta de datos", "folder-open", "secondary")
        folder.clicked.connect(lambda: files.open_folder(DATA_DIR))
        row = QHBoxLayout()
        row.addWidget(folder)
        row.addStretch()
        data.body.addLayout(row)

    # ── Acciones ──────────────────────────────────────────────────
    def _use_google_drive(self) -> None:
        folder = detect_drive_dir()
        if not folder:
            QMessageBox.information(
                self,
                "Google Drive",
                "No encontré Google Drive para escritorio en esta PC. Instálalo e inicia sesión, "
                "o elige otra carpeta.",
            )
            return
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "No se pudo preparar la carpeta", redact(exc))
            return
        self.drive.edit.setText(folder)

    def _forget_session(self) -> None:
        answer = QMessageBox.question(
            self,
            "Olvidar sesión y contraseña",
            "Se borran de esta PC tu sesión y tu contraseña de Blackboard. Tus clases y tu historial "
            "se conservan. ¿Continuar?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        BB_COOKIES_FILE.unlink(missing_ok=True)
        delete_blackboard_password(self.settings.blackboard_url, self.settings.zoom_user)
        for file in (DATA_DIR / "sessions" / StateStore(self.settings).namespace).glob("*.json"):
            file.unlink()
        self.account.password_edit.setPlaceholderText("Olvidada. La próxima búsqueda la pedirá.")

    def _test_notebooklm(self) -> None:
        self.nlm_test_btn.setEnabled(False)
        self.nlm_status.show_message("Conectando con NotebookLM…", "info")
        worker = NotebookLMConnectionTestWorker(self.nlm_cli.text(), self.nlm_home.text(), self)
        worker.finished_test.connect(self._show_notebooklm_result)
        worker.start()

    def _show_notebooklm_result(self, ok: bool, message: str) -> None:
        self.nlm_test_btn.setEnabled(True)
        self.nlm_status.show_message(message, "success" if ok else "error")

    def _export_history(self) -> None:
        name = f"Zoom2TXT-historial-{datetime.now():%Y-%m-%d}.zip"
        selected, _ = QFileDialog.getSaveFileName(
            self, "Exportar historial", str(Path.home() / name), BACKUP_FILTER
        )
        if not selected:
            return
        try:
            destination = export_history(self.settings, Path(selected))
        except Exception as exc:  # noqa: BLE001 — la persona ve el motivo
            QMessageBox.warning(self, "No se pudo exportar", redact(exc))
            return
        QMessageBox.information(self, "Respaldo creado", f"Se guardó en:\n{destination}")

    def _restore_history(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self, "Restaurar historial", str(Path.home()), BACKUP_FILTER
        )
        if not selected:
            return
        answer = QMessageBox.question(
            self,
            "Restaurar historial",
            "Lo del respaldo se suma a tu historial actual, sin tocar tus claves ni tus archivos. "
            "¿Continuar?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            count, safety_copy = restore_history(self.settings, Path(selected))
        except Exception as exc:  # noqa: BLE001 — el respaldo puede venir de cualquier lado
            QMessageBox.warning(
                self, "No se pudo restaurar", f"Tu historial no cambió.\n\n{redact(exc)}"
            )
            return
        done = (
            f"Se añadieron o actualizaron {count} registros."
            if count
            else "Esta PC ya tenía todo lo del respaldo, igual o más reciente."
        )
        QMessageBox.information(
            self, "Historial restaurado", f"{done}\n\nAntes se guardó una copia en:\n{safety_copy}"
        )

    # ── Guardar ───────────────────────────────────────────────────
    def _problem(self) -> tuple[str, str] | None:
        """(pestaña, qué corregir) de lo primero que esté mal."""
        for field, name in (
            (self.transcripts, "transcripciones"),
            (self.videos, "videos"),
            (self.materials, "material"),
        ):
            if not Path(field.text()).is_absolute():
                return "folders", f"Elige una carpeta completa para {name}."
        if self.drive.text() and not Path(self.drive.text()).is_dir():
            return "folders", "La carpeta de la segunda copia no existe o no está conectada."
        problem = self.account.problem()
        return ("accounts", problem) if problem else None

    def _save(self) -> None:
        problem = self._problem()
        if problem:
            self._open(problem[0])
            QMessageBox.warning(self, "Revisa los ajustes", problem[1])
            return
        if self.settings.zoom_user and self.account.differs():
            answer = QMessageBox.question(
                self,
                "Cambiar de cuenta",
                "Cada cuenta tiene su propio historial. El de la cuenta actual se conserva y vuelve "
                "si regresas a ella. ¿Continuar?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        updated = replace(
            self.settings,
            transcripts_dir=Path(self.transcripts.text()).resolve(),
            videos_dir=Path(self.videos.text()).resolve(),
            materials_dir=Path(self.materials.text()).resolve(),
            drive_dir=self.drive.text(),
            delete_local_video=self.delete_video_chk.isChecked(),
            scan_on_start=self.scan_chk.isChecked(),
            transcribe_on_start=self.auto_start_chk.isChecked(),
            longest_per_day=self.longest_chk.isChecked(),
            batch_size=self.batch.value(),
            txt_time_marks=self.time_marks_chk.isChecked(),
            transcribe_fallback=self.fallback_chk.isChecked(),
            auto_resume_quota=self.auto_resume_chk.isChecked(),
            gemini_model=self.model_combo.currentData(),
            ai_grounding=self.grounding_combo.currentData(),
            smart_search=self.smart_search_chk.isChecked(),
            class_cards=self.cards_chk.isChecked(),
            notebooklm_compendium=self.compendium_chk.isChecked(),
            notebooklm_upload=self.upload_chk.isChecked(),
            notebooklm_cli=self.nlm_cli.text(),
            notebooklm_home=self.nlm_home.text(),
            theme=self.theme_combo.currentData(),
        )
        if not self.account.save(updated) or not self.key.save(updated):
            return
        try:
            updated.save()
        except OSError as exc:
            QMessageBox.warning(self, "No se pudieron guardar los ajustes", redact(exc))
            return
        self.settings.__dict__.update(updated.__dict__)
        self.accept()
