"""El asistente de estudio: conversa con tus clases y materiales.

Cada respuesta cita con ``[n]`` la frase de la que sale cada afirmación; un clic en la cita la
muestra dentro de su fuente. Las respuestas las escribe Gemini con la clave gratuita del propio
estudiante; en la PC solo se guarda y se busca el texto."""

from __future__ import annotations

import html
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import knowledge, study
from zoom2txt.assistant import Answer, Assistant
from zoom2txt.config import Settings
from zoom2txt.documents import SUPPORTED_EXTENSIONS
from zoom2txt.gui import files, style, widgets
from zoom2txt.gui.chat import (
    ChatTranscript,
    Composer,
    MessageWidget,
    SourcePeekDialog,
    source_label,
)
from zoom2txt.gui.gemini_key import KeyGuideDialog
from zoom2txt.gui.sources_panel import SourcesPanel
from zoom2txt.gui.study_dialogs import FlashcardsDialog, QuizDialog, StudySetupDialog
from zoom2txt.gui.widgets import plural
from zoom2txt.gui.workers import (
    AddFilesWorker,
    AskWorker,
    DeckWorker,
    ModelRefreshWorker,
    SyncWorker,
)
from zoom2txt.library import NO_COURSE
from zoom2txt.security import redact
from zoom2txt.storage import StateStore, atomic_write
from zoom2txt.workflow import WorkLedger

TOOL_ORDER = ("resumen", "guia", "flashcards", "quiz", "conceptos", "fechas")
NARROW = 720  # con menos ancho se esconde el panel de fuentes
DAILY_WAIT = 1800  # con una espera de media hora o más se agotó la cuota del día
SUGGESTIONS = (
    "¿Cuáles fueron las ideas principales?",
    "¿Qué recalcó el profesor para el examen?",
    "Explícame el tema más difícil con un ejemplo",
    "¿Qué tareas o fechas se mencionaron?",
)

Scope = tuple[str | None, bool]  # (curso, si son todos los cursos)


@dataclass
class _Question:
    """Una pregunta en curso y la conversación a la que pertenece."""

    typed: str  # lo que vuelve al cuadro si no se pudo responder
    shown: str  # lo que se ve en la conversación
    scope: Scope
    course: str
    session: int | None
    asked: MessageWidget
    reply: MessageWidget
    text: str = ""  # lo que lleva escrito la respuesta


class _ToolRow(QWidget):
    """Los botones de estudio. Si no caben en una fila pierden el ícono: una segunda fila le
    quitaría alto a la conversación."""

    ICON, GAP = 24, 4  # lo que ocupa un ícono dentro del botón y lo que separa dos botones

    def __init__(self):
        super().__init__()
        self._icons: dict[QPushButton, str] = {}
        self._with_icons = True
        self._flow = widgets.FlowLayout(self, self.GAP)

    def add(self, text: str, icon: str, tooltip: str) -> QPushButton:
        chip = QPushButton(text)
        chip.setProperty("variant", "chip")
        chip.setCursor(Qt.CursorShape.PointingHandCursor)
        chip.setToolTip(tooltip)
        widgets.set_icon(chip, icon, "MUTED", 14)
        self._icons[chip] = icon
        self._flow.addWidget(chip)
        return chip

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        needed = sum(chip.sizeHint().width() + self.GAP for chip in self._icons) - self.GAP
        if not self._with_icons:
            needed += self.ICON * len(self._icons)
        if self._with_icons == (needed <= self.width()):
            return
        self._with_icons = not self._with_icons
        for chip, icon in self._icons.items():
            if self._with_icons:
                widgets.set_icon(chip, icon, "MUTED", 14)
            else:
                widgets.clear_icon(chip)


class AssistantView(QWidget):
    """Fuentes a la izquierda, conversación a la derecha y herramientas de estudio."""

    read_requested = Signal(str, object)  # (ruta, opciones del lector)
    settings_requested = Signal(str)  # sección de Ajustes

    def __init__(
        self,
        settings: Settings,
        make_assistant: Callable[[Settings, StateStore], Assistant] = Assistant,
        parent=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self._make_assistant = make_assistant
        self.store = StateStore(settings)
        self.ai = make_assistant(settings, self.store)
        self.sync_worker: SyncWorker | None = None
        self.files_worker: AddFilesWorker | None = None
        self.ask_worker: AskWorker | None = None
        self.deck_worker: DeckWorker | None = None
        self.models_worker: ModelRefreshWorker | None = None
        # La conversación abierta; None = una nueva, que se guarda con su primera respuesta.
        self._session_id: int | None = None
        self._session_choice: dict[Scope, int | None] = {}
        self._question: _Question | None = None
        self._waiting_files: list[tuple[list[Path], tuple[str, str]]] = []
        self._auto_hidden = False  # las fuentes se ocultaron solas por falta de ancho
        self._indexing_since = 0.0
        self._wait_seconds = 0
        self._countdown_timer = QTimer(self, interval=1000)
        self._countdown_timer.timeout.connect(self._tick_countdown)
        self._stream_timer = QTimer(self, singleShot=True, interval=70)
        self._stream_timer.timeout.connect(self._paint_stream)
        self.setAcceptDrops(True)
        self._build()
        style.on_theme_change(self._on_theme_changed)

    # ── Construcción ──────────────────────────────────────────────
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        outer.addWidget(self._build_scope())
        self.progress_bar = QProgressBar()
        self.progress_bar.setProperty("thin", "true")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.hide()
        outer.addWidget(self.progress_bar)
        self.status = QLabel("")
        self.status.setObjectName("faint")
        self.status.setWordWrap(True)
        self.status.hide()
        outer.addWidget(self.status)
        self.sources = SourcesPanel()
        self.sources.changed.connect(self._show_scope_summary)
        self.sources.read_requested.connect(self._read_source)
        self.sources.remove_requested.connect(self._remove_source)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self.sources)
        splitter.addWidget(self._build_chat())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([264, 700])
        outer.addWidget(splitter, 1)

    def _build_scope(self) -> QWidget:
        """Arriba: qué curso se consulta."""
        card = QFrame()
        card.setObjectName("card")
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 9, 12, 9)
        lay.setSpacing(8)
        self.sources_btn = widgets.icon_button(
            "panel-left", "Mostrar u ocultar el panel de fuentes", "MUTED", 17, checkable=True
        )
        self.sources_btn.setChecked(True)
        self.sources_btn.toggled.connect(lambda shown: self.sources.setVisible(shown))
        self.course_combo = QComboBox()
        self.course_combo.setAccessibleName("Curso para consultar en el Asistente IA")
        self.course_combo.setMinimumWidth(120)
        self.course_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.course_combo.currentIndexChanged.connect(self._on_scope_changed)
        self.all_courses_btn = QPushButton("Todos los cursos")
        self.all_courses_btn.setCheckable(True)
        self.all_courses_btn.setProperty("variant", "chip")
        self.all_courses_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.all_courses_btn.setToolTip("Pregunta con las fuentes de todos tus cursos a la vez.")
        widgets.set_icon(self.all_courses_btn, "globe", "MUTED", 14)
        self.all_courses_btn.toggled.connect(self._on_all_courses_toggled)
        self.add_btn = widgets.button(
            "Añadir", "plus", "secondary", "Añade archivos o vuelve a leer tus carpetas."
        )
        self.add_menu = QMenu(self)
        self.add_menu.aboutToShow.connect(self._fill_add_menu)
        self.add_btn.setMenu(self.add_menu)
        self.connect_btn = widgets.button(
            "Conectar IA", "key-round", "primary", "Agrega tu clave gratuita de Google AI Studio."
        )
        self.connect_btn.clicked.connect(lambda: self.settings_requested.emit("accounts"))
        preferences = widgets.icon_button("settings", "Ajustes del asistente")
        preferences.clicked.connect(lambda: self.settings_requested.emit("assistant"))
        lay.addWidget(self.sources_btn)
        lay.addWidget(self.course_combo, 1)
        for widget in (self.all_courses_btn, self.add_btn, self.connect_btn, preferences):
            lay.addWidget(widget)
        return card

    def _build_chat(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 12, 16, 14)
        lay.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(4)
        self.chat_title = widgets.ElidedLabel("")
        self.chat_title.setObjectName("h2")
        header.addWidget(self.chat_title, 1)
        self.sessions_btn = widgets.icon_button("history", "Conversaciones anteriores")
        self.sessions_btn.clicked.connect(self._show_sessions_menu)
        self.new_chat_btn = widgets.icon_button("message-square-plus", "Nueva conversación")
        self.new_chat_btn.clicked.connect(self._new_chat)
        self.export_btn = widgets.icon_button("download", "Exportar conversación (Markdown o texto)")
        self.export_btn.clicked.connect(self._export_chat)
        self.delete_btn = widgets.icon_button("trash-2", "Eliminar esta conversación")
        self.delete_btn.clicked.connect(self._delete_session)
        for button in (self.sessions_btn, self.new_chat_btn, self.export_btn, self.delete_btn):
            header.addWidget(button)
        lay.addLayout(header)
        lay.addWidget(widgets.divider())

        self.chat_view = ChatTranscript()
        self.chat_view.cite_clicked.connect(self._on_cite_clicked)
        self.chat_view.suggestion_clicked.connect(lambda text: self._ask(text, text))
        self.chat_view.link_clicked.connect(self._on_welcome_link)
        lay.addWidget(self.chat_view, 1)
        self.banner = widgets.Banner("", "warning")
        self.banner.hide()
        lay.addWidget(self.banner)
        self.busy_host = QWidget()
        busy_row = QHBoxLayout(self.busy_host)
        busy_row.setContentsMargins(0, 0, 0, 0)
        busy_row.setSpacing(8)
        self.busy_label = QLabel("")
        self.busy_label.setObjectName("accent")
        busy_row.addWidget(widgets.Spinner(16))
        busy_row.addWidget(self.busy_label, 1)
        self.busy_host.hide()
        lay.addWidget(self.busy_host)
        lay.addWidget(self._build_tools())
        self.composer = Composer()
        self.composer.submitted.connect(self._send)
        self.composer.stopped.connect(self._stop_answer)
        self.composer.model_changed.connect(self._remember_model)
        self.composer.grounding_changed.connect(self._remember_grounding)
        lay.addWidget(self.composer)
        return card

    def _build_tools(self) -> QWidget:
        row = _ToolRow()
        self.tool_btns: dict[str, QPushButton] = {}
        for key in TOOL_ORDER:
            tool = study.TOOLS[key]
            # Con una palabra caben todas en una fila y la conversación gana alto.
            self.tool_btns[key] = row.add(
                tool.label.split()[0],
                tool.icon,
                f"{tool.label}. {tool.hint}\n"
                "Si antes escribes un tema en el cuadro, se centra en él.",
            )
            self.tool_btns[key].clicked.connect(partial(self.run_tool, key))
        self.saved_btn = row.add(
            "Guardados",
            "bookmark",
            "Tarjetas y simulacros que ya generaste; repetirlos no gasta cuota.",
        )
        self.saved_btn.clicked.connect(self._show_saved_menu)
        return row

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        narrow = self.width() < NARROW
        if narrow and self.sources_btn.isChecked() and not self._auto_hidden:
            self._auto_hidden = True
            self.sources_btn.setChecked(False)
        elif not narrow and self._auto_hidden:
            self._auto_hidden = False
            self.sources_btn.setChecked(True)
        self.all_courses_btn.setText("Todos" if narrow else "Todos los cursos")
        self.add_btn.setText("" if narrow else "Añadir")
        self.composer.set_compact(narrow)

    def _on_theme_changed(self) -> None:
        if self.isVisible() and not self.generating():  # si no, refresh() la pinta al volver
            self._show_sources()
            if not self.chat_view.messages():
                self._welcome()

    # ── Al abrir la página ────────────────────────────────────────
    def refresh(self) -> None:
        """Muestra lo guardado y, en segundo plano, incorpora las clases y materiales nuevos."""
        self._show_preferences()
        self.connect_btn.setVisible(not self.ai.ready())
        if not self.generating():
            self._reload_courses()
            self._show_sources()
            self._show_conversation()
        self.sync(quiet=True)
        if self.ai.needs_models() and not (self.models_worker and self.models_worker.isRunning()):
            self.models_worker = ModelRefreshWorker(self.ai.gateway, self)
            self.models_worker.done.connect(self._show_preferences)
            self.models_worker.start()

    def settings_changed(self) -> None:
        """Otra clave, otras preferencias u otra cuenta, que tiene sus propias fuentes."""
        store = StateStore(self.settings)
        if store.namespace != self.store.namespace:
            self.store = store
            self.ai = self._make_assistant(self.settings, store)
            self._session_choice.clear()
        if self.isVisible():
            self.refresh()

    # ── Preferencias ──────────────────────────────────────────────
    def _show_preferences(self) -> None:
        self.composer.show_models(self.ai.router.available(), self.settings.gemini_model)
        self.composer.show_grounding(self.settings.ai_grounding)

    def _remember_model(self, model: str) -> None:
        self.settings.gemini_model = model
        self.settings.save()

    def _remember_grounding(self, grounding: str) -> None:
        self.settings.ai_grounding = grounding
        self.settings.save()

    # ── Curso que se consulta ─────────────────────────────────────
    def _reload_courses(self) -> None:
        """Los cursos del ciclo y los que ya tienen fuentes o conversaciones."""
        courses = {row["id"]: row["name"] for row in self.store.list_rag_courses()}
        for row in WorkLedger(self.settings, self.store).course_choices():
            courses[str(row["id"])] = str(row["name"])
        chosen = self.course_combo.currentData()
        if chosen not in courses:  # la primera vez, el de la última clase incorporada
            sources = self.store.list_knowledge_sources(all_courses=True)
            newest = max(sources, key=lambda source: source["created_at"], default={})
            chosen = newest.get("course_id")
        self.course_combo.blockSignals(True)
        self.course_combo.clear()
        for course, name in sorted(courses.items(), key=lambda pair: pair[1].casefold()):
            self.course_combo.addItem(name, course)
        if not courses:
            self.course_combo.addItem("Aún no hay cursos", None)
        self.course_combo.setCurrentIndex(max(0, self.course_combo.findData(chosen)))
        self.course_combo.blockSignals(False)

    def scope(self) -> Scope:
        """(curso, todos). Mientras no haya cursos, la conversación es de todos."""
        course = None if self.all_courses_btn.isChecked() else self.course_combo.currentData()
        return course, course is None

    def course_name(self) -> str:
        return "Todos los cursos" if self.scope()[1] else self.course_combo.currentText()

    def _on_all_courses_toggled(self, checked: bool) -> None:
        self.course_combo.setEnabled(not checked)
        widgets.set_icon(self.all_courses_btn, "globe", "ON_ACCENT" if checked else "MUTED", 14)
        self._on_scope_changed()

    def _on_scope_changed(self) -> None:
        self._show_sources()
        self._show_conversation()

    # ── Fuentes ───────────────────────────────────────────────────
    def _show_sources(self) -> None:
        course, every = self.scope()
        rows = self.store.list_knowledge_sources(course, all_courses=every)
        self.sources.show_sources(self.store, rows, by_course=every)
        self._show_scope_summary()

    def _show_scope_summary(self) -> None:
        active = len(self.sources.active())
        self.composer.summary.setFullText(
            plural(active, "fuente marcada", "fuentes marcadas")
            if active
            else "Sin fuentes · conocimiento general"
        )

    def _read_source(self, source: dict) -> None:
        self.read_requested.emit(source["file_path"], {"source_id": source["id"]})

    def _remove_source(self, source: dict) -> None:
        knowledge.remove_source(self.store, source["id"], source["file_path"])
        self._show_sources()
        self._set_status(
            f"«{source_label(source['title'], source['source_type'])}» ya no se consulta. "
            "Para que vuelva: Añadir → Recuperar lo que quitaste."
        )

    def focus_on_path(self, path: str) -> None:
        """Deja marcada solo la fuente de ese archivo y abre su curso."""
        if self.generating():
            self._set_status("Cuando termine la respuesta podrás cambiar de clase.")
            return
        path = str(Path(path).resolve())
        source = self._source_of(path)
        if source is None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                knowledge.ingest_file(self.settings, path, store=self.store)
            except Exception as exc:  # noqa: BLE001 — cada formato falla a su manera
                self._set_status(f"No se pudo leer ese archivo: {redact(exc)}")
                return
            finally:
                QApplication.restoreOverrideCursor()
            source = self._source_of(path)
        if source is None:
            self._set_status("Ese archivo está vacío o no tiene texto que se pueda leer.")
            return
        self._reload_courses()
        self.all_courses_btn.setChecked(False)
        self.course_combo.setCurrentIndex(self.course_combo.findData(source["course_id"]))
        self._show_sources()
        self.sources.mark(lambda other: other["id"] == source["id"])
        title = source_label(source["title"], source["source_type"])
        self._set_status(f"El asistente responderá solo con «{title}».")
        self.composer.input.setFocus()

    def _source_of(self, path: str) -> dict | None:
        rows = self.store.list_knowledge_sources(all_courses=True)
        return next((row for row in rows if row["file_path"] == path), None)

    def _set_status(self, text: str) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))

    # ── Incorporar clases y materiales ────────────────────────────
    def _fill_add_menu(self) -> None:
        self.add_menu.clear()
        self.add_menu.addAction("Añadir archivos…", self._choose_files)
        self.add_menu.addAction("Volver a leer mis carpetas", self.sync)
        if removed := len(knowledge.removed_paths(self.store)):
            self.add_menu.addAction(f"Recuperar lo que quitaste ({removed})", self._restore_removed)
        self.add_menu.addSeparator()
        self.add_menu.addAction(
            "Abrir carpeta de materiales", lambda: files.open_folder(self.settings.materials_dir)
        )

    def _restore_removed(self) -> None:
        paths = [Path(path) for path in knowledge.removed_paths(self.store)]
        self.add_files(paths, course=("", ""))  # cada uno vuelve al curso que le toca

    def _indexing(self) -> bool:
        return any(w is not None and w.isRunning() for w in (self.sync_worker, self.files_worker))

    def sync(self, quiet: bool = False) -> None:
        """Lee lo que cambió en las carpetas. ``quiet`` solo avisa si hay algo nuevo."""
        if self._indexing():
            return
        if not quiet:
            self._set_status("Buscando transcripciones y materiales nuevos…")
        before = self.store.knowledge_stats()["sources"]
        self.sync_worker = SyncWorker(self.settings, self)
        self.sync_worker.done.connect(
            lambda classes, materials: self._on_synced(classes, materials, before, quiet)
        )
        self._start_indexing(self.sync_worker)

    def _on_synced(self, classes: int, materials: int, before: int, quiet: bool) -> None:
        added = self.store.knowledge_stats()["sources"] - before
        self._after_indexing()
        if not quiet:
            self._set_status(
                f"Todo al día: {plural(classes, 'clase', 'clases')} y "
                f"{plural(materials, 'material', 'materiales')} para consultar."
            )
        elif added > 0:
            self._set_status(f"El asistente sumó {plural(added, 'fuente nueva', 'fuentes nuevas')}.")
        elif self.status.text().startswith("Preparando"):
            self._set_status("")

    def _choose_files(self) -> None:
        kinds = " ".join(f"*{suffix}" for suffix in SUPPORTED_EXTENSIONS)
        folder = self.settings.materials_dir
        chosen, _ = QFileDialog.getOpenFileNames(
            self,
            "Añadir archivos al curso",
            str(folder if folder.is_dir() else Path.home()),
            f"Documentos y código ({kinds})",
        )
        self.add_files([Path(name) for name in chosen])

    def add_files(self, paths: list[Path], course: tuple[str, str] | None = None) -> None:
        """Incorpora estos archivos al curso abierto; se leen desde donde están."""
        if not paths:
            return
        if course is None:
            opened, every = self.scope()
            course = NO_COURSE if every else (opened, self.course_name())
        if self._indexing():
            self._waiting_files.append((paths, course))
            self._set_status("Los leo en cuanto termine de preparar tus fuentes…")
            return
        self._set_status(f"Leyendo {plural(len(paths), 'archivo', 'archivos')}…")
        self.files_worker = AddFilesWorker(self.settings, paths, course, self)
        self.files_worker.done.connect(self._on_files_added)
        self._start_indexing(self.files_worker)

    def _on_files_added(self, added: int, unread: list[str]) -> None:
        self._after_indexing()
        text = f"El asistente sumó {plural(added, 'archivo', 'archivos')}." if added else ""
        if unread:
            names = ", ".join(unread[:3]) + ("…" if len(unread) > 3 else "")
            text += f" No se encontró texto en: {names}."
        self._set_status(text.strip())

    def _start_indexing(self, worker: SyncWorker | AddFilesWorker) -> None:
        self._indexing_since = time.monotonic()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        worker.progress.connect(self._on_indexing_progress)
        worker.failed.connect(
            lambda error: self._set_status(f"No se pudieron leer tus archivos: {error}")
        )
        worker.finished.connect(self._on_indexing_finished)
        worker.start()

    def _on_indexing_finished(self) -> None:
        self.progress_bar.hide()
        if self._waiting_files:
            self.add_files(*self._waiting_files.pop(0))

    def _on_indexing_progress(self, current: int, total: int, _name: str) -> None:
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(current)
        # La primera lectura de un ciclo entero tarda minutos: avisa solo si se nota.
        if time.monotonic() - self._indexing_since > 2.5 and not self._waiting_files:
            self._set_status(f"Preparando tus fuentes para el asistente… {current} de {total}")

    def _after_indexing(self) -> None:
        if self.generating():
            return  # al volver a la página se actualiza
        self._reload_courses()
        self._show_sources()
        if not self.chat_view.messages():
            self._welcome()

    # ── Soltar documentos ─────────────────────────────────────────
    @staticmethod
    def _documents(event) -> list[Path]:
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        return [path for path in paths if path.suffix.lower() in SUPPORTED_EXTENSIONS]

    def dragEnterEvent(self, event) -> None:
        if self._documents(event):
            event.acceptProposedAction()
        else:
            event.ignore()  # un audio o video lo recibe la ventana

    def dropEvent(self, event) -> None:
        event.acceptProposedAction()
        self.add_files(self._documents(event))

    # ── Conversaciones ────────────────────────────────────────────
    def messages(self) -> list[dict]:
        return self.store.get_chat_messages(self._session_id) if self._session_id else []

    def _saved_sessions(self) -> list[dict]:
        return [row for row in self.store.list_chat_sessions(*self.scope()) if row["messages"]]

    def _show_conversation(self) -> None:
        """Abre la conversación elegida en este curso o, si no hay elección, la última."""
        saved = {row["id"]: row["first_question"] for row in self._saved_sessions()}
        chosen = self._session_choice.get(self.scope(), next(iter(saved), None))
        self._session_id = chosen if chosen in saved else None
        self._show_title(saved.get(self._session_id, ""))
        messages = self.messages()
        if not messages:
            self._welcome()
            return
        self.chat_view.clear()
        for message in messages:
            widget = self.chat_view.add_message(message["role"])
            if message["role"] == "user":
                widget.set_question(message["content"])
            else:
                # Las versiones anteriores guardaban también fuentes que la respuesta no citaba.
                cited = [c for c in message["citations"] if not c.get("implicit")]
                widget.set_answer(message["content"], cited, message["model_used"], message["meta"])
        self.chat_view.scroll_to_end()

    def _show_title(self, first_question: str) -> None:
        self.chat_title.setFullText(" ".join(first_question.split()) or "Nueva conversación")

    def _select_session(self, session_id: int | None) -> None:
        if not self.generating():
            self._session_choice[self.scope()] = session_id
            self._show_conversation()

    def _new_chat(self) -> None:
        self._select_session(None)
        self.composer.input.setFocus()

    def _delete_session(self) -> None:
        if self._session_id is None or self.generating():
            return
        answer = QMessageBox.question(
            self, "Eliminar conversación", "Se borrará esta conversación. ¿Continuar?"
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.store.delete_chat_session(self._session_id)
            self._session_choice.pop(self.scope(), None)
            self._show_conversation()

    def _show_sessions_menu(self) -> None:
        menu = QMenu(self)
        saved = self._saved_sessions()
        for session in saved[:20]:
            first = " ".join(session["first_question"].split())
            label = first[:52] + "…" if len(first) > 53 else first
            day = datetime.fromisoformat(session["updated_at"]).astimezone()
            action = menu.addAction(f"{label}   ·   {day:%d/%m/%Y}")
            action.setCheckable(True)
            action.setChecked(session["id"] == self._session_id)
            action.triggered.connect(lambda _=False, sid=session["id"]: self._select_session(sid))
        if not saved:
            menu.addAction("Aún no hay conversaciones guardadas en este curso").setEnabled(False)
        menu.addSeparator()
        menu.addAction("Nueva conversación", self._new_chat)
        menu.exec(self.sessions_btn.mapToGlobal(self.sessions_btn.rect().bottomLeft()))

    def _welcome(self) -> None:
        active = len(self.sources.active())
        where = "todos tus cursos" if self.scope()[1] else f"«{html.escape(self.course_name())}»"
        body = (
            f"Estás consultando {where} con {plural(active, 'fuente marcada', 'fuentes marcadas')}. "
            "Cada respuesta cita la frase de la que sale; un clic en la cita te la muestra en su "
            "fuente."
        )
        note = ("success", self.ai.notice) if self.ai.notice else None
        if not self.ai.ready():
            note = (
                "info",
                "Para preguntar necesitas tu clave gratuita de Gemini. Se obtiene en un minuto y no "
                "pide tarjeta.",
            )
            link = f'style="color:{style.LINK}; text-decoration:none; font-weight:600;"'
            body += (
                f'<br><br><a href="action:connect" {link}>Conectar mi clave</a> &nbsp;·&nbsp; '
                f'<a href="action:guide" {link}>Ver cómo se obtiene</a>'
            )
        self.chat_view.show_welcome(
            "¿Qué quieres repasar hoy?", body, list(SUGGESTIONS) if active else [], note
        )

    def _on_welcome_link(self, target: str) -> None:
        if target == "action:connect":
            self.settings_requested.emit("accounts")
        else:
            KeyGuideDialog(self).exec()

    # ── Preguntar ─────────────────────────────────────────────────
    def generating(self) -> bool:
        return any(w is not None and w.isRunning() for w in (self.ask_worker, self.deck_worker))

    def _set_busy(self, text: str) -> None:
        """Muestra qué se está haciendo; vacío, deja todo listo para otra pregunta."""
        busy = bool(text)
        self.busy_label.setText(text)
        self.busy_host.setVisible(busy)
        self.composer.set_busy(busy)
        for control in (
            *self.tool_btns.values(),
            self.saved_btn,
            self.all_courses_btn,
            self.sessions_btn,
            self.new_chat_btn,
            self.delete_btn,
        ):
            control.setEnabled(not busy)
        self.course_combo.setEnabled(not busy and not self.all_courses_btn.isChecked())

    def _send(self) -> None:
        if text := self.composer.text():
            self._ask(text, text)

    def run_tool(self, key: str, *_clicked) -> None:
        """Una herramienta de estudio con las fuentes marcadas. Lo que haya escrito en el cuadro es
        el tema en que se centra."""
        tool = study.TOOLS[key]
        if self.generating():
            return
        if not self.sources.active():
            QMessageBox.information(
                self, tool.label, "Marca en Fuentes al menos una clase o un material."
            )
            return
        topic = self.composer.text()
        if tool.kind == "markdown":
            self._ask(topic, f"{tool.label} · {topic}" if topic else tool.label, tool)
        else:
            self._make_deck(tool, topic)

    def _can_ask(self) -> bool:
        if self.generating() or self._countdown_timer.isActive():
            return False
        if not self.ai.ready():
            self.settings_requested.emit("accounts")
            return False
        self.banner.hide()
        return True

    def _ask(self, question: str, shown: str, tool: study.StudyTool | None = None) -> None:
        if not self._can_ask():
            return
        history = [{"role": m["role"], "content": m["content"]} for m in self.messages()[-8:]]
        self.composer.set_text("")
        asked = self.chat_view.add_message("user")
        asked.set_question(shown)
        reply = self.chat_view.add_message("assistant")
        reply.stream("")
        self.chat_view.scroll_to_end()
        self._question = _Question(
            question, shown, self.scope(), self.course_name(), self._session_id, asked, reply
        )
        self._set_busy("Leyendo tus fuentes…")
        ask = partial(
            self.ai.ask,
            question,
            self.sources.active(),
            history,
            tool=tool,
            grounding=self.settings.ai_grounding,
            model=self.settings.gemini_model,
        )
        self.ask_worker = AskWorker(ask, self)
        self.ask_worker.chunk_received.connect(self._on_chunk)
        self.ask_worker.reset.connect(self._on_reset)
        self.ask_worker.done.connect(self._on_answer)
        self.ask_worker.rate_limited.connect(self._on_rate_limited)
        self.ask_worker.failed.connect(self._on_failed)
        self.ask_worker.cancelled.connect(self._give_question_back)
        self.ask_worker.start()

    def _is_late(self) -> bool:
        """¿Este aviso es de una respuesta que ya se detuvo? Google tarda en cortar el envío."""
        return self._question is None or self.sender() is not self.ask_worker

    def _on_chunk(self, piece: str) -> None:
        if self._is_late():
            return
        if not self._question.text:
            self.busy_label.setText("Escribiendo la respuesta…")
        self._question.text += piece
        if not self._stream_timer.isActive():
            self._stream_timer.start()

    def _on_reset(self) -> None:
        if self._is_late():
            return
        self._question.text = ""
        self._question.reply.stream("")
        self.busy_label.setText("Cambiando de modelo…")

    def _paint_stream(self) -> None:
        if self._question:
            self._question.reply.stream(self._question.text)

    def _on_answer(self, answer: Answer) -> None:
        """Guarda la pregunta y su respuesta en la conversación donde se hizo."""
        question, self._question = self._question, None
        self._set_busy("")
        session = question.session
        if session is None:
            course, every = question.scope
            session = self.store.create_chat_session(course, every, question.course)
            self._show_title(question.shown)
        self._session_choice[question.scope] = self._session_id = session
        meta = {
            "mode": answer.mode,
            "scope": answer.scope,
            "grounding": answer.grounding,
            "fallback_from": answer.fallback_from,
            "input_tokens": answer.input_tokens,
            "output_tokens": answer.output_tokens,
            "stopped": answer.stopped,
        }
        self.store.append_chat_message(session, "user", question.shown)
        self.store.append_chat_message(
            session, "assistant", answer.text, answer.citations, answer.model, meta
        )
        question.reply.set_answer(answer.text, answer.citations, answer.model, meta)

    def _give_question_back(self) -> None:
        """Quita el mensaje a medias y deja la pregunta escrita para volver a enviarla."""
        self._set_busy("")
        question, self._question = self._question, None
        if question is None:
            return
        self.chat_view.remove_message(question.asked)
        self.chat_view.remove_message(question.reply)
        if not self.composer.text():
            self.composer.set_text(question.typed)
        if not self.chat_view.messages():
            self._welcome()

    def _stop_answer(self) -> None:
        for worker in (self.ask_worker, self.deck_worker):
            if worker is not None:
                worker.cancel()

    def _on_failed(self, error: str) -> None:
        self._give_question_back()
        self.banner.show_message(f"No se pudo completar la consulta: {error}", "error")

    # ── Límites de Google ─────────────────────────────────────────
    def _on_rate_limited(self, retry_after: int, _message: str) -> None:
        self._give_question_back()
        if retry_after >= DAILY_WAIT:
            self.banner.show_message(
                "Se agotó la cuota gratuita de hoy de los modelos disponibles. Google la renueva "
                "alrededor de las 3:00 de Lima. Mientras tanto puedes repasar tus tarjetas y "
                "simulacros guardados.",
                "warning",
            )
            return
        self.composer.send_btn.setEnabled(False)
        self._wait_seconds = max(5, retry_after)
        self._show_countdown()
        self._countdown_timer.start()

    def _tick_countdown(self) -> None:
        self._wait_seconds -= 1
        if self._wait_seconds > 0:
            self._show_countdown()
            return
        self._countdown_timer.stop()
        self.composer.send_btn.setEnabled(True)
        self.banner.show_message("Listo: ya puedes volver a preguntar.", "success")

    def _show_countdown(self) -> None:
        self.banner.show_message(
            "Google limita cuántas preguntas gratuitas haces por minuto. Podrás volver a preguntar "
            f"en {self._wait_seconds} s.",
            "warning",
        )

    # ── Tarjetas y simulacros ─────────────────────────────────────
    def _make_deck(self, tool: study.StudyTool, topic: str) -> None:
        sources = self.sources.active()
        setup = StudySetupDialog(tool, len(sources), topic, self)
        if setup.exec() != QDialog.DialogCode.Accepted or not self._can_ask():
            return
        count, focus = setup.values()
        self._set_busy(f"Preparando {tool.label.lower()} con tus fuentes…")
        make = partial(
            self.ai.make_deck,
            tool,
            sources,
            count=count,
            focus=focus,
            title=self.course_name() + (f" · {focus}" if focus else ""),
            model=self.settings.gemini_model,
        )
        self.deck_worker = DeckWorker(make, self)
        self.deck_worker.done.connect(self._on_deck_ready)
        self.deck_worker.rate_limited.connect(self._on_rate_limited)
        self.deck_worker.failed.connect(self._on_failed)
        self.deck_worker.cancelled.connect(lambda: self._set_busy(""))
        self.deck_worker.start()

    def _on_deck_ready(self, result: study.StudyResult) -> None:
        self._set_busy("")
        study.save_deck(self.store, result, self.scope()[0] or "")
        self._open_deck(result)

    def _open_deck(self, result: study.StudyResult) -> None:
        if result.kind == "flashcards":
            FlashcardsDialog(result, self).exec()
        else:
            QuizDialog(result, self.store, self).exec()

    def _show_saved_menu(self) -> None:
        menu = QMenu(self)
        decks = study.list_decks(self.store)[:15]
        labels = {}
        for deck in decks:
            kind = "Tarjetas" if deck["deck_type"] == "flashcards" else "Simulacro"
            day = datetime.fromtimestamp(deck["created"])
            scores = [a["score"] / a["total"] for a in deck.get("attempts", []) if a["total"]]
            best = f" · mejor {round(max(scores) * 20)}/20" if scores else ""
            labels[deck["id"]] = f"{kind} · {deck['title']} ({len(deck['items'])}) · {day:%d/%m}{best}"
            menu.addAction(
                labels[deck["id"]], lambda deck=deck: self._open_deck(study.result_from_deck(deck))
            )
        if decks:
            menu.addSeparator()
            delete = menu.addMenu("Borrar")
            for key, label in labels.items():
                delete.addAction(label, partial(self._delete_deck, key, label))
        else:
            menu.addAction("Aún no has generado tarjetas ni simulacros").setEnabled(False)
        menu.exec(self.saved_btn.mapToGlobal(self.saved_btn.rect().topLeft()))

    def _delete_deck(self, deck: str, label: str) -> None:
        answer = QMessageBox.question(
            self, "Borrar material guardado", f"Se borrará «{label}». ¿Continuar?"
        )
        if answer == QMessageBox.StandardButton.Yes:
            study.delete_deck(self.store, deck)

    # ── Citas y exportación ───────────────────────────────────────
    def _on_cite_clicked(self, message: MessageWidget, number: int) -> None:
        dialog = SourcePeekDialog(message.citations, number, self)
        dialog.open_reader.connect(self._open_citation)
        dialog.exec()

    def _open_citation(self, citation: dict) -> None:
        """Abre la fuente citada en el lector, en la frase que respalda la respuesta."""
        # Las versiones anteriores solo guardaban el comienzo del pasaje.
        quote = citation.get("quote") or " ".join(citation["snippet"].split()[:40])
        options = {"quote": quote, "source_id": citation["source_id"]}
        self.read_requested.emit(citation["path"], options)

    def _export_chat(self) -> None:
        messages = self.messages()
        if not messages:
            QMessageBox.information(self, "Conversación vacía", "Aún no hay nada que exportar.")
            return
        now = datetime.now()
        selected, _ = QFileDialog.getSaveFileName(
            self,
            "Exportar conversación",
            str(Path.home() / f"Zoom2TXT-Asistente-{now:%Y-%m-%d}.md"),
            "Markdown (*.md);;Texto plano (*.txt)",
        )
        if not selected:
            return
        lines = [f"# {self.course_name()}", f"Exportado el {now:%d/%m/%Y a las %H:%M}", ""]
        for message in messages:
            asked = message["role"] == "user"
            lines += ["## Pregunta" if asked else "## Respuesta", message["content"], ""]
            cited = [c for c in message["citations"] if not c.get("implicit")]
            if cited:
                lines += ["**Fuentes citadas**", *map(_citation_line, cited), ""]
        try:
            atomic_write(Path(selected), "\n".join(lines))
        except OSError as exc:
            QMessageBox.warning(self, "No se pudo exportar", str(exc))
            return
        self._set_status(f"Conversación guardada en {selected}")

    # ── Hilos ─────────────────────────────────────────────────────
    def _workers(self) -> list:
        workers = (
            self.sync_worker,
            self.files_worker,
            self.ask_worker,
            self.deck_worker,
            self.models_worker,
        )
        return [worker for worker in workers if worker is not None and worker.isRunning()]

    def busy(self) -> bool:
        return bool(self._workers())

    def stop(self) -> None:
        self._countdown_timer.stop()
        self._waiting_files.clear()
        for worker in self._workers():
            worker.cancel()


def _citation_line(citation: dict) -> str:
    where = ", ".join(filter(None, (citation["course_name"], citation["locator"])))
    quote = f": «{' '.join(citation['quote'].split())}»" if citation.get("quote") else ""
    return f"- [{citation['n']}] {citation['source_title']} ({where}){quote}"
