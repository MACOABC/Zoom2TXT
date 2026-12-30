"""Desktop settings: accessible scroll layout and conservative choices."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.auth.credentials import set_blackboard_password, set_zoom_password
from zoom2txt.config import (
    BB_COOKIES_FILE,
    DATA_DIR,
    load_gemini_api_key,
    save_gemini_api_key,
    stored_gemini_api_key,
)
from zoom2txt.gui.setup_wizard import SetupWizard
from zoom2txt.workflow import DAILY_LIMIT


class NotebookLMConnectionTestWorker(QThread):
    """Prueba la conexión con la CLI de notebooklm-py en segundo plano."""

    finished_test = Signal(bool, str)

    def __init__(self, cli: str, home: str, parent=None):
        super().__init__(parent)
        self._cli = cli
        self._home = home

    def run(self) -> None:
        from zoom2txt.notebooklm_upload import test_notebooklm_connection

        ok, msg = test_notebooklm_connection(self._cli, self._home)
        self.finished_test.emit(ok, msg)


class SettingsDialog(QDialog):
    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Ajustes · Zoom2TXT")
        self.resize(760, 680)
        self.setMinimumSize(560, 440)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setSpacing(8)
        title = QLabel("Tu espacio de trabajo")
        title.setObjectName("h1")
        outer.addWidget(title)
        intro = QLabel(
            "Carpetas, privacidad y preferencias. Las sesiones permanecen protegidas en esta PC."
        )
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        outer.addWidget(intro)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 16, 12, 16)
        lay.setSpacing(24)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        def section(label):
            group = QVBoxLayout()
            group.setSpacing(12)
            heading = QLabel(label)
            heading.setObjectName("h2")
            group.addWidget(heading)
            form = QFormLayout()
            form.setVerticalSpacing(12)
            form.setHorizontalSpacing(16)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            group.addLayout(form)
            lay.addLayout(group)
            return form

        form = section("Archivos")
        self.videos_edit = QLineEdit(str(settings.videos_dir))
        self.trans_edit = QLineEdit(str(settings.transcripts_dir))
        self.mat_edit = QLineEdit(str(settings.materials_dir))
        self.drive_edit = QLineEdit(settings.drive_dir)
        self.drive_edit.setPlaceholderText("Opcional · segunda copia local")
        for label, edit in (
            ("Videos temporales", self.videos_edit),
            ("Transcripciones", self.trans_edit),
            ("Material de cursos", self.mat_edit),
            ("Carpeta de copia", self.drive_edit),
        ):
            form.addRow(label, self._with_browse(edit))
        self.notebooklm_compendium_chk = QCheckBox(
            "Mantener un compendio por curso para NotebookLM en la carpeta de copia"
        )
        self.notebooklm_compendium_chk.setChecked(
            bool(getattr(settings, "notebooklm_compendium", False))
        )
        form.addRow("", self.notebooklm_compendium_chk)
        notebooklm_note = QLabel(
            "Google Drive para Escritorio lo sube solo y en NotebookLM basta una fuente por curso."
        )
        notebooklm_note.setWordWrap(True)
        notebooklm_note.setObjectName("muted")
        form.addRow("", notebooklm_note)
        note = QLabel(
            "Una carpeta de Drive es una copia local: esta app no confirma la llegada a la nube. Puedes reintentar copias pendientes desde Historial."
        )
        note.setWordWrap(True)
        note.setObjectName("muted")
        lay.addWidget(note)
        form = section("Procesamiento y privacidad")
        self.batch = QSpinBox()
        self.batch.setMaximumWidth(120)
        self.batch.setRange(1, 12)
        self.batch.setValue(settings.batch_size)
        form.addRow("Clases por tanda", self.batch)
        self.longest = QCheckBox("Proponer la grabación más larga de cada día")
        self.longest.setChecked(settings.longest_per_day)
        self.longest.setToolTip(
            "No borra ni omite las demás. Desactívalo para ver todas las sesiones."
        )
        form.addRow("", self.longest)
        self.scan_on_start = QCheckBox("Buscar clases nuevas al abrir la aplicación")
        self.scan_on_start.setChecked(getattr(settings, "scan_on_start", False))
        self.scan_on_start.setToolTip(
            "Al iniciar, revisa Blackboard y deja la tanda lista. No descarga ni sube nada "
            "hasta que pulses Procesar."
        )
        form.addRow("", self.scan_on_start)
        self.fallback_chk = QCheckBox(
            "Si se agota la cuota diaria de Gemini Transcribe 1, seguir con Gemini 3.5 Transcribe y luego Gemini 3.1 Flash-Lite"
        )
        self.fallback_chk.setChecked(getattr(settings, "transcribe_fallback", True))
        self.fallback_chk.setToolTip(
            "Una clase de 2 horas gasta unos 6 pedidos de Gemini Transcribe 1. Si se agota su cuota "
            "o el servicio está caído, la app sigue con los otros dos modelos, cada uno con su "
            "propia cuota gratuita."
        )
        form.addRow("Transcripción", self.fallback_chk)
        self.auto_resume_chk = QCheckBox(
            "Si se agota la cuota de Gemini, retomar sola la tanda cuando Google la renueve "
            "(con la app abierta)"
        )
        self.auto_resume_chk.setChecked(getattr(settings, "auto_resume_quota", True))
        form.addRow("", self.auto_resume_chk)
        self.time_marks_chk = QCheckBox(
            "Poner en el TXT el minuto de cada párrafo, por ejemplo [0:35]"
        )
        self.time_marks_chk.setToolTip(
            "Con Gemini Transcribe 1 el minuto es exacto. Con los modelos de respaldo es una "
            "estimación y se escribe con una tilde: [~0:35]."
        )
        self.time_marks_chk.setChecked(getattr(settings, "txt_time_marks", True))
        form.addRow("", self.time_marks_chk)
        privacy_note = QLabel(
            "El audio de cada clase se envía a Gemini en tramos de unos 20 minutos y la app pide "
            "a Google borrar el audio al terminar cada tramo (si falla, Google lo elimina a las 48 h)."
        )
        privacy_note.setWordWrap(True)
        privacy_note.setObjectName("muted")
        form.addRow("", privacy_note)
        self.del_video_chk = QCheckBox("Eliminar video local tras verificar TXT y copia solicitada")
        self.del_video_chk.setChecked(settings.delete_local_video)
        form.addRow("", self.del_video_chk)
        note = QLabel(
            f"Máximo de {DAILY_LIMIT} clases nuevas por día en esta app, sumando todas las tandas. "
            "Se renueva a las 00:00 de Lima. Además, la app se detiene sola si Gemini agota su cuota "
            "gratuita diaria y la tanda continúa sola cuando Google renueva la cuota si la app está "
            "abierta (se puede desactivar arriba); lo ya transcrito nunca se repite."
        )
        note.setObjectName("muted")
        note.setWordWrap(True)
        lay.addWidget(note)
        form = section("Cuenta y apariencia")
        self.user_edit = QLineEdit(settings.zoom_user)
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pass_edit.setPlaceholderText("Dejar vacío para conservar")
        self.bb_edit = QLineEdit(settings.blackboard_url)
        self.bb_pass_edit = QLineEdit()
        self.bb_pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.bb_pass_edit.setPlaceholderText(
            "Opcional · guardar para el acceso automático al campus"
        )
        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Oscuro", "dark")
        self.theme_combo.addItem("Claro", "light")
        self.theme_combo.setCurrentIndex(1 if settings.theme == "light" else 0)
        form.addRow("Usuario institucional", self.user_edit)
        form.addRow("Contraseña de Zoom · solo modo manual", self.pass_edit)
        form.addRow("Contraseña de Blackboard", self.bb_pass_edit)
        form.addRow("Blackboard (HTTPS)", self.bb_edit)
        form.addRow("Tema", self.theme_combo)
        for label, callback in (
            ("Abrir asistente de cuentas", self._reopen_wizard),
            ("Olvidar sesión de Blackboard", self._reset_blackboard),
            ("Abrir carpeta de datos", self._open_data_dir),
        ):
            button = QPushButton(label)
            if label == "Olvidar sesión de Blackboard":
                button.setProperty("variant", "danger")
            button.clicked.connect(callback)
            lay.addWidget(button)

        ai_form = section("Asistente IA (Gemini, con tu propia clave gratuita)")
        from zoom2txt.ai_models import AUTO_MODEL, ModelRouter
        from zoom2txt.config import AI_STUDIO_APIKEY_URL

        ai_help = QLabel(
            "La IA corre en la nube de Google con tu clave de AI Studio: sin tarjeta y sin "
            "cargar tu PC.\n"
            "1) Abre aistudio.google.com/apikey con tu cuenta personal de Google.\n"
            "2) Pulsa «Create API key» y copia la clave.\n"
            "3) Pégala abajo y pulsa «Probar conexión»."
        )
        ai_help.setObjectName("muted")
        ai_help.setWordWrap(True)
        ai_form.addRow(ai_help)

        stored_key = stored_gemini_api_key()
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.gemini_key_edit = QLineEdit(stored_key)
        self.gemini_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_key_edit.setPlaceholderText(
            "Se usará GEMINI_API_KEY de este equipo (no se copia a disco)"
            if not stored_key and env_key
            else "Clave gratuita de Google AI Studio"
        )
        ai_form.addRow("GEMINI_API_KEY", self.gemini_key_edit)

        self.gemini_model_combo = QComboBox()
        self.gemini_model_combo.addItem("Automático (recomendado)", AUTO_MODEL)
        try:
            from zoom2txt.storage import StateStore

            models = ModelRouter(StateStore(settings)).available()
        except Exception:  # noqa: BLE001 — sin base local aún: solo Automático
            models = []
        for info in models:
            self.gemini_model_combo.addItem(info.label, info.id)
            self.gemini_model_combo.setItemData(
                self.gemini_model_combo.count() - 1, info.blurb, Qt.ItemDataRole.ToolTipRole
            )
        idx = self.gemini_model_combo.findData(settings.gemini_model)
        self.gemini_model_combo.setCurrentIndex(max(0, idx))
        self.gemini_model_combo.setToolTip(
            "Automático usa un modelo ligero para conversar y uno más capaz para guías y "
            "simulacros, y salta los que agotaron su cuota del día."
        )
        ai_form.addRow("Modelo", self.gemini_model_combo)

        self.grounding_combo = QComboBox()
        self.grounding_combo.addItem("Solo mis fuentes (recomendado)", "strict")
        self.grounding_combo.addItem("Mis fuentes + conocimiento general señalado", "tutor")
        self.grounding_combo.setCurrentIndex(
            1 if getattr(settings, "ai_grounding", "strict") == "tutor" else 0
        )
        ai_form.addRow("Respuestas", self.grounding_combo)

        self.semantic_chk = QCheckBox(
            "Búsqueda semántica (embeddings) además de la búsqueda por palabras"
        )
        self.semantic_chk.setChecked(settings.use_semantic_embeddings)
        ai_form.addRow("", self.semantic_chk)

        ai_actions = QWidget()
        ai_row = QHBoxLayout(ai_actions)
        ai_row.setContentsMargins(0, 0, 0, 0)
        ai_row.setSpacing(8)
        self.open_aistudio_btn = QPushButton("Obtener clave gratis…")
        self.open_aistudio_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(AI_STUDIO_APIKEY_URL))
        )
        self.test_gemini_btn = QPushButton("Probar conexión")
        self.test_gemini_btn.clicked.connect(self._test_gemini_api)
        self.ai_guide_btn = QPushButton("Guía paso a paso")
        self.ai_guide_btn.clicked.connect(self._open_ai_guide)
        ai_row.addWidget(self.open_aistudio_btn)
        ai_row.addWidget(self.test_gemini_btn)
        ai_row.addWidget(self.ai_guide_btn)
        ai_row.addStretch()
        ai_form.addRow(ai_actions)
        self.gemini_test_status = QLabel("")
        self.gemini_test_status.setObjectName("muted")
        self.gemini_test_status.setWordWrap(True)
        self.gemini_test_status.hide()
        ai_form.addRow(self.gemini_test_status)
        self._gemini_test_worker = None
        self._notebooklm_test_worker = None
        self._pending_done_result: int | None = None
        self._connected_workers: set[int] = set()

        nlm_form = section("NotebookLM (experimental, no oficial)")
        self.notebooklm_upload_chk = QCheckBox("Subir cada clase a NotebookLM automáticamente")
        self.notebooklm_upload_chk.setChecked(bool(getattr(settings, "notebooklm_upload", False)))
        nlm_form.addRow("", self.notebooklm_upload_chk)
        self.notebooklm_cli_edit = QLineEdit(str(getattr(settings, "notebooklm_cli", "") or ""))
        self.notebooklm_cli_edit.setPlaceholderText("Detección automática (notebooklm.exe)")
        self.notebooklm_home_edit = QLineEdit(str(getattr(settings, "notebooklm_home", "") or ""))
        self.notebooklm_home_edit.setPlaceholderText("Detección automática (carpeta de sesión)")
        nlm_form.addRow(
            "CLI de notebooklm-py",
            self._with_examinar(self.notebooklm_cli_edit, file_mode=True),
        )
        nlm_form.addRow(
            "Carpeta de sesión (NOTEBOOKLM_HOME)",
            self._with_examinar(self.notebooklm_home_edit, file_mode=False),
        )
        nlm_actions = QWidget()
        nlm_row = QHBoxLayout(nlm_actions)
        nlm_row.setContentsMargins(0, 0, 0, 0)
        nlm_row.setSpacing(8)
        self.test_notebooklm_btn = QPushButton("Probar conexión")
        self.test_notebooklm_btn.clicked.connect(self._test_notebooklm_connection)
        nlm_row.addWidget(self.test_notebooklm_btn)
        nlm_row.addStretch()
        nlm_form.addRow(nlm_actions)
        self.notebooklm_test_status = QLabel("")
        self.notebooklm_test_status.setObjectName("muted")
        self.notebooklm_test_status.setWordWrap(True)
        self.notebooklm_test_status.hide()
        nlm_form.addRow(self.notebooklm_test_status)
        self.notebooklm_warning_lbl = QLabel(
            "Aviso: usa una herramienta comunitaria no oficial (notebooklm-py). "
            "Google puede cambiarla o bloquearla sin aviso. La sesión de Google queda "
            "guardada en esa carpeta en este equipo (Zoom2TXT nunca lee ni registra las "
            "cookies). Para iniciar sesión, ejecuta una vez «notebooklm login --browser "
            "msedge» con NOTEBOOKLM_HOME apuntando a esa carpeta."
        )
        self.notebooklm_warning_lbl.setWordWrap(True)
        self.notebooklm_warning_lbl.setObjectName("muted")
        nlm_form.addRow(self.notebooklm_warning_lbl)

        backup_form = section("Respaldo y recuperación")
        backup_note = QLabel(
            "Guarda el historial, la cola y los estados de trabajo para migrarlos o recuperarlos. "
            "No incluye videos, transcripciones, contraseñas, cookies ni credenciales de Google."
        )
        backup_note.setObjectName("muted")
        backup_note.setWordWrap(True)
        backup_form.addRow(backup_note)
        backup_actions = QWidget()
        backup_row = QHBoxLayout(backup_actions)
        backup_row.setContentsMargins(0, 0, 0, 0)
        backup_row.setSpacing(8)
        export_backup = QPushButton("Exportar historial")
        export_backup.clicked.connect(self._export_history)
        restore_backup = QPushButton("Restaurar historial")
        restore_backup.clicked.connect(self._restore_history)
        backup_row.addWidget(export_backup)
        backup_row.addWidget(restore_backup)
        backup_row.addStretch()
        backup_form.addRow(backup_actions)
        lay.addStretch()
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 8, 0, 0)
        buttons.addStretch()
        cancel = QPushButton("Cancelar")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Guardar cambios")
        save.setProperty("variant", "primary")
        save.clicked.connect(self._save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        outer.addLayout(buttons)

    def _with_browse(self, edit):
        wrap = QWidget()
        row = QHBoxLayout(wrap)
        row.setContentsMargins(0, 0, 0, 0)
        btn = QPushButton("Elegir…")
        btn.clicked.connect(lambda: self._browse(edit))
        row.addWidget(edit, 1)
        row.addWidget(btn)
        return wrap

    def _browse(self, edit):
        chosen = QFileDialog.getExistingDirectory(
            self, "Elige una carpeta", edit.text() or str(Path.home())
        )
        if chosen:
            edit.setText(chosen)

    def _with_examinar(self, edit: QLineEdit, *, file_mode: bool = False) -> QWidget:
        wrap = QWidget()
        row = QHBoxLayout(wrap)
        row.setContentsMargins(0, 0, 0, 0)
        btn = QPushButton("Examinar…")
        if file_mode:
            btn.clicked.connect(lambda: self._browse_file(edit))
        else:
            btn.clicked.connect(lambda: self._browse(edit))
        row.addWidget(edit, 1)
        row.addWidget(btn)
        return wrap

    def _browse_file(self, edit: QLineEdit) -> None:
        start = edit.text().strip() or str(Path.home())
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Selecciona el ejecutable de notebooklm-py", start
        )
        if chosen:
            edit.setText(chosen)

    def _reopen_wizard(self):
        anterior_efectiva = load_gemini_api_key()
        SetupWizard(self.settings, self).exec()
        self.user_edit.setText(self.settings.zoom_user)
        self.gemini_key_edit.setText(stored_gemini_api_key())
        self._clear_quota_if_key_changed(
            self.settings, anterior_efectiva, load_gemini_api_key()
        )

    @staticmethod
    def _clear_quota_if_key_changed(settings, before: str, after: str) -> None:
        if after and after != before:
            try:
                from zoom2txt.storage import StateStore
                from zoom2txt.transcription import quota

                quota.clear_exhausted(StateStore(settings))
            except Exception:  # noqa: BLE001, S110 — limpiar cuota no debe impedir guardar
                pass

    def _reset_blackboard(self):
        if (
            QMessageBox.question(
                self,
                "Cerrar sesión",
                "Se eliminarán las copias de sesión de Blackboard de esta PC. Tus clases e historial se conservan.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        BB_COOKIES_FILE.unlink(missing_ok=True)
        from zoom2txt.auth.credentials import delete_blackboard_password

        delete_blackboard_password(self.settings.blackboard_url, self.settings.zoom_user)
        (DATA_DIR / "yt_cookies.txt").unlink(missing_ok=True)
        from zoom2txt.storage import StateStore

        folder = DATA_DIR / "sessions" / StateStore(self.settings).namespace
        if folder.is_dir():
            for file in folder.glob("*.json"):
                file.unlink()
        QMessageBox.information(
            self, "Sesión cerrada", "La próxima búsqueda pedirá iniciar sesión."
        )

    def _open_data_dir(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(DATA_DIR)))

    def _open_ai_guide(self):
        from zoom2txt.gui.assistant_view import ApiKeyGuideDialog

        ApiKeyGuideDialog(self).exec()

    def _test_gemini_api(self):
        from zoom2txt.gui.workers import GeminiConnectionTestWorker

        if self._pending_done_result is not None:
            return
        if self._gemini_test_worker and self._gemini_test_worker.isRunning():
            return
        key = self.gemini_key_edit.text().strip() or load_gemini_api_key()
        model = self.gemini_model_combo.currentData()
        self.test_gemini_btn.setEnabled(False)
        self.test_gemini_btn.setText("Probando…")
        self.gemini_test_status.setText("Conectando con Google AI Studio…")
        self.gemini_test_status.show()
        self._gemini_test_worker = GeminiConnectionTestWorker(key, model, self)
        self._gemini_test_worker.finished_test.connect(self._on_gemini_test_finished)
        self._gemini_test_worker.start()

    def _on_gemini_test_finished(self, ok: bool, message: str):
        if self._pending_done_result is not None:
            return
        from zoom2txt.gui import style

        self.test_gemini_btn.setEnabled(True)
        self.test_gemini_btn.setText("Probar conexión")
        color = style.SUCCESS if ok else style.ERROR
        self.gemini_test_status.setStyleSheet(f"color: {color}; font-weight: 600;")
        self.gemini_test_status.setText(message)
        self.gemini_test_status.show()

    def _test_notebooklm_connection(self):
        if self._pending_done_result is not None:
            return
        if self._notebooklm_test_worker and self._notebooklm_test_worker.isRunning():
            return
        cli = self.notebooklm_cli_edit.text().strip()
        home = self.notebooklm_home_edit.text().strip()
        self.test_notebooklm_btn.setEnabled(False)
        self.test_notebooklm_btn.setText("Probando…")
        self.notebooklm_test_status.setStyleSheet("")
        self.notebooklm_test_status.setText("Probando conexión con NotebookLM…")
        self.notebooklm_test_status.show()
        self._notebooklm_test_worker = NotebookLMConnectionTestWorker(cli, home, self)
        self._notebooklm_test_worker.finished_test.connect(self._on_notebooklm_test_finished)
        self._notebooklm_test_worker.start()

    def _on_notebooklm_test_finished(self, ok: bool, message: str):
        if self._pending_done_result is not None:
            return
        from zoom2txt.gui import style

        self.test_notebooklm_btn.setEnabled(True)
        self.test_notebooklm_btn.setText("Probar conexión")
        color = style.SUCCESS if ok else style.ERROR
        self.notebooklm_test_status.setStyleSheet(f"color: {color}; font-weight: 600;")
        self.notebooklm_test_status.setText(message)
        self.notebooklm_test_status.show()

    def _running_test_workers(self) -> list[QThread]:
        running: list[QThread] = []
        seen: set[int] = set()
        for worker in (self._gemini_test_worker, self._notebooklm_test_worker):
            if worker is not None and worker.isRunning():
                running.append(worker)
                seen.add(id(worker))
        for child in self.findChildren(QThread):
            if child.isRunning() and id(child) not in seen:
                running.append(child)
                seen.add(id(child))
        return running

    def done(self, result: int) -> None:
        running = self._running_test_workers()
        if running:
            if self._pending_done_result is None:
                self._pending_done_result = result
            for btn in self.findChildren(QPushButton):
                btn.setEnabled(False)
            if self._gemini_test_worker is not None and self._gemini_test_worker.isRunning():
                self.gemini_test_status.setText("Terminando la prueba de conexión…")
                self.gemini_test_status.show()
            if (
                self._notebooklm_test_worker is not None
                and self._notebooklm_test_worker.isRunning()
            ):
                self.notebooklm_test_status.setText("Terminando la prueba de conexión…")
                self.notebooklm_test_status.show()
            for worker in running:
                if id(worker) not in self._connected_workers:
                    self._connected_workers.add(id(worker))
                    worker.finished.connect(self._finish_pending_done)
            if not self._running_test_workers():
                self._finish_pending_done()
            return
        self._pending_done_result = None
        QDialog.done(self, result)

    def _finish_pending_done(self) -> None:
        if self._pending_done_result is None:
            return
        if self._running_test_workers():
            return
        result = self._pending_done_result
        self._pending_done_result = None
        self._connected_workers.clear()
        QDialog.done(self, result)

    def _export_history(self):
        from zoom2txt.backup import export_history

        folder = Path.home() / "Documents"
        if not folder.is_dir():
            folder = Path.home()
        default = folder / (f"Zoom2TXT-historial-{datetime.now(UTC):%Y-%m-%d}.zip")
        selected, _ = QFileDialog.getSaveFileName(
            self,
            "Exportar historial sin credenciales",
            str(default),
            "Respaldo Zoom2TXT (*.zip)",
        )
        if not selected:
            return
        try:
            destination = export_history(self.settings, Path(selected))
            QMessageBox.information(
                self,
                "Respaldo creado",
                "Se guardó el historial sin credenciales ni archivos de clase en:\n"
                + str(destination),
            )
        except Exception as exc:  # noqa: BLE001 — GUI boundary
            from zoom2txt.security import redact

            QMessageBox.warning(
                self,
                "No se pudo exportar",
                "El historial local no cambió. Elige otra ubicación.\n\n" + redact(exc),
            )

    def _restore_history(self):
        from zoom2txt.backup import restore_history

        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Restaurar historial de Zoom2TXT",
            str(Path.home()),
            "Respaldo Zoom2TXT (*.zip)",
        )
        if not selected:
            return
        if (
            QMessageBox.question(
                self,
                "Restaurar historial",
                "Se combinarán la cola y el historial del respaldo con este perfil. "
                "No se reemplazan credenciales ni archivos de clase. ¿Continuar?",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            count, safety_copy = restore_history(self.settings, Path(selected))
            QMessageBox.information(
                self,
                "Historial restaurado",
                (
                    f"Se añadieron o actualizaron {count} registros."
                    if count
                    else "Este equipo ya tenía todo lo del respaldo, igual o más reciente."
                )
                + " Zoom2TXT creó antes una copia de seguridad local:\n"
                + str(safety_copy),
            )
        except Exception as exc:  # noqa: BLE001 — untrusted backup boundary
            from zoom2txt.security import redact

            QMessageBox.warning(
                self,
                "Respaldo no restaurado",
                "No se modificó el historial. Verifica que sea un ZIP exportado por Zoom2TXT.\n\n"
                + redact(exc),
            )

    def _save(self):
        try:
            edits = [self.videos_edit, self.trans_edit, self.mat_edit]
            if any(not e.text().strip() or not Path(e.text().strip()).is_absolute() for e in edits):
                raise ValueError(
                    "Elige carpetas completas para videos, transcripciones y material."
                )
            drive = self.drive_edit.text().strip()
            if drive and (not Path(drive).is_absolute() or not Path(drive).is_dir()):
                raise ValueError(
                    "La carpeta de copia debe existir y estar conectada, o puedes dejarla vacía."
                )
            base = self.bb_edit.text().strip().rstrip("/")
            parsed = urlparse(base)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError(
                    "La dirección de Blackboard debe ser HTTPS y no incluir credenciales."
                )
            user = self.user_edit.text().strip()
            if not user:
                raise ValueError("Escribe tu usuario institucional.")
            changed = user != self.settings.zoom_user or base != self.settings.blackboard_url
            if (
                changed
                and QMessageBox.question(
                    self,
                    "Cambiar perfil",
                    "Se usará un historial separado y se cerrará la sesión de Blackboard. No se eliminarán tus archivos. ¿Continuar?",
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            tecleada = self.gemini_key_edit.text().strip()
            anterior = stored_gemini_api_key()
            anterior_efectiva = load_gemini_api_key()
            if tecleada != anterior:
                try:
                    save_gemini_api_key(tecleada)
                except RuntimeError as exc:
                    QMessageBox.warning(self, "No se pudo guardar la clave", str(exc))
                    return
            nueva_efectiva = tecleada or load_gemini_api_key()
            updated = replace(
                self.settings,
                videos_dir=Path(edits[0].text().strip()).resolve(),
                transcripts_dir=Path(edits[1].text().strip()).resolve(),
                materials_dir=Path(edits[2].text().strip()).resolve(),
                zoom_user=user,
                blackboard_url=base,
                drive_dir=drive,
                notebooklm_compendium=self.notebooklm_compendium_chk.isChecked(),
                notebooklm_upload=self.notebooklm_upload_chk.isChecked(),
                notebooklm_cli=self.notebooklm_cli_edit.text().strip(),
                notebooklm_home=self.notebooklm_home_edit.text().strip(),
                theme=self.theme_combo.currentData(),
                batch_size=self.batch.value(),
                longest_per_day=self.longest.isChecked(),
                transcribe_fallback=self.fallback_chk.isChecked(),
                auto_resume_quota=self.auto_resume_chk.isChecked(),
                txt_time_marks=self.time_marks_chk.isChecked(),
                delete_local_video=self.del_video_chk.isChecked(),
                gemini_api_key=nueva_efectiva,
                gemini_model=self.gemini_model_combo.currentData(),
                use_semantic_embeddings=self.semantic_chk.isChecked(),
                ai_grounding=self.grounding_combo.currentData(),
                scan_on_start=self.scan_on_start.isChecked(),
            )
            if self.pass_edit.text():
                set_zoom_password(user, self.pass_edit.text())
            if self.bb_pass_edit.text():
                set_blackboard_password(base, user, self.bb_pass_edit.text())
            updated.save()
            if changed:
                BB_COOKIES_FILE.unlink(missing_ok=True)
            self.settings.__dict__.update(updated.__dict__)
            self._clear_quota_if_key_changed(updated, anterior_efectiva, nueva_efectiva)
            self.accept()
        except Exception as exc:  # noqa: BLE001 — GUI validation boundary
            from zoom2txt.security import redact

            QMessageBox.warning(self, "Revisa los ajustes", redact(exc))
