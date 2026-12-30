"""Asistente de estudio: conversa con tus clases y materiales.

Cada respuesta se ancla a las fuentes marcadas y cita con ``[n]`` el pasaje del
que sale cada afirmación; un clic en la cita muestra el texto original. Las
respuestas las escribe Gemini con la clave gratuita del propio estudiante; en la
PC solo se guarda y se busca el texto.
"""

from __future__ import annotations

import html
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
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
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import study
from zoom2txt.ai_models import AUTO_MODEL, model_label
from zoom2txt.config import Settings, load_gemini_api_key
from zoom2txt.documents import SUPPORTED_EXTENSIONS
from zoom2txt.gui import files, lucide, style, widgets
from zoom2txt.gui.chat import (
    SOURCE_BADGES,
    ChatInputEdit,
    ChatTranscript,
    MessageWidget,
    SourcePeekDialog,
)
from zoom2txt.gui.command_palette import fold
from zoom2txt.gui.gemini_key import KeyGuideDialog
from zoom2txt.gui.study_dialogs import FlashcardsDialog, QuizDialog, StudySetupDialog
from zoom2txt.gui.workers import (
    ModelRefreshWorker,
    RagIngestFilesWorker,
    RagQueryWorker,
    RagSyncWorker,
    StudyWorker,
)
from zoom2txt.library import NO_COURSE, friendly_title
from zoom2txt.rag_engine import (
    FULL_CONTEXT_WORDS,
    RAGEngine,
    RAGResponse,
    infer_source_week,
    ingest_file,
)
from zoom2txt.security import redact
from zoom2txt.storage import StateStore, atomic_write

TOOL_ORDER = ("resumen", "guia", "flashcards", "quiz", "conceptos", "fechas")
DAILY_WAIT = 1800  # con una espera de media hora o más se agotó la cuota del día
CITED_WORDS = 8  # del comienzo del pasaje: bastan para encontrarlo en la fuente


class AssistantView(QWidget):
    """Fuentes a la izquierda, conversación a la derecha y herramientas de estudio."""

    read_requested = Signal(str, str, str, object)  # (ruta, título, búsqueda, fuente)
    settings_requested = Signal(str)  # pestaña de Ajustes

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.store = StateStore(self.settings)
        self.engine = RAGEngine(self.settings, self.store)

        self.sync_worker: RagSyncWorker | None = None
        self.ingest_worker: RagIngestFilesWorker | None = None
        self.query_worker: RagQueryWorker | None = None
        self.study_worker: StudyWorker | None = None
        self.models_worker: ModelRefreshWorker | None = None
        self.demo_responder: Callable[[str, list[int]], RAGResponse] | None = None
        self.demo_study: Callable[[str, int], study.StudyResult] | None = None

        self._updating_tree = False
        self._auto_hidden = False  # las fuentes se ocultaron solas por falta de ancho
        self._compact: bool | None = None
        # La conversación abierta; None = una nueva, que se guarda con su primera respuesta.
        self._session_id: int | None = None
        self._session_choice: dict[tuple[str | None, bool], int | None] = {}
        self._asked_in: tuple[str | None, bool, str, int | None] | None = None
        self._ingest_started = 0.0
        self._countdown_remaining = 0
        self._pending_question = ""
        self._pending_user: MessageWidget | None = None
        self._pending_reply: MessageWidget | None = None
        self._stream_text = ""
        self._sources_cache: list[dict] = []

        self._countdown_timer = QTimer(self)
        self._countdown_timer.setInterval(1000)
        self._countdown_timer.timeout.connect(self._tick_countdown)
        self._stream_timer = QTimer(self)
        self._stream_timer.setInterval(70)
        self._stream_timer.setSingleShot(True)
        self._stream_timer.timeout.connect(self._paint_stream)

        self.setAcceptDrops(True)
        self._build_ui()

    # ── Construcción ──────────────────────────────────────────────
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        # Ámbito
        scope_card = QFrame()
        scope_card.setObjectName("card")
        scope_lay = QHBoxLayout(scope_card)
        scope_lay.setContentsMargins(12, 9, 12, 9)
        scope_lay.setSpacing(8)
        self.sources_toggle_btn = widgets.icon_button(
            "panel-left", "Mostrar u ocultar el panel de fuentes", "MUTED", 17, checkable=True
        )
        self.sources_toggle_btn.setChecked(True)
        self.sources_toggle_btn.toggled.connect(self._toggle_sources_panel)
        self.course_combo = QComboBox()
        self.course_combo.setAccessibleName("Curso para consultar en el Asistente IA")
        self.course_combo.setMinimumWidth(120)
        self.course_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.course_combo.currentIndexChanged.connect(self._on_scope_changed)
        self.all_courses_btn = QPushButton("Todos los cursos")
        self.all_courses_btn.setCheckable(True)
        self.all_courses_btn.setProperty("variant", "chip")
        self.all_courses_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.all_courses_btn.setToolTip(
            "Modo global: pregunta combinando las fuentes de todos tus cursos."
        )
        widgets.set_icon(self.all_courses_btn, "globe", "MUTED", 14)
        self.all_courses_btn.toggled.connect(self._on_all_courses_toggled)

        self.materials_menu_btn = widgets.button(
            "Añadir", "plus", "secondary", "Añade archivos o vuelve a leer tus carpetas."
        )
        self.materials_menu = QMenu(self)
        self.materials_menu.addAction("Añadir archivos…", self._choose_files)
        self.materials_menu.addAction("Volver a leer mis carpetas", self.sync_transcripts)
        self.materials_menu.addSeparator()
        self.materials_menu.addAction(
            "Abrir carpeta de materiales", lambda: files.open_folder(self.settings.materials_dir)
        )
        self.materials_menu_btn.setMenu(self.materials_menu)

        self.connect_btn = widgets.button(
            "Conectar IA", "key-round", "primary", "Agrega tu clave gratuita de Google AI Studio."
        )
        self.connect_btn.clicked.connect(lambda: self.settings_requested.emit("accounts"))
        self.preferences_btn = widgets.icon_button("settings", "Ajustes del asistente")
        self.preferences_btn.clicked.connect(lambda: self.settings_requested.emit("assistant"))

        scope_lay.addWidget(self.sources_toggle_btn)
        scope_lay.addWidget(self.course_combo, 1)
        scope_lay.addWidget(self.all_courses_btn)
        scope_lay.addWidget(self.materials_menu_btn)
        scope_lay.addWidget(self.connect_btn)
        scope_lay.addWidget(self.preferences_btn)
        outer.addWidget(scope_card)

        self.progress_bar = QProgressBar()
        self.progress_bar.setProperty("thin", "true")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.hide()
        outer.addWidget(self.progress_bar)
        self.scope_status = QLabel("")
        self.scope_status.setObjectName("faint")
        self.scope_status.setWordWrap(True)
        self.scope_status.hide()
        outer.addWidget(self.scope_status)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)

        # ── Fuentes ───────────────────────────────────────────────
        self.sources_card = QFrame()
        self.sources_card.setObjectName("card")
        self.sources_card.setMinimumWidth(240)
        self.sources_card.setMaximumWidth(400)
        sources_lay = QVBoxLayout(self.sources_card)
        sources_lay.setContentsMargins(12, 12, 12, 12)
        sources_lay.setSpacing(8)
        sources_header = QHBoxLayout()
        sources_title = QLabel("Fuentes")
        sources_title.setObjectName("h2")
        self.sources_count_lbl = widgets.chip("0 activas")
        sources_header.addWidget(sources_title)
        sources_header.addStretch()
        sources_header.addWidget(self.sources_count_lbl)
        sources_lay.addLayout(sources_header)

        self.week_filter_combo = QComboBox()
        self.week_filter_combo.setAccessibleName("Filtro rápido por semanas del ciclo")
        self.week_filter_combo.setToolTip(
            "Marca de golpe las semanas del parcial o del final. Las fuentes sin semana se conservan."
        )
        self.week_filter_combo.addItem("Todas las semanas", "all")
        self.week_filter_combo.addItem("Semanas 1–7 (Parcial)", "parcial")
        self.week_filter_combo.addItem("Semanas 8–16 (Final)", "final")
        self.week_filter_combo.currentIndexChanged.connect(self._on_week_filter_changed)
        sources_lay.addWidget(self.week_filter_combo)

        self.sources_search = widgets.SearchField("Filtrar fuentes…")
        self.sources_search.textChanged.connect(self._filter_sources_tree)
        sources_lay.addWidget(self.sources_search)

        sources_actions = QHBoxLayout()
        sources_actions.setSpacing(6)
        self.check_all_btn = widgets.button("Marcar todas", "square-check", "ghost")
        self.check_all_btn.clicked.connect(lambda: self._set_all_sources_checked(True))
        self.uncheck_all_btn = widgets.button("Ninguna", "square", "ghost")
        self.uncheck_all_btn.clicked.connect(lambda: self._set_all_sources_checked(False))
        sources_actions.addWidget(self.check_all_btn)
        sources_actions.addWidget(self.uncheck_all_btn)
        sources_actions.addStretch()
        sources_lay.addLayout(sources_actions)

        self.sources_tree = QTreeWidget()
        self.sources_tree.setHeaderHidden(True)
        self.sources_tree.setRootIsDecorated(True)
        self.sources_tree.setIndentation(14)
        self.sources_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.sources_tree.customContextMenuRequested.connect(self._source_context_menu)
        self.sources_tree.itemChanged.connect(self._on_source_item_changed)
        self.sources_tree.itemDoubleClicked.connect(lambda item, _c: self._open_source_item(item))
        sources_lay.addWidget(self.sources_tree, 1)

        self.sources_empty = QLabel(
            "Aún no hay fuentes en este curso. Tus transcripciones se añaden solas; usa "
            "«Añadir» para sumar PDF, diapositivas o Word."
        )
        self.sources_empty.setObjectName("faint")
        self.sources_empty.setWordWrap(True)
        self.sources_empty.hide()
        sources_lay.addWidget(self.sources_empty)

        self.context_meter = QLabel("")
        self.context_meter.setObjectName("faint")
        self.context_meter.setWordWrap(True)
        sources_lay.addWidget(self.context_meter)
        self.splitter.addWidget(self.sources_card)

        # ── Conversación ──────────────────────────────────────────
        chat_card = QFrame()
        chat_card.setObjectName("card")
        chat_lay = QVBoxLayout(chat_card)
        chat_lay.setContentsMargins(16, 12, 16, 14)
        chat_lay.setSpacing(8)

        chat_header = QHBoxLayout()
        chat_header.setSpacing(4)
        self.chat_title = widgets.ElidedLabel("Conversación")
        self.chat_title.setObjectName("h2")
        chat_header.addWidget(self.chat_title, 1)
        self.sessions_btn = widgets.icon_button("history", "Conversaciones anteriores")
        self.sessions_btn.clicked.connect(self._show_sessions_menu)
        self.new_chat_btn = widgets.icon_button("message-square-plus", "Nueva conversación")
        self.new_chat_btn.clicked.connect(self._new_chat)
        self.export_btn = widgets.icon_button("download", "Exportar conversación (Markdown o texto)")
        self.export_btn.clicked.connect(self._export_chat)
        self.clear_btn = widgets.icon_button("trash-2", "Eliminar esta conversación")
        self.clear_btn.clicked.connect(self._delete_session)
        for btn in (self.sessions_btn, self.new_chat_btn, self.export_btn, self.clear_btn):
            chat_header.addWidget(btn)
        chat_lay.addLayout(chat_header)
        chat_lay.addWidget(widgets.divider())

        self.chat_view = ChatTranscript()
        self.chat_view.cite_clicked.connect(self._on_cite_clicked)
        self.chat_view.suggestion_clicked.connect(self._trigger_quick_prompt)
        self.chat_view.link_clicked.connect(self._on_welcome_link)
        chat_lay.addWidget(self.chat_view, 1)

        self.rate_limit_banner = widgets.Banner("", "warning")
        self.rate_limit_banner.hide()
        chat_lay.addWidget(self.rate_limit_banner)

        busy_row = QHBoxLayout()
        busy_row.setSpacing(8)
        self.busy_spinner = widgets.Spinner(16)
        self.analyzing_label = QLabel("Analizando fuentes…")
        self.analyzing_label.setObjectName("accent")
        busy_row.addWidget(self.busy_spinner)
        busy_row.addWidget(self.analyzing_label, 1)
        self.busy_host = QWidget()
        self.busy_host.setLayout(busy_row)
        busy_row.setContentsMargins(0, 0, 0, 0)
        self.busy_host.hide()
        chat_lay.addWidget(self.busy_host)

        # Herramientas de estudio
        tools_host = QWidget()
        tools_flow = widgets.FlowLayout(tools_host, 6)
        self.quick_prompt_btns: list[QPushButton] = []
        for key in TOOL_ORDER:
            tool = study.TOOLS[key]
            chip = QPushButton(tool.label)
            chip.setProperty("variant", "chip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setToolTip(tool.hint)
            widgets.set_icon(chip, tool.icon, "MUTED", 14)
            chip.clicked.connect(lambda _=False, k=key: self.run_tool(k))
            tools_flow.addWidget(chip)
            self.quick_prompt_btns.append(chip)
        self.saved_btn = QPushButton("Guardados")
        self.saved_btn.setProperty("variant", "chip")
        self.saved_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.saved_btn.setToolTip("Tarjetas y simulacros que ya generaste; repetirlos no gasta cuota.")
        widgets.set_icon(self.saved_btn, "bookmark", "MUTED", 14)
        self.saved_btn.clicked.connect(self._show_saved_menu)
        tools_flow.addWidget(self.saved_btn)
        chat_lay.addWidget(tools_host)

        # Entrada
        self.composer = QFrame()
        self.composer.setObjectName("composerBox")
        composer_lay = QVBoxLayout(self.composer)
        composer_lay.setContentsMargins(12, 8, 8, 8)
        composer_lay.setSpacing(4)
        self.input_edit = ChatInputEdit(self._send_question)
        self.input_edit.installEventFilter(self)
        composer_lay.addWidget(self.input_edit)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.model_combo = QComboBox()
        self.model_combo.setAccessibleName("Modelo de Gemini")
        self.model_combo.setMinimumWidth(150)
        self.model_combo.setToolTip(
            "Automático elige el modelo según la tarea y la cuota disponible; también puedes fijar uno."
        )
        self._fill_models()
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.grounding_btn = QPushButton("Solo mis fuentes")
        self.grounding_btn.setCheckable(True)
        self.grounding_btn.setProperty("variant", "chip")
        self.grounding_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.grounding_btn.setChecked(self.settings.ai_grounding != "tutor")
        self.grounding_btn.setToolTip(
            "Activado: responde únicamente con lo que dicen tus fuentes.\n"
            "Desactivado: además puede complementar con conocimiento general, en un apartado aparte."
        )
        self._sync_grounding_label()
        self.grounding_btn.toggled.connect(self._on_grounding_toggled)
        self.sources_indicator_lbl = widgets.ElidedLabel("")
        self.sources_indicator_lbl.setObjectName("faint")
        self.stop_btn = widgets.button("Detener", "square", "secondary")
        self.stop_btn.clicked.connect(self._stop_generation)
        self.stop_btn.hide()
        self.send_btn = widgets.button("Preguntar", "arrow-up", "primary", "Enviar (Enter)")
        self.send_btn.clicked.connect(lambda: self._send_question())
        controls.addWidget(self.model_combo)
        controls.addWidget(self.grounding_btn)
        controls.addWidget(self.sources_indicator_lbl, 1)
        controls.addWidget(self.stop_btn)
        controls.addWidget(self.send_btn)
        composer_lay.addLayout(controls)
        chat_lay.addWidget(self.composer)

        self.splitter.addWidget(chat_card)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([290, 700])
        outer.addWidget(self.splitter, 1)
        style.on_theme_change(self._on_theme_changed)

    def eventFilter(self, watched, event) -> bool:
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):  # el cuadro para escribir
            self.composer.setProperty("focused", "true" if event.type() == QEvent.Type.FocusIn else "false")
            widgets.repolish(self.composer)
        return super().eventFilter(watched, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        narrow = self.width() < 720
        if narrow and self.sources_toggle_btn.isChecked() and not self._auto_hidden:
            self._auto_hidden = True
            self.sources_toggle_btn.setChecked(False)
        elif not narrow and self._auto_hidden:
            self._auto_hidden = False
            self.sources_toggle_btn.setChecked(True)
        if narrow != self._compact:
            # En ventanas angostas las etiquetas largas se acortan para no desbordar.
            self._compact = narrow
            self.all_courses_btn.setText("Todos" if narrow else "Todos los cursos")
            self.materials_menu_btn.setText("" if narrow else "Añadir")
            self.model_combo.setMinimumWidth(118 if narrow else 150)
            self._sync_grounding_label()

    def _toggle_sources_panel(self, visible: bool) -> None:
        self.sources_card.setVisible(visible)

    def _on_theme_changed(self) -> None:
        if not self.isVisible():
            return  # al volver a la pestaña, refresh() repinta todo con el tema vigente
        if not self.chat_view.messages():
            self._render_messages([])
        if not self.generating():
            self._reload_sources_tree()

    def _fill_models(self) -> None:
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_combo.addItem("Automático", AUTO_MODEL)
        self.model_combo.setItemData(
            0, "Elige el modelo según la tarea y salta los que agotaron su cuota.", Qt.ItemDataRole.ToolTipRole
        )
        for info in self.engine.router.available():
            self.model_combo.addItem(info.short, info.id)
            self.model_combo.setItemData(
                self.model_combo.count() - 1, f"{info.id}\n{info.blurb}", Qt.ItemDataRole.ToolTipRole
            )
        index = self.model_combo.findData(self.settings.gemini_model)
        self.model_combo.setCurrentIndex(max(0, index))
        self.model_combo.blockSignals(False)

    # ── Ciclo de vida y sincronización ────────────────────────────
    def refresh(self) -> None:
        """Muestra lo guardado y, en segundo plano, incorpora las clases y materiales nuevos."""
        self._fill_models()
        self.grounding_btn.setChecked(self.settings.ai_grounding != "tutor")
        self.connect_btn.setVisible(self.demo_responder is None and not load_gemini_api_key())
        if not self.generating():
            self._reload_courses()
            self._reload_sources_tree()
            self._reload_chat_history()
        self.sync_transcripts(silent_if_empty=True)
        self._maybe_refresh_models()

    def settings_changed(self) -> None:
        """Otra clave, otras preferencias u otra cuenta, que tiene sus propias fuentes."""
        store = StateStore(self.settings)
        if store.namespace != self.store.namespace:
            self.store, self.engine = store, RAGEngine(self.settings, store)
            self._session_choice.clear()
        if self.isVisible():
            self.refresh()

    def _maybe_refresh_models(self) -> None:
        """Pregunta a Google, una vez al día, qué modelos admite esta clave."""
        if self.demo_responder is not None or not load_gemini_api_key():
            return
        if self.models_worker and self.models_worker.isRunning():
            return
        if self.engine.router.discovery_is_fresh():
            return
        self.models_worker = ModelRefreshWorker(self.engine, self)
        self.models_worker.done.connect(lambda _models: self._fill_models())
        self.models_worker.start()

    def _reload_courses(self) -> None:
        from zoom2txt.workflow import WorkLedger

        ledger_courses = WorkLedger(self.settings, self.store).course_choices()
        rag_courses = self.store.list_rag_courses()

        merged: dict[str, str] = {}
        for c in ledger_courses:
            if c.get("id"):
                merged[str(c["id"])] = str(c.get("name") or c["id"])
        for c in rag_courses:
            if c.get("id"):
                cid = str(c["id"])
                cname = str(c.get("name") or cid)
                if cid not in merged or len(cname) > len(merged[cid]):
                    merged[cid] = cname

        prev_cid = self.course_combo.currentData()
        self.course_combo.blockSignals(True)
        try:
            self.course_combo.clear()
            if not merged:
                self.course_combo.addItem("Sin cursos indexados aún", None)
            else:
                for cid, cname in sorted(merged.items(), key=lambda x: x[1].casefold()):
                    self.course_combo.addItem(cname, cid)
            if prev_cid is not None:
                found_idx = self.course_combo.findData(prev_cid)
                if found_idx >= 0:
                    self.course_combo.setCurrentIndex(found_idx)
        finally:
            self.course_combo.blockSignals(False)

    def is_all_courses_mode(self) -> bool:
        return self.all_courses_btn.isChecked()

    def current_course_id(self) -> str | None:
        if self.is_all_courses_mode():
            return None
        data = self.course_combo.currentData()
        return str(data) if data else None

    def current_course_name(self) -> str:
        if self.is_all_courses_mode():
            return "Todos los cursos"
        return self.course_combo.currentText() or "Curso"

    def _scope(self) -> tuple[str | None, bool]:
        """(curso, todos). Mientras no haya cursos, la conversación es de todos."""
        course = self.current_course_id()
        return course, course is None

    def _on_all_courses_toggled(self, checked: bool) -> None:
        self.course_combo.setEnabled(not checked)
        widgets.set_icon(self.all_courses_btn, "globe", "ON_ACCENT" if checked else "MUTED", 14)
        self._reload_sources_tree()
        self._reload_chat_history()

    def _on_scope_changed(self) -> None:
        self._reload_sources_tree()
        self._reload_chat_history()

    # ── Árbol de fuentes ──────────────────────────────────────────
    def _reload_sources_tree(self) -> None:
        self._updating_tree = True
        try:
            self.sources_tree.clear()
            all_mode = self.is_all_courses_mode()
            cid = self.current_course_id()
            if not all_mode and not cid:
                self._sources_cache = []
                self._update_source_counts()
                return

            sources = self.store.list_knowledge_sources(
                course_id=cid, all_courses=all_mode, active_only=False
            )
            self._sources_cache = sources
            sources = sorted(
                sources,
                key=lambda s: (
                    0 if s["source_type"] == "transcript" else 1,
                    infer_source_week(s["title"]) or 99,
                    s["title"].casefold(),
                ),
            )

            def add(parent, src) -> None:
                icon_name, badge = SOURCE_BADGES.get(src["source_type"], ("file-text", "Fuente"))
                item = QTreeWidgetItem(
                    parent,
                    [friendly_title(src["title"], is_class=src["source_type"] == "transcript")],
                )
                item.setData(0, Qt.ItemDataRole.UserRole + 2, src["title"])
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsSelectable
                )
                item.setCheckState(
                    0, Qt.CheckState.Checked if src["is_active"] else Qt.CheckState.Unchecked
                )
                item.setData(0, Qt.ItemDataRole.UserRole, int(src["id"]))
                item.setData(0, Qt.ItemDataRole.UserRole + 1, src["file_path"])
                words = int(src.get("word_count") or 0)
                item.setToolTip(
                    0,
                    f"{src['title']}\n{badge} · {src['course_name']}\n"
                    + (f"{words:,} palabras\n".replace(",", " ") if words else "")
                    + src["file_path"],
                )
                item.setIcon(0, lucide.icon(icon_name, style.FAINT, 15))

            if all_mode:
                by_course: dict[str, list[dict]] = {}
                for src in sources:
                    by_course.setdefault(src["course_name"] or src["course_id"], []).append(src)
                for cname, course_sources in sorted(by_course.items(), key=lambda x: x[0].casefold()):
                    parent_item = QTreeWidgetItem(self.sources_tree, [cname])
                    parent_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    font = parent_item.font(0)
                    font.setBold(True)
                    parent_item.setFont(0, font)
                    for src in course_sources:
                        add(parent_item, src)
                    parent_item.setExpanded(True)
            else:
                for src in sources:
                    add(self.sources_tree, src)
            self._filter_sources_tree()
            self._update_source_counts()
        finally:
            self._updating_tree = False

    def _iter_source_items(self) -> list[QTreeWidgetItem]:
        items: list[QTreeWidgetItem] = []

        def _walk(node: QTreeWidgetItem) -> None:
            if node.data(0, Qt.ItemDataRole.UserRole) is not None:
                items.append(node)
            for i in range(node.childCount()):
                _walk(node.child(i))

        for i in range(self.sources_tree.topLevelItemCount()):
            _walk(self.sources_tree.topLevelItem(i))
        return items

    def get_active_source_ids(self) -> list[int]:
        ids: list[int] = []
        for item in self._iter_source_items():
            if item.checkState(0) == Qt.CheckState.Checked:
                sid = item.data(0, Qt.ItemDataRole.UserRole)
                if sid is not None:
                    ids.append(int(sid))
        return ids

    def _update_source_counts(self) -> None:
        all_items = self._iter_source_items()
        active_ids = {
            int(it.data(0, Qt.ItemDataRole.UserRole))
            for it in all_items
            if it.checkState(0) == Qt.CheckState.Checked
        }
        self.sources_count_lbl.setText(f"{len(active_ids)}/{len(all_items)} activas")
        widgets.set_tone(self.sources_count_lbl, "success" if active_ids else "")
        self.sources_empty.setVisible(not all_items)
        words = sum(int(s.get("word_count") or 0) for s in self._sources_cache if int(s["id"]) in active_ids)
        if not active_ids:
            self.sources_indicator_lbl.setFullText("Sin fuentes · conocimiento general")
            self.context_meter.setText(
                "Sin fuentes marcadas, el asistente responde con conocimiento general y lo avisa."
            )
        else:
            noun = "fuente" if len(active_ids) == 1 else "fuentes"
            self.sources_indicator_lbl.setFullText(f"{len(active_ids)} {noun} activas")
            amount = f"{words:,}".replace(",", " ")
            if words and words <= FULL_CONTEXT_WORDS["chat"]:
                self.context_meter.setText(
                    f"{amount} palabras: caben completas, el asistente leerá todo el texto."
                )
            elif words:
                self.context_meter.setText(
                    f"{amount} palabras: se buscarán los fragmentos más relevantes para cada pregunta. "
                    "Marca menos fuentes para que las lea completas."
                )
            else:
                self.context_meter.setText("")

    def _on_source_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating_tree:
            return
        sid = item.data(0, Qt.ItemDataRole.UserRole)
        if sid is None:
            return
        checked = item.checkState(0) == Qt.CheckState.Checked
        self.store.set_source_active(int(sid), checked)
        for src in self._sources_cache:
            if int(src["id"]) == int(sid):
                src["is_active"] = checked
        self._update_source_counts()

    def _apply_checks(self, decide: Callable[[QTreeWidgetItem], bool]) -> None:
        self._updating_tree = True
        try:
            states: dict[int, bool] = {}
            for item in self._iter_source_items():
                checked = bool(decide(item))
                item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                states[int(item.data(0, Qt.ItemDataRole.UserRole))] = checked
            self.store.set_sources_active(states)
            for src in self._sources_cache:
                if int(src["id"]) in states:
                    src["is_active"] = states[int(src["id"])]
        finally:
            self._updating_tree = False
        self._update_source_counts()

    def _set_all_sources_checked(self, checked: bool) -> None:
        self._apply_checks(lambda _item: checked)

    def _on_week_filter_changed(self) -> None:
        mode = self.week_filter_combo.currentData()

        def decide(item: QTreeWidgetItem) -> bool:
            if mode == "all":
                return True
            week = infer_source_week(
                str(item.data(0, Qt.ItemDataRole.UserRole + 2) or item.text(0))
            ) or infer_source_week(str(item.data(0, Qt.ItemDataRole.UserRole + 1) or ""))
            if mode == "parcial":
                return week is None or (1 <= week <= 7)
            return week is None or (8 <= week <= 20)

        self._apply_checks(decide)

    def _filter_sources_tree(self) -> None:
        query = fold(self.sources_search.text()).strip()
        for item in self._iter_source_items():
            haystack = fold(f"{item.text(0)} {item.data(0, Qt.ItemDataRole.UserRole + 2) or ''}")
            item.setHidden(bool(query) and query not in haystack)

    def _source_context_menu(self, position) -> None:
        item = self.sources_tree.itemAt(position)
        if item is None or item.data(0, Qt.ItemDataRole.UserRole) is None:
            return
        menu = QMenu(self)
        menu.addAction("Leer en Zoom2TXT", lambda: self._open_source_item(item))
        menu.addAction("Usar solo esta fuente", lambda: self._apply_checks(lambda it: it is item))
        menu.addSeparator()
        menu.addAction("Quitar del asistente (no borra el archivo)", lambda: self._remove_source(item))
        menu.exec(self.sources_tree.viewport().mapToGlobal(position))

    def _open_source_item(self, item: QTreeWidgetItem) -> None:
        sid = item.data(0, Qt.ItemDataRole.UserRole)
        if sid is None:
            return
        self.read_requested.emit(item.data(0, Qt.ItemDataRole.UserRole + 1), item.text(0), "", sid)

    def _remove_source(self, item: QTreeWidgetItem) -> None:
        sid = item.data(0, Qt.ItemDataRole.UserRole)
        if sid is None:
            return
        self.store.delete_knowledge_source(int(sid))
        self._reload_sources_tree()

    def focus_on_path(self, source_path: str) -> None:
        """Deja activa una sola fuente (la del archivo indicado) y abre su curso."""
        if self.generating():
            self._set_status("Cuando termine la respuesta podrás cambiar de clase.")
            return
        path = str(Path(source_path).resolve())
        source = self._source_of(path)
        if source is None:
            try:
                ingest_file(self.settings, Path(path), store=self.store)
            except Exception as exc:  # noqa: BLE001 — cada formato falla a su manera
                self._set_status(f"No se pudo leer ese archivo: {redact(exc)}")
                return
            source = self._source_of(path)
        if source is None:
            self._set_status("Ese archivo está vacío o no tiene texto que se pueda leer.")
            return
        self._reload_courses()
        self.all_courses_btn.setChecked(False)
        self.course_combo.setCurrentIndex(self.course_combo.findData(source["course_id"]))
        self._reload_sources_tree()
        self._apply_checks(lambda item: item.data(0, Qt.ItemDataRole.UserRole) == source["id"])
        title = friendly_title(source["title"], is_class=source["source_type"] == "transcript")
        self._set_status(f"El asistente responderá solo con «{title}».")
        self.input_edit.setFocus()

    def _source_of(self, path: str) -> dict | None:
        sources = self.store.list_knowledge_sources(all_courses=True)
        return next((source for source in sources if source["file_path"] == path), None)

    def _trigger_quick_prompt(self, prompt_text: str) -> None:
        self.input_edit.setPlainText(prompt_text)
        self._send_question()

    def _set_status(self, text: str) -> None:
        self.scope_status.setText(text)
        self.scope_status.setVisible(bool(text))

    # ── Incorporar clases y materiales ────────────────────────────
    def _indexing(self) -> bool:
        return any(w is not None and w.isRunning() for w in (self.sync_worker, self.ingest_worker))

    def sync_transcripts(self, silent_if_empty: bool = False) -> None:
        if self.demo_responder is not None or self._indexing():
            return
        if not silent_if_empty:
            self._set_status("Buscando transcripciones y materiales nuevos…")
        self.sync_worker = RagSyncWorker(self.settings, self)
        self.sync_worker.done.connect(lambda stats: self._on_sync_done(stats, silent_if_empty))
        self._start_indexing(self.sync_worker)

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

    def add_files(self, paths: list[Path]) -> None:
        """Incorpora estos archivos al curso abierto; se leen desde donde están."""
        if not paths or self._indexing():
            return
        course, name = self.current_course_id(), self.current_course_name()
        if course is None:
            course, name = NO_COURSE
        self._set_status(f"Leyendo {len(paths)} archivo(s) para «{name}»…")
        self.ingest_worker = RagIngestFilesWorker(
            self.settings, paths, course_id=course, course_name=name, parent=self
        )
        self.ingest_worker.done.connect(self._on_files_ingested)
        self._start_indexing(self.ingest_worker)

    def _start_indexing(self, worker: RagSyncWorker | RagIngestFilesWorker) -> None:
        self._ingest_started = time.monotonic()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        worker.progress.connect(self._on_ingest_progress)
        worker.failed.connect(
            lambda error: self._set_status(f"No se pudieron leer tus archivos: {error}")
        )
        worker.finished.connect(self.progress_bar.hide)
        worker.start()

    def _on_ingest_progress(self, current: int, total: int, _name: str) -> None:
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(current)
        # La primera lectura de un ciclo entero tarda minutos: avisa solo si se nota.
        if time.monotonic() - self._ingest_started > 2.5:
            self._set_status(f"Preparando tus fuentes para el asistente… {current} de {total}")

    def _on_sync_done(self, stats: dict, silent: bool) -> None:
        before = len(self._sources_cache)
        self._after_indexing()
        added = len(self._sources_cache) - before
        if not silent:
            self._set_status(
                f"Todo al día: {stats['transcripts_indexed']} transcripciones y "
                f"{stats['materials_indexed']} materiales listos."
            )
        elif added > 0:
            self._set_status(f"Se añadieron {added} fuentes nuevas.")
        elif self.scope_status.text().startswith("Preparando"):
            self._set_status("")

    def _on_files_ingested(self, ok: int, failed: int) -> None:
        self._after_indexing()
        problem = f" {failed} no tienen texto que se pueda leer." if failed else ""
        self._set_status(f"Se añadieron {ok} archivos.{problem}")

    def _after_indexing(self) -> None:
        if self.generating():
            return  # al volver a la página se actualiza
        self._reload_courses()
        self._reload_sources_tree()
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

    # ── Preferencias ──────────────────────────────────────────────
    def _on_model_changed(self) -> None:
        self.settings.gemini_model = self.model_combo.currentData()
        self.settings.save()

    def _sync_grounding_label(self) -> None:
        strict = self.grounding_btn.isChecked()
        self.grounding_btn.setText(
            ("Solo fuentes" if self._compact else "Solo mis fuentes")
            if strict
            else ("+ general" if self._compact else "Fuentes + general")
        )
        widgets.set_icon(self.grounding_btn, "shield-check", "ON_ACCENT" if strict else "MUTED", 14)

    def _on_grounding_toggled(self, strict: bool) -> None:
        self._sync_grounding_label()
        grounding = "strict" if strict else "tutor"
        if self.settings.ai_grounding != grounding:
            self.settings.ai_grounding = grounding
            self.settings.save()

    def _on_welcome_link(self, target: str) -> None:
        if target == "action:connect":
            self.settings_requested.emit("accounts")
        else:
            KeyGuideDialog(self).exec()

    # ── Conversaciones ────────────────────────────────────────────
    def _messages(self) -> list[dict]:
        return self.store.get_chat_messages(self._session_id) if self._session_id else []

    def _reload_chat_history(self) -> None:
        """Abre la conversación elegida en este curso o, si no hay elección, la última."""
        scope = self._scope()
        self.chat_title.setFullText(f"Conversación · {self.current_course_name()}")
        saved = [row["id"] for row in self.store.list_chat_sessions(*scope) if row["messages"]]
        chosen = self._session_choice.get(scope, saved[0] if saved else None)
        self._session_id = chosen if chosen in saved else None
        self._discard_pending()
        self._render_messages(self._messages())

    def _select_session(self, session_id: int | None) -> None:
        if not self.generating():
            self._session_choice[self._scope()] = session_id
            self._reload_chat_history()

    def _new_chat(self) -> None:
        self._select_session(None)
        self.input_edit.setFocus()

    def _delete_session(self) -> None:
        if self._session_id is None or self.generating():
            return
        answer = QMessageBox.question(
            self, "Eliminar conversación", "Se borrará esta conversación. ¿Continuar?"
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.store.delete_chat_session(self._session_id)
            self._session_choice.pop(self._scope(), None)
            self._reload_chat_history()

    def _show_sessions_menu(self) -> None:
        menu = QMenu(self)
        saved = [row for row in self.store.list_chat_sessions(*self._scope()) if row["messages"]]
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
        name = self.current_course_name()
        scope = "todos tus cursos" if self.is_all_courses_mode() else f"«{html.escape(name)}»"
        active = len(self.get_active_source_ids())
        note = None
        if self.demo_responder is not None:
            note = ("success", "Modo demostración: datos sintéticos, sin conexión ni clave.")
        elif not load_gemini_api_key():
            note = ("info", "Para preguntar necesitas tu clave gratuita de Gemini. Se obtiene en un "
                            "minuto y no pide tarjeta.")  # fmt: skip
        body = (
            f"Estás consultando {scope} con {active} "
            f"{'fuente activa' if active == 1 else 'fuentes activas'}. Cada respuesta cita el "
            "pasaje del que sale; un clic en la cita te muestra el texto original."
        )
        if note and note[0] == "info":
            link = f'style="color:{style.LINK}; text-decoration:none; font-weight:600;"'
            body += (
                f'<br><br><a href="action:connect" {link}>Conectar mi clave</a> &nbsp;·&nbsp; '
                f'<a href="action:guide" {link}>Ver cómo se obtiene</a>'
            )
        suggestions = [
            "¿Cuáles fueron las ideas principales?",
            "¿Qué recalcó el profesor para el examen?",
            "Explícame el tema más difícil con un ejemplo",
            "¿Qué tareas o fechas se mencionaron?",
        ]
        self.chat_view.show_welcome("¿Qué quieres repasar hoy?", body, suggestions if active else [], note)

    def _render_messages(self, messages: list[dict]) -> None:
        if not messages:
            self._welcome()
            return
        self.chat_view.clear()
        for message in messages:
            widget = self.chat_view.add_message(message["role"])
            if message["role"] == "user":
                widget.set_user_text(message["content"])
                continue
            citations = message["citations"]
            widget.set_markdown(message["content"], citations)
            widget.set_sources([c for c in citations if not c.get("implicit")])
            meta = message["meta"]
            widget.set_meta(
                model=message["model_used"], mode=meta.get("mode", ""), note=self._meta_note(meta)
            )
        self.chat_view.scroll_to_end()

    @staticmethod
    def _meta_note(meta: dict) -> str:
        if meta.get("stopped"):
            return "Detenida"
        if meta.get("fallback_from"):
            return f"{model_label(meta['fallback_from'])} no estaba disponible"
        return ""

    # ── Preguntar ─────────────────────────────────────────────────
    def generating(self) -> bool:
        return any(w is not None and w.isRunning() for w in (self.query_worker, self.study_worker))

    def _set_generating(self, active: bool, text: str = "") -> None:
        self.busy_host.setVisible(active)
        if text:
            self.analyzing_label.setText(text)
        self.send_btn.setVisible(not active)
        self.stop_btn.setVisible(active)
        self.stop_btn.setEnabled(True)
        self.input_edit.setReadOnly(active)
        for control in (
            *self.quick_prompt_btns,
            self.saved_btn,
            self.all_courses_btn,
            self.sessions_btn,
            self.new_chat_btn,
            self.clear_btn,
            self.model_combo,
        ):
            control.setEnabled(not active)
        self.course_combo.setEnabled(not active and not self.is_all_courses_mode())

    def _send_question(self, instruction: str = "", task: str = "chat", label: str = "") -> None:
        question = self.input_edit.toPlainText().strip()
        if not question or self.generating() or self._countdown_timer.isActive():
            return
        course, every = self._scope()
        active_ids = self.get_active_source_ids()
        if self.demo_responder is None and not load_gemini_api_key():
            self.settings_requested.emit("accounts")
            return
        self.input_edit.clear()
        self._pending_question = question
        self._asked_in = (course, every, self.current_course_name(), self._session_id)
        if self.demo_responder is not None:
            self._on_query_done(question, self.demo_responder(question, active_ids))
            return

        self.rate_limit_banner.hide()
        history = [{"role": m["role"], "content": m["content"]} for m in self._messages()[-8:]]
        shown = label or question
        self._pending_user = self.chat_view.add_message("user")
        self._pending_user.set_user_text(shown)
        self._pending_reply = self.chat_view.add_message("assistant")
        self._pending_reply.set_markdown("", [], streaming=True)
        self._stream_text = ""
        self.chat_view.scroll_to_end()
        self._set_generating(True, "Leyendo tus fuentes…")
        self.query_worker = RagQueryWorker(
            engine=self.engine,
            question=question,
            course_id=course,
            all_courses=every,
            active_source_ids=active_ids,
            preferred_model=self.model_combo.currentData(),
            stream=True,
            parent=self,
            history=history,
            grounding="strict" if self.grounding_btn.isChecked() else "tutor",
            task=task,
            instruction=instruction,
        )
        self.query_worker.chunk_received.connect(self._on_chunk)
        self.query_worker.reset.connect(self._on_stream_reset)
        self.query_worker.done.connect(lambda resp: self._on_query_done(shown, resp))
        self.query_worker.rate_limited.connect(self._on_rate_limited)
        self.query_worker.failed.connect(self._on_query_failed)
        self.query_worker.cancelled.connect(lambda: self._on_query_cancelled(shown))
        self.query_worker.start()

    def run_tool(self, key: str) -> None:
        """Lanza una herramienta de estudio sobre las fuentes marcadas."""
        tool = study.TOOLS[key]
        if self.generating():
            return
        if tool.kind == "markdown":
            self.input_edit.setPlainText(tool.label + " de las fuentes seleccionadas")
            self._send_question(instruction=tool.prompt, task="deep", label=tool.label)
            return
        active_ids = self.get_active_source_ids()
        if not active_ids:
            QMessageBox.information(
                self,
                tool.label,
                "Marca al menos una clase o material en Fuentes para generar "
                + tool.label.lower() + ".",
            )  # fmt: skip
            return
        setup = StudySetupDialog(tool, len(active_ids), self)
        if setup.exec() != QDialog.DialogCode.Accepted:
            return
        count, focus = setup.values()
        title = self.current_course_name() + (f" · {focus}" if focus else "")
        if self.demo_study is not None:
            self._on_study_done(self.demo_study(key, count))
            return
        if not load_gemini_api_key():
            self.settings_requested.emit("accounts")
            return
        self.rate_limit_banner.hide()
        self._set_generating(True, f"Preparando {tool.label.lower()} con tus fuentes…")
        course, every = self._scope()
        self.study_worker = StudyWorker(
            self.engine,
            key,
            self,
            course_id=course,
            all_courses=every,
            active_source_ids=active_ids,
            preferred_model=self.model_combo.currentData(),
            count=count,
            focus=focus,
            title=title,
        )
        self.study_worker.done.connect(self._on_study_done)
        self.study_worker.rate_limited.connect(self._on_rate_limited)
        self.study_worker.failed.connect(self._on_query_failed)
        self.study_worker.cancelled.connect(lambda: self._set_generating(False))
        self.study_worker.start()

    def _on_study_done(self, result: study.StudyResult) -> None:
        self._set_generating(False)
        study.save_deck(self.store, result, self.current_course_id() or "")
        self._open_deck(result)

    def _open_deck(self, result: study.StudyResult) -> None:
        if result.kind == "flashcards":
            FlashcardsDialog(result, self).exec()
        else:
            QuizDialog(result, self.store, self).exec()

    def _show_saved_menu(self) -> None:
        menu = QMenu(self)
        decks = study.list_decks(self.store)[:15]
        for deck in decks:
            kind = "Tarjetas" if deck["deck_type"] == "flashcards" else "Simulacro"
            day = datetime.fromtimestamp(deck["created"])
            scores = [a["score"] / a["total"] for a in deck.get("attempts", []) if a["total"]]
            best = f" · mejor {round(max(scores) * 20)}/20" if scores else ""
            action = menu.addAction(
                f"{kind} · {deck['title']} ({len(deck['items'])}) · {day:%d/%m}{best}"
            )
            action.triggered.connect(
                lambda _=False, deck=deck: self._open_deck(study.result_from_deck(deck))
            )
        if not decks:
            menu.addAction("Aún no has generado tarjetas ni simulacros").setEnabled(False)
        menu.exec(self.saved_btn.mapToGlobal(self.saved_btn.rect().topLeft()))

    # ── Respuesta ─────────────────────────────────────────────────
    def _on_chunk(self, piece: str) -> None:
        if not self._stream_text:
            self.analyzing_label.setText("Escribiendo la respuesta…")
        self._stream_text += piece
        if not self._stream_timer.isActive():
            self._stream_timer.start()

    def _on_stream_reset(self) -> None:
        self._stream_text = ""
        self.analyzing_label.setText("Cambiando de modelo…")
        self._pending_reply.set_markdown("", [], streaming=True)

    def _paint_stream(self) -> None:
        if self._pending_reply is not None and self._stream_text:
            self._pending_reply.set_markdown(self._stream_text, [], streaming=True)

    def _discard_pending(self) -> None:
        self._stream_timer.stop()
        self.chat_view.remove_message(self._pending_user)
        self.chat_view.remove_message(self._pending_reply)
        self._pending_user = None
        self._pending_reply = None
        self._stream_text = ""

    def _give_question_back(self) -> None:
        """Quita el mensaje a medias y deja la pregunta escrita para volver a enviarla."""
        self._set_generating(False)
        self._discard_pending()
        if self._pending_question and not self.input_edit.toPlainText().strip():
            self.input_edit.setPlainText(self._pending_question)
        self._pending_question = ""

    def _on_query_done(self, question: str, resp: RAGResponse, stopped: bool = False) -> None:
        """Guarda la pregunta y su respuesta en la conversación donde se hizo."""
        self._stream_timer.stop()
        self._set_generating(False)
        course, every, name, session = self._asked_in
        if session is None:
            session = self.store.create_chat_session(course, every, name)
        self._session_choice[course, every] = self._session_id = session
        meta = {
            "mode": resp.mode,
            "grounding": resp.grounding,
            "fallback_from": resp.fallback_from,
            "input_tokens": resp.input_tokens,
            "output_tokens": resp.output_tokens,
        }
        if stopped:
            meta["stopped"] = True
        self.store.append_chat_message(session, "user", question)
        self.store.append_chat_message(
            session,
            "assistant",
            resp.answer,
            citations=resp.citations,
            model_used=resp.model_used,
            meta=meta,
        )
        self._pending_question = ""
        reply, self._pending_reply, self._pending_user = self._pending_reply, None, None
        if reply is None:
            self._render_messages(self._messages())
            return
        self._stream_text = ""
        reply.set_markdown(resp.answer, resp.citations)
        reply.set_sources([c for c in resp.citations if not c.get("implicit")])
        tokens = resp.input_tokens + resp.output_tokens
        reply.set_meta(
            model=resp.model_used,
            mode=resp.mode,
            note=self._meta_note(meta),
            usage=f"{tokens:,} tokens".replace(",", " ") if tokens else "",
        )

    def _stop_generation(self) -> None:
        self.stop_btn.setEnabled(False)
        for worker in (self.query_worker, self.study_worker):
            if worker is not None and worker.isRunning():
                worker.cancel()

    def _on_query_cancelled(self, question: str) -> None:
        partial = self._stream_text.strip()
        if partial:
            response = RAGResponse(answer=partial, citations=[], chunks=[], model_used="", mode="")
            self._on_query_done(question, response, stopped=True)
        else:
            self._give_question_back()

    def _on_query_failed(self, error: str) -> None:
        self._give_question_back()
        self.rate_limit_banner.show_message(f"No se pudo completar la consulta: {error}", "error")

    # ── Límites de Google ─────────────────────────────────────────
    def _on_rate_limited(self, retry_after: int, _message: str) -> None:
        self._give_question_back()
        if retry_after >= DAILY_WAIT:
            self.rate_limit_banner.show_message(
                "Se agotó la cuota gratuita de hoy de los modelos disponibles. Google la renueva "
                "alrededor de las 3:00 de Lima. Tu pregunta sigue escrita; mientras tanto puedes "
                "repasar tus tarjetas y simulacros guardados.",
                "warning",
            )
            return
        self.send_btn.setEnabled(False)
        self._countdown_remaining = max(5, retry_after)
        self._show_countdown()
        self._countdown_timer.start()

    def _tick_countdown(self) -> None:
        self._countdown_remaining -= 1
        if self._countdown_remaining > 0:
            self._show_countdown()
            return
        self._countdown_timer.stop()
        self.send_btn.setEnabled(True)
        self.rate_limit_banner.show_message(
            "Listo: ya puedes pulsar «Preguntar». Tu pregunta sigue escrita.", "success"
        )

    def _show_countdown(self) -> None:
        self.rate_limit_banner.show_message(
            "Google limita cuántas preguntas gratuitas haces por minuto. Podrás enviar esta en "
            f"{self._countdown_remaining} s; sigue escrita.",
            "warning",
        )

    # ── Citas y exportación ───────────────────────────────────────
    def _on_cite_clicked(self, message: MessageWidget, number: int) -> None:
        citation = message.citation(number)
        if citation is not None:
            dialog = SourcePeekDialog(citation, self)
            dialog.open_reader.connect(self._open_citation)
            dialog.exec()

    def _open_citation(self, citation: dict) -> None:
        """Abre la fuente citada en el lector, en el lugar donde empieza el pasaje."""
        start = "" if citation.get("whole") else citation.get("snippet", "")
        self.read_requested.emit(
            citation["path"],
            citation["source_title"],
            " ".join(start.split()[:CITED_WORDS]),
            citation["source_id"],
        )

    def _export_chat(self) -> None:
        messages = self._messages()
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
        lines = [f"# {self.current_course_name()}", f"Exportado el {now:%d/%m/%Y a las %H:%M}", ""]
        for message in messages:
            asked = message["role"] == "user"
            lines += ["## Pregunta" if asked else "## Respuesta", message["content"], ""]
            numbered = [c for c in message["citations"] if c.get("n")]
            if numbered:
                lines.append("**Fuentes citadas**")
                for c in numbered:
                    where = ", ".join(filter(None, (c["course_name"], c["locator"])))
                    lines.append(f"- [{c['n']}] {c['source_title']} ({where})")
                lines.append("")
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
            self.ingest_worker,
            self.query_worker,
            self.study_worker,
            self.models_worker,
        )
        return [worker for worker in workers if worker is not None and worker.isRunning()]

    def busy(self) -> bool:
        return bool(self._workers())

    def stop(self) -> None:
        self._countdown_timer.stop()
        for worker in self._workers():
            worker.cancel()
