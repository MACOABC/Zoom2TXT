"""Ventana principal: la navegación, la cola y las órdenes que comparten las páginas."""

from __future__ import annotations

import math
import time
from contextlib import suppress
from pathlib import Path

from PySide6.QtCore import QByteArray, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from zoom2txt import __version__, logs
from zoom2txt.assistant import Assistant
from zoom2txt.config import Settings, credentials_status
from zoom2txt.core.pipeline import copies_pending, local_completion_ready
from zoom2txt.gui import files, style, widgets
from zoom2txt.gui.activity_dock import ActivityDock, summarize
from zoom2txt.gui.assistant_view import AssistantView
from zoom2txt.gui.backlog_view import BacklogView
from zoom2txt.gui.blackboard_login import connect_blackboard
from zoom2txt.gui.chat import source_label
from zoom2txt.gui.classes_view import ClassesView
from zoom2txt.gui.command_palette import CommandPalette
from zoom2txt.gui.health_view import HealthView
from zoom2txt.gui.history_dialog import HistoryDialog
from zoom2txt.gui.home_view import HomeView
from zoom2txt.gui.icon import make_app_icon
from zoom2txt.gui.library_view import LibraryView
from zoom2txt.gui.manual_view import ManualView, media_files
from zoom2txt.gui.material_view import MaterialView
from zoom2txt.gui.page_stack import PageStack
from zoom2txt.gui.queue_controller import QueueController
from zoom2txt.gui.reader_dialog import ReaderDialog
from zoom2txt.gui.settings_dialog import SettingsDialog
from zoom2txt.gui.workers import MaintenanceWorker
from zoom2txt.health import pipeline_blockers
from zoom2txt.library import friendly_title, relink_transcripts
from zoom2txt.search import find_text
from zoom2txt.storage import StateStore
from zoom2txt.work_items import missing_setup, setup_notice
from zoom2txt.workflow import WorkLedger

PAGE_CLASSES, PAGE_MANUAL, PAGE_MATERIAL, PAGE_LIBRARY = 0, 1, 2, 3
PAGE_WEEKS, PAGE_HEALTH, PAGE_ASSISTANT, PAGE_HOME = 4, 5, 6, 7

# (icono, etiqueta, título, subtítulo) por índice de página.
PAGES = (
    ("scan-search", "Clases", "Tus clases",
     "Marca las que quieras y la app las descarga, las transcribe y guarda el texto."),
    ("pen-line", "Manual", "Archivos y enlaces",
     "Transcribe un audio o video tuyo, o una grabación de Zoom con su enlace."),
    ("folder-down", "Material", "Material de cursos",
     "Los archivos que tus profesores publicaron en Blackboard."),
    ("library", "Biblioteca", "Tu biblioteca",
     "Tus transcripciones: búscalas, léelas y llévalas al asistente."),
    ("calendar-clock", "Semanas", "Revisión por semana",
     "Compara lo publicado con tu horario para notar si falta alguna grabación."),
    ("activity", "Estado", "Estado de la app",
     "Comprueba que todo esté listo y guarda un informe si necesitas ayuda."),
    ("sparkles", "Asistente IA", "Asistente de estudio",
     "Pregunta sobre tus clases y materiales; cada respuesta cita su fuente."),
    ("layout-dashboard", "Inicio", "Inicio",
     "Tu ciclo de un vistazo: qué falta, qué sigue y cómo va cada semana."),
)  # fmt: skip

NAV_GROUPS = (
    ("", (PAGE_HOME,)),
    ("TRANSCRIBIR", (PAGE_CLASSES, PAGE_MANUAL, PAGE_MATERIAL)),
    ("ESTUDIAR", (PAGE_LIBRARY, PAGE_ASSISTANT)),
    ("REVISAR", (PAGE_WEEKS, PAGE_HEALTH)),
)
NAV_ORDER = tuple(page for _, pages in NAV_GROUPS for page in pages)
WORK_PAGES = (PAGE_CLASSES, PAGE_MANUAL, PAGE_MATERIAL)  # con la barra de avance siempre a la vista
COMPACT_WIDTH = 1120
SHORT_HEIGHT = 700  # una laptop Full HD de 14 pulgadas, con el texto al 150 %, deja unos 640
COPY_RETRY_MINUTES = (5, 15, 30, 60)  # el último valor se repite
CLOSE_SECONDS = 25  # lo que se espera al cerrar a que cada hilo suelte sus archivos


class MainWindow(QMainWindow):
    closed = Signal()  # todo se detuvo: la aplicación puede terminar

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self._closing = False
        self._close_deadline = 0.0
        self._reconnected_at = -math.inf  # el reloj cuenta desde que se encendió el equipo
        self._shape: tuple[bool, bool] | None = None  # si es angosta y si es baja
        self._notes: dict[str, str] = {}
        self._palette: CommandPalette | None = None
        self._maintenance: MaintenanceWorker | None = None
        self._copy_attempt = 0
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.timeout.connect(self.retry_copies)
        self.setWindowTitle("Zoom2TXT Gemini")
        self.setWindowIcon(make_app_icon())
        self.setMinimumSize(880, 540)
        self.resize(1240, 820)
        self.setAcceptDrops(True)
        self.queue = self._make_queue()
        self._build_ui()
        self.toasts = widgets.ToastHost(self)
        self.toasts.floor = self.dock
        self._setup_tray()
        self._setup_shortcuts()
        self.queue.changed.connect(self._on_queue_changed)
        self.queue.class_ready.connect(self._on_class_ready)
        self.queue.finished.connect(self._on_queue_finished)
        self.queue.login_needed.connect(self._reconnect)
        self.navigate(self._initial_page())
        QTimer.singleShot(0, self._on_open)

    # ── Piezas que la demostración reemplaza ──────────────────────
    assistant_class: type[Assistant] = Assistant

    def _make_queue(self) -> QueueController:
        return QueueController(self.settings, self)

    def _make_classes(self) -> ClassesView:
        return ClassesView(self.settings, self.queue)

    def _initial_page(self) -> int:
        return PAGE_HOME

    def _on_open(self) -> None:
        self.queue.restore()
        self.refresh_inventory()
        self._copy_timer.start(5_000)
        if self.settings.scan_on_start and "blackboard" not in credentials_status(self.settings):
            self.classes.scan(transcribe=self.settings.transcribe_on_start)

    # ── Construcción ──────────────────────────────────────────────
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        shell = QHBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        shell.addWidget(self._build_sidebar())
        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        shell.addLayout(main, 1)
        main.addWidget(self._build_topbar())
        main.addWidget(self._build_pages(), 1)
        self.dock = ActivityDock(self.queue, self.settings.dock_expanded, root)
        self.dock.read_requested.connect(self.open_reader)
        self.dock.folder_requested.connect(lambda: files.open_folder(self.settings.transcripts_dir))
        self.dock.continue_requested.connect(self.start_items)
        self.dock.details_toggled.connect(self._remember_dock)
        main.addWidget(self.dock)
        self.classes.log.connect(self.dock.log)
        self.material.log.connect(self.dock.log)

    def _build_sidebar(self) -> QWidget:
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(232)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(14, 18, 14, 14)
        side.setSpacing(2)
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(6, 0, 0, 0)
        brand_row.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(make_app_icon().pixmap(30, 30))
        logo.setFixedSize(30, 30)
        brand_col = QVBoxLayout()
        brand_col.setSpacing(0)
        brand = QLabel("Zoom2TXT")
        brand.setObjectName("brand")
        tagline = QLabel("Edición Gemini")
        tagline.setObjectName("faint")
        brand_col.addWidget(brand)
        brand_col.addWidget(tagline)
        brand_row.addWidget(logo)
        brand_row.addLayout(brand_col, 1)
        side.addLayout(brand_row)
        side.addSpacing(16)

        self._nav_group = QButtonGroup(self)
        self.nav: dict[int, widgets.NavButton] = {}
        for title, pages in NAV_GROUPS:
            if title:
                side.addSpacing(10)
                eyebrow = QLabel(title)
                eyebrow.setObjectName("eyebrow")
                eyebrow.setContentsMargins(10, 0, 0, 2)
                side.addWidget(eyebrow)
            for page in pages:
                nav = widgets.NavButton(PAGES[page][0], PAGES[page][1])
                nav.clicked.connect(lambda _=False, page=page: self.navigate(page))
                self._nav_group.addButton(nav)
                side.addWidget(nav)
                self.nav[page] = nav
        self.history_btn = widgets.NavButton("history", "Historial")
        self.history_btn.setCheckable(False)
        self.history_btn.setToolTip("Todos los trabajos y las clases omitidas")
        self.history_btn.clicked.connect(self.open_history)
        side.addWidget(self.history_btn)
        side.addStretch()

        footer = QHBoxLayout()
        footer.setSpacing(4)
        self.settings_btn = widgets.NavButton("settings", "Ajustes")
        self.settings_btn.setCheckable(False)
        self.settings_btn.setToolTip("Ajustes (Ctrl+,)")
        self.settings_btn.clicked.connect(lambda: self.open_settings())
        self.theme_btn = widgets.icon_button("sun", "Cambiar modo claro / oscuro", "MUTED", 17)
        self.theme_btn.clicked.connect(self.toggle_theme)
        self._show_theme_icon()
        footer.addWidget(self.settings_btn, 1)
        footer.addWidget(self.theme_btn)
        side.addLayout(footer)
        version = QLabel(f"Versión {__version__}")
        version.setObjectName("faint")
        version.setContentsMargins(10, 4, 0, 0)
        side.addWidget(version)
        return sidebar

    def _build_topbar(self) -> QWidget:
        topbar = QWidget()
        topbar.setObjectName("topbar")
        self._topbar_layout = QHBoxLayout(topbar)
        self._topbar_layout.setSpacing(16)
        heading = QVBoxLayout()
        heading.setSpacing(2)
        self.page_title = QLabel()
        self.page_title.setObjectName("h1")
        self.page_subtitle = QLabel()
        self.page_subtitle.setObjectName("muted")
        self.page_subtitle.setWordWrap(True)
        heading.addWidget(self.page_title)
        heading.addWidget(self.page_subtitle)
        self.palette_btn = widgets.button(
            "Buscar o ir a…", "search", "secondary", "Acciones, páginas y texto de tus clases (Ctrl+K)"
        )
        self.palette_btn.setStyleSheet("text-align: left; padding-left: 12px;")
        self.palette_btn.clicked.connect(self.open_palette)
        hint = QLabel("Ctrl K")
        hint.setObjectName("kbd")
        self._topbar_layout.addLayout(heading, 1)
        self._topbar_layout.addWidget(self.palette_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._topbar_layout.addWidget(hint, 0, Qt.AlignmentFlag.AlignVCenter)
        return topbar

    def _build_pages(self) -> QWidget:
        self.classes = self._make_classes()
        self.classes.start_requested.connect(self.start_items)
        self.classes.inventory_changed.connect(self._on_inventory_changed)
        self.classes.account_needed.connect(lambda: self._ask_account(self.classes))
        self.classes.busy_changed.connect(lambda text: self._set_note("classes", text))
        self.manual = ManualView(self.settings, self.start_items)
        self.material = MaterialView(self.settings)
        self.material.folder_requested.connect(lambda: files.open_folder(self.settings.materials_dir))
        self.material.account_needed.connect(lambda: self._ask_account(self.material))
        self.material.busy_changed.connect(lambda text: self._set_note("material", text))
        self.material.notify.connect(self.notify)
        self.library = LibraryView(self.settings, self.assistant_class)
        self.library.ask_requested.connect(self.ask_about)
        self.library.read_requested.connect(self.open_reader)
        self.weeks = BacklogView(self.settings)
        self.weeks.scan_requested.connect(self.scan_classes)
        self.weeks.changed.connect(self.refresh_inventory)
        self.health = HealthView(self.settings)
        self.health.settings_requested.connect(self.open_settings)
        self.assistant = AssistantView(self.settings, self.assistant_class)
        self.assistant.settings_requested.connect(self.open_settings)
        self.assistant.read_requested.connect(self.open_reader)
        self.home = HomeView(self.settings, self.queue)
        self.home.scan_requested.connect(self.scan_classes)
        self.home.navigate_requested.connect(self.navigate)
        self.home.continue_requested.connect(self.start_items)
        self.home.setup_requested.connect(self.open_settings)
        self.home.read_requested.connect(self.open_reader)

        self.stack = PageStack()
        for page in (self.classes, self.manual, self.material, self.library,
                     self.weeks, self.health, self.assistant, self.home):  # fmt: skip
            self.stack.add(page)
        content = QWidget()
        content.setObjectName("pageHost")
        self._page_layout = QVBoxLayout(content)
        self._page_layout.addWidget(self.stack)
        scroll = QScrollArea()
        scroll.setObjectName("pageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        return scroll

    def _setup_tray(self) -> None:
        """Junto al reloj: avisa cuando termina una clase y mantiene la cola con la ventana cerrada."""
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip("Zoom2TXT Gemini")
        menu = QMenu(self)
        menu.addAction("Abrir Zoom2TXT", self.show_window)
        self._tray_queue = menu.addAction("Pausar la cola", self._pause_or_continue)
        self._tray_queue.setVisible(False)
        menu.addSeparator()
        menu.addAction("Salir", self._quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_clicked)
        self.tray.messageClicked.connect(self.show_window)
        self.tray.show()

    def _setup_shortcuts(self) -> None:
        shortcuts = {
            "Ctrl+K": self.open_palette,
            "Ctrl+,": self.settings_btn.click,
            "F5": self._refresh_page,
        }
        for number, page in enumerate(NAV_ORDER, start=1):
            shortcuts[f"Ctrl+{number}"] = self.nav[page].click
        for keys, action in shortcuts.items():
            QShortcut(QKeySequence(keys), self, activated=action)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        shape = (self.width() < COMPACT_WIDTH, self.height() < SHORT_HEIGHT)
        if shape == self._shape:
            return
        self._shape = shape
        compact, short = shape
        side = 16 if compact else 32
        top, bottom = (12 if compact else 18, 16) if not short else (10, 10)
        self._page_layout.setContentsMargins(side, top, side, bottom)
        self._topbar_layout.setContentsMargins(side, 9 if short else 14, side, 9 if short else 12)
        self.page_subtitle.setVisible(not short)
        self.palette_btn.setMinimumWidth(120 if compact else 190)
        self.classes.set_compact(compact)
        self.assistant.composer.input.set_lines(1 if short else 2)

    # ── Navegación ────────────────────────────────────────────────
    def navigate(self, page: int) -> None:
        self.nav[page].setChecked(True)
        self.page_title.setText(PAGES[page][2])
        self.page_subtitle.setText(PAGES[page][3])
        self.stack.show_page(page)
        self.dock.set_pinned(page in WORK_PAGES)
        if page not in (PAGE_MANUAL, PAGE_MATERIAL):  # estas dos cambian solo con sus botones
            self.stack.page().refresh()

    def _refresh_page(self) -> None:
        """F5: busca material si se está viendo el material; si no, clases nuevas."""
        if self.stack.page() is self.material:
            self.material.scan()
        else:
            self.scan_classes()

    def scan_classes(self) -> None:
        self.navigate(PAGE_CLASSES)
        self.classes.scan()

    def ask_about(self, path: str) -> None:
        """Abre el asistente con una sola clase o material como contexto."""
        self.navigate(PAGE_ASSISTANT)
        self.assistant.focus_on_path(path)

    def open_reader(self, path: str, options: dict | None = None) -> None:
        """``options``: qué resaltar (``quote``), qué buscar (``find``) y de qué fuente es
        (``source_id``)."""
        dialog = ReaderDialog(
            Path(path),
            store=self.assistant.store,
            ai=self.assistant.ai,
            parent=self,
            **(options or {}),
        )
        dialog.ask_requested.connect(self.ask_about)
        dialog.exec()
        dialog.deleteLater()

    def show_window(self) -> None:
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def open_where_it_was(self) -> None:
        """Tamaño y lugar de la última vez; la primera, lo que quepa en la pantalla."""
        saved = QByteArray.fromBase64(self.settings.window_geometry.encode())
        if not self.restoreGeometry(saved):
            screen = self.screen().availableGeometry()
            self.resize(min(1280, screen.width() - 40), min(840, screen.height() - 40))

    def open_files(self, files: list[Path]) -> None:
        """Alguien abrió la app otra vez, quizá con «Abrir con…» sobre un audio o un video."""
        self.show_window()
        if files:
            self.navigate(PAGE_MANUAL)
            self.manual.add_files(files)

    # ── Arrastrar archivos ────────────────────────────────────────
    def dragEnterEvent(self, event) -> None:
        if media_files(event.mimeData()):
            event.acceptProposedAction()
            self.navigate(PAGE_MANUAL)

    def dropEvent(self, event) -> None:
        event.acceptProposedAction()
        self.manual.add_files(media_files(event.mimeData()))

    # ── Cola ──────────────────────────────────────────────────────
    def start_items(self, items: list[dict]) -> bool:
        """Pone estas clases en la cola. Devuelve False si antes hay que resolver algo."""
        if self._closing or (not self.queue.running() and not self._ready_for(items)):
            return False
        self.queue.add(items)
        return True

    def _ready_for(self, items: list[dict]) -> bool:
        store = StateStore(self.settings)
        if all(local_completion_ready(self.settings, item["job_key"], store) for item in items):
            return True  # ya está todo transcrito en esta PC: solo falta guardar el texto
        missing = missing_setup(self.settings, items)
        if missing:
            self.open_settings(notice=f"{setup_notice(missing)} Al guardar, la app sigue con tus clases.")
            if missing_setup(self.settings, items):
                return False
        blockers = pipeline_blockers(self.settings)
        if not blockers:
            return True
        details = "\n".join(f"• {result.title}: {result.summary}" for result in blockers)
        QMessageBox.warning(
            self,
            "Hay algo por corregir",
            "No se empezó ninguna descarga. Corrige esto y vuelve a intentarlo:\n\n" + details,
        )
        self.navigate(PAGE_HEALTH)
        return False

    def _on_queue_changed(self) -> None:
        running = self.queue.running()
        self._tray_queue.setText("Pausar la cola" if running else "Continuar la cola")
        self._tray_queue.setVisible(running or bool(self.queue.unfinished()))
        self.tray.setToolTip(f"Zoom2TXT Gemini\n{summarize(self.queue).title}")

    def _pause_or_continue(self) -> None:
        if self.queue.running():
            self.queue.pause()
        else:
            self.start_items(self.queue.unfinished())

    def _on_class_ready(self, name: str, _txt: str) -> None:
        self.notify("Transcripción lista", friendly_title(name, with_course=True))
        self.refresh_inventory()

    def _on_queue_finished(self, ok: int, failed: int) -> None:
        summary = summarize(self.queue)
        self.dock.log(f"[i] {summary.title}. {summary.text}")
        if not self._closing and (failed or ok > 1):
            self.notify(summary.title, summary.text, summary.tone)
        self.refresh_inventory()
        self._copy_attempt = 0
        self._copy_timer.start(60_000)

    def _reconnect(self, items: list[dict]) -> None:
        """La sesión del campus venció a mitad de la cola: la renueva y sigue con lo que falta."""
        if self._closing or time.monotonic() - self._reconnected_at < 60:
            return  # se acaba de renovar y sigue sin servir: no insiste, queda en pausa
        self.notify("Blackboard pide iniciar sesión", "Al conectarte, la cola continúa.", "warning")
        if connect_blackboard(self, self.settings, self.dock.log) and not self._closing:
            self._reconnected_at = time.monotonic()
            self.queue.add(items)

    # ── Inventario y avisos ───────────────────────────────────────
    def refresh_inventory(self) -> None:
        """Actualiza cuántas clases faltan en la barra lateral y en la página abierta."""
        overview = WorkLedger(self.settings).overview()
        pending = len(overview["pending"])
        self.nav[PAGE_CLASSES].set_badge(str(pending) if pending else "", "WARNING")
        page = self.stack.page()
        if page is self.home:
            self.home.refresh(overview)
        elif page is self.weeks:
            self.weeks.refresh()

    def _on_inventory_changed(self) -> None:
        self.manual.settings_changed()  # la búsqueda pudo traer cursos nuevos
        self.refresh_inventory()

    def _set_note(self, source: str, text: str) -> None:
        self._notes[source] = text
        self.dock.set_note(" · ".join(filter(None, self._notes.values())))

    def notify(self, title: str, message: str, tone: str = "success") -> None:
        if self.isVisible() and not self.isMinimized():
            self.toasts.notify(title, message, tone)
        if not self.isActiveWindow():
            QApplication.alert(self)  # parpadea en la barra de tareas
            self.tray.showMessage(title, message, self.windowIcon(), 8000)

    def retry_copies(self) -> None:
        """Termina en segundo plano las copias a Drive y a NotebookLM que quedaron pendientes."""
        if self._closing or (self._maintenance is not None and self._maintenance.isRunning()):
            return
        if self.queue.on_hold:
            self._copy_timer.start(60_000)
            return
        if self.queue.running() or not copies_pending(self.settings, StateStore(self.settings)):
            return  # al terminar la cola se vuelve a comprobar
        self._maintenance = MaintenanceWorker(self.settings, self)
        self._maintenance.log.connect(self.dock.log)
        self._maintenance.finished.connect(self._on_copies_checked)
        self._maintenance.start()

    def _on_copies_checked(self) -> None:
        self.refresh_inventory()
        pause = COPY_RETRY_MINUTES[min(self._copy_attempt, len(COPY_RETRY_MINUTES) - 1)]
        self._copy_attempt += 1
        self._copy_timer.start(pause * 60_000)

    # ── Ajustes e historial ───────────────────────────────────────
    def open_settings(self, section: str = "accounts", notice: str = "") -> None:
        dialog = SettingsDialog(
            self.settings, self, section=section, notice=notice, account_locked=self._busy()
        )
        self.queue.on_hold = True  # nada empieza por su cuenta con la cuenta a medio cambiar
        try:
            dialog.exec()
        finally:
            self.queue.on_hold = False
        if self.settings.theme != style.current_mode:
            self._apply_theme()
        self._apply_settings()  # también al cancelar: restaurar un respaldo surte efecto al momento

    def _ask_account(self, view: ClassesView | MaterialView) -> None:
        """Pide la cuenta del campus y, si quedó configurada, busca lo que se había pedido."""
        self.open_settings(notice="Para buscar en Blackboard, completa tu cuenta.")
        if "blackboard" not in credentials_status(self.settings):
            view.scan()

    def _apply_settings(self) -> None:
        relink_transcripts(self.settings)
        for part in (self.queue, self.classes, self.manual, self.material,
                     self.library, self.assistant):  # fmt: skip
            part.settings_changed()
        self.refresh_inventory()

    def _remember_dock(self, expanded: bool) -> None:
        self.settings.dock_expanded = expanded
        self.settings.save()

    def toggle_theme(self) -> None:
        self.settings.theme = "light" if style.current_mode == "dark" else "dark"
        self.settings.save()
        self._apply_theme()

    def _apply_theme(self) -> None:
        style.apply_theme(QApplication.instance(), self.settings.theme)
        self._show_theme_icon()

    def _show_theme_icon(self) -> None:
        widgets.set_icon(self.theme_btn, "sun" if style.current_mode == "dark" else "moon", "MUTED", 17)

    def open_history(self) -> None:
        dialog = HistoryDialog(self.settings, self)
        dialog.resume.connect(self.start_items)
        dialog.copies_requested.connect(self.retry_copies)
        dialog.read_requested.connect(self.open_reader)
        dialog.exec()
        self.classes.reload()
        self.refresh_inventory()

    # ── Buscador (Ctrl+K) ─────────────────────────────────────────
    def open_palette(self) -> None:
        self._palette = CommandPalette(self, self._palette_actions(), self._palette_search)
        self._palette.open_centered()

    def _palette_actions(self) -> list[dict]:
        def action(icon: str, title: str, hint: str, run) -> dict:
            return {"icon": icon, "title": title, "hint": hint, "run": run}

        dark = style.current_mode == "dark"
        settings = self.settings
        actions = [
            action(PAGES[page][0], f"Ir a {PAGES[page][1]}", PAGES[page][3], self.nav[page].click)
            for page in NAV_ORDER
            if self.nav[page].isEnabled()
        ]
        if self.nav[PAGE_CLASSES].isEnabled():
            actions.append(
                action("search", "Buscar clases nuevas", "Revisa Blackboard ahora (F5)", self.scan_classes)
            )
        if self.nav[PAGE_MATERIAL].isEnabled():
            actions.append(
                action("folder-down", "Buscar material de cursos", "Detecta archivos nuevos o modificados",
                       lambda: (self.navigate(PAGE_MATERIAL), self.material.scan()))
            )  # fmt: skip
        if self.queue.running():
            actions.append(
                action("pause", "Pausar la cola", "Se conserva todo lo ya hecho", self.queue.pause)
            )
        if self.settings_btn.isEnabled():
            actions += [
                action("history", "Abrir historial", "Trabajos y clases omitidas", self.open_history),
                action("settings", "Abrir ajustes", "Cuentas, carpetas y preferencias (Ctrl+,)",
                       self.open_settings),
            ]  # fmt: skip
        return actions + [
            action("sun" if dark else "moon", f"Cambiar a modo {'claro' if dark else 'oscuro'}",
                   "Alterna los colores de la aplicación", self.toggle_theme),
            action("folder-open", "Abrir carpeta de transcripciones", str(settings.transcripts_dir),
                   lambda: files.open_folder(settings.transcripts_dir)),
            action("folder-open", "Abrir carpeta de material", str(settings.materials_dir),
                   lambda: files.open_folder(settings.materials_dir)),
            action("folder-open", "Abrir carpeta de videos", str(settings.videos_dir),
                   lambda: files.open_folder(settings.videos_dir)),
            action("terminal", "Mostrar u ocultar los detalles del avance", "Cola, pasos y registro",
                   self.dock.toggle),
            action("file-text", "Abrir la carpeta del registro", "Diagnóstico sin credenciales",
                   lambda: files.open_folder(logs.log_path().parent)),
        ]  # fmt: skip

    def _palette_search(self, query: str) -> list[dict]:
        """Lo que se dijo en clase o dice un material, con su extracto."""
        return [
            {
                "icon": "captions" if hit["source_type"] == "transcript" else "file-text",
                "title": source_label(hit["title"], hit["source_type"]),
                "hint": " · ".join(filter(None, (hit["course_name"], hit["locator"]))),
                "snippet": hit["snippet"],
                "run": lambda hit=hit: self.open_reader(
                    hit["path"],
                    {"find": query, "quote": hit["quote"], "source_id": hit["source_id"]},
                ),
            }
            for hit in find_text(self.assistant.store, query, limit=12)
        ]

    # ── Cierre ────────────────────────────────────────────────────
    def _busy(self) -> bool:
        views = (self.classes, self.material, self.library, self.health, self.assistant)
        return (
            self.queue.running()
            or any(view.busy() for view in views)
            or (self._maintenance is not None and self._maintenance.isRunning())
        )

    def _stop_all(self) -> None:
        self._copy_timer.stop()
        self.queue.pause()
        for view in (self.classes, self.material, self.library, self.health, self.assistant):
            view.stop()
        if self._maintenance is not None:
            self._maintenance.cancel()

    def _may_close(self) -> bool:
        """Con la cola en marcha, pregunta si seguir en segundo plano o pausarla."""
        if not (self.queue.running() or self.queue.resume_at or self.material.downloading()):
            return True
        if QApplication.instance().isSavingSession():
            return True  # Windows se está apagando: la cola continúa al volver a abrir
        choice = self._ask_close()
        if choice == "background":
            self.hide()
            self.tray.showMessage(
                "Zoom2TXT sigue trabajando",
                "La encuentras junto al reloj. Te avisa cuando cada clase esté lista.",
                self.windowIcon(),
                8000,
            )
        return choice == "close"

    def _ask_close(self) -> str:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Hay trabajo en curso")
        box.setText("¿Quieres que la app siga trabajando en segundo plano?")
        box.setInformativeText("Si la pausas, al volver a abrirla continúa donde quedó.")
        stay = box.addButton("Seguir en segundo plano", QMessageBox.ButtonRole.AcceptRole)
        close = box.addButton("Pausar y cerrar", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(stay)
        box.setEscapeButton(cancel)
        box.exec()
        return {stay: "background", close: "close"}.get(box.clickedButton(), "cancel")

    def _quit(self) -> None:
        """Salir desde el icono junto al reloj: pausa lo que haya y cierra, sin preguntar."""
        self._begin_closing()
        self.close()

    def _begin_closing(self) -> None:
        if not self._closing:
            self._closing = True
            self._close_deadline = time.monotonic() + CLOSE_SECONDS
            self._stop_all()

    def _on_tray_clicked(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.show_window()

    def closeEvent(self, event) -> None:
        if not self._closing and not self._may_close():
            event.ignore()
            return
        self._begin_closing()
        self.hide()
        if self._busy() and time.monotonic() < self._close_deadline:
            # Un hilo a mitad de un archivo tarda unos segundos en soltarlo.
            event.ignore()
            QTimer.singleShot(150, self.close)
            return
        self.tray.hide()
        self.settings.window_geometry = bytes(self.saveGeometry().toBase64()).decode()
        with suppress(OSError):
            self.settings.save()
        event.accept()
        self.closed.emit()
