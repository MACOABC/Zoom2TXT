"""Clases: todo lo que falta transcribir, listo para filtrarlo, marcarlo y ponerlo en cola."""

from __future__ import annotations

import copy
import re
from datetime import date, datetime

from PySide6.QtCore import QDate, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.blackboard import weeks as wk
from zoom2txt.blackboard.registry import Registry
from zoom2txt.config import Settings, credentials_status
from zoom2txt.gui import widgets
from zoom2txt.gui.blackboard_login import connect_blackboard
from zoom2txt.gui.queue_controller import QueueController, entry_status
from zoom2txt.gui.workers import ScanWorker
from zoom2txt.storage import StateStore
from zoom2txt.work_items import job_status, pending_items
from zoom2txt.workflow import LOCAL_ZONE, WorkLedger

CHECK, COURSE, NAME, WEEK, DATE, STATUS = range(6)
BOTH_NAMES_WIDTH = 760  # con menos ancho no se lee ni el curso ni el nombre del archivo
_FORBIDDEN = re.compile(r'[<>:"/\\|?*]')


def file_title(text: str) -> str:
    """Un nombre de clase sin los caracteres que Windows no admite en un archivo."""
    return _FORBIDDEN.sub("_", text).strip(". ")


def _short_date(start_time: str) -> str:
    try:
        return wk.short_date(date.fromisoformat(start_time[:10]))
    except ValueError:
        return start_time[:10]


class ClassesView(QWidget):
    log = Signal(str)
    start_requested = Signal(list)
    inventory_changed = Signal()
    account_needed = Signal()  # para buscar falta configurar la cuenta de Blackboard
    busy_changed = Signal(str)  # qué está haciendo; vacío al terminar

    def __init__(self, settings: Settings, queue: QueueController, make_scan=ScanWorker, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._queue = queue
        self._make_scan = make_scan
        self._scan: ScanWorker | None = None
        self._login_pending = False
        self._transcribe_after = False
        self._items: dict[str, dict] = {}
        self._rows: dict[str, QTableWidgetItem] = {}  # clave → su casilla en la tabla
        self._names: dict[str, str] = {}  # nombres que el estudiante cambió
        self._account = settings.blackboard_url, settings.zoom_user
        self._sort = (DATE, Qt.SortOrder.AscendingOrder)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        lay.addWidget(self._build_filters())
        self.banner = widgets.Banner(tone="warning")  # qué no se pudo revisar en la búsqueda
        self.banner.hide()
        lay.addWidget(self.banner)
        lay.addLayout(self._build_status())
        self._build_table()
        lay.addWidget(self.table, 1)
        lay.addWidget(self.empty, 1)
        lay.addWidget(self.detail)
        lay.addLayout(self._build_actions())
        queue.entry_changed.connect(self._refresh_row)
        queue.changed.connect(self._refresh_actions)
        self.set_compact(False)
        self.settings_changed()

    # ── Construcción ──────────────────────────────────────────────
    def _build_filters(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        top = QHBoxLayout()
        top.setSpacing(10)
        label = QLabel("Curso")
        label.setObjectName("h3")
        self.course_combo = QComboBox()
        self.course_combo.setAccessibleName("Curso que se muestra y se busca")
        self.course_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.course_combo.addItem("Todos los cursos", None)
        self.course_combo.currentIndexChanged.connect(self._filters_changed)
        label.setBuddy(self.course_combo)
        self.scan_btn = widgets.button("Buscar clases nuevas", "search", "primary")
        self.scan_btn.clicked.connect(self._scan_clicked)
        top.addWidget(label)
        top.addWidget(self.course_combo, 1)
        top.addWidget(self.scan_btn)
        lay.addLayout(top)

        self.weeks_host = QWidget()
        self.weeks_grid = QGridLayout(self.weeks_host)
        self.weeks_grid.setContentsMargins(0, 0, 0, 0)
        self.weeks_grid.setSpacing(6)
        self.week_buttons: list[QPushButton] = []
        for week in range(1, wk.WEEKS_IN_TERM + 1):
            chip = widgets.button(f"S{week}", variant="week")
            chip.setCheckable(True)
            chip.setFixedHeight(28)
            chip.toggled.connect(self._filters_changed)
            self.week_buttons.append(chip)
        lay.addWidget(self.weeks_host)
        hint_row = QHBoxLayout()
        hint_row.setSpacing(8)
        self.weeks_hint = QLabel()
        self.weeks_hint.setObjectName("faint")
        self.weeks_hint.setWordWrap(True)
        self.clear_weeks_btn = widgets.button("Ver todas las semanas", "x", "ghost")
        self.clear_weeks_btn.clicked.connect(self.clear_weeks)
        self.term_btn = widgets.button("Inicio de clases…", "calendar-days", "ghost")
        self.term_btn.clicked.connect(self._configure_term_start)
        hint_row.addWidget(self.weeks_hint, 1)
        hint_row.addWidget(self.clear_weeks_btn)
        hint_row.addWidget(self.term_btn)
        lay.addLayout(hint_row)
        return card

    def _build_status(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        self.status = QLabel()
        self.status.setObjectName("h3")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.select_all_btn = widgets.button("Marcar todas", "list-checks", "ghost")
        self.select_all_btn.clicked.connect(self._toggle_all)
        row.addWidget(self.status, 1)
        row.addWidget(self.select_all_btn)
        return row

    def _build_table(self) -> None:
        self.table = widgets.data_table(
            (("", 44), ("Curso", 0), ("Nombre (editable)", 220), ("Sem.", 62), ("Fecha", 140),
             ("Estado", 206)),
            status=STATUS,
            rows=4,
        )  # fmt: skip
        self.table.setEditTriggers(QTableWidget.EditTrigger.AllEditTriggers)
        header = self.table.horizontalHeader()
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self._header_clicked)
        self.table.itemChanged.connect(self._item_changed)
        self.table.cellClicked.connect(self._show_detail)
        self.empty = widgets.EmptyState("scan-search", "")
        self.empty.setObjectName("card")
        self.detail = QLabel()
        self.detail.setObjectName("muted")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail.setWordWrap(True)
        self.detail.hide()

    def _build_actions(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        note = QLabel(
            "El audio se envía a Gemini para transcribirlo y la app pide borrarlo al terminar."
        )
        note.setObjectName("faint")
        note.setWordWrap(True)
        self.skip_btn = widgets.button(
            "Omitir marcadas", "skip-forward", "ghost",
            "Las quita de los pendientes sin transcribirlas. Se restauran desde Historial.",
        )  # fmt: skip
        self.skip_btn.clicked.connect(self._skip_selected)
        self.start_btn = widgets.button("Transcribir", "play", "primary")
        self.start_btn.clicked.connect(lambda: self.start_requested.emit(self.selected()))
        row.addWidget(note, 1)
        row.addWidget(self.skip_btn)
        row.addWidget(self.start_btn)
        return row

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Si no caben los dos, queda el curso: el nombre del archivo lo repite.
        self.table.setColumnHidden(NAME, self.width() < BOTH_NAMES_WIDTH)

    def set_compact(self, compact: bool) -> None:
        """Ajusta la vista al ancho de la ventana."""
        self.course_combo.setMinimumContentsLength(12 if compact else 24)
        self.table.setColumnWidth(NAME, 150 if compact else 220)
        self.table.setColumnWidth(DATE, 134 if compact else 140)
        self.table.setColumnWidth(STATUS, 172 if compact else 206)
        columns = 8 if compact else 16
        for index, chip in enumerate(self.week_buttons):
            self.weeks_grid.addWidget(chip, index // columns, index % columns)

    # ── Filtros ───────────────────────────────────────────────────
    def settings_changed(self) -> None:
        account = self._settings.blackboard_url, self._settings.zoom_user
        if account != self._account:  # lo elegido y lo avisado era de la otra cuenta
            self._account = account
            self._names.clear()
            self.banner.hide()
            self.course_combo.setCurrentIndex(0)
        self._set_courses(WorkLedger(self._settings).course_choices())
        self._refresh_weeks()
        self.reload()

    def _set_courses(self, courses: list[dict]) -> None:
        chosen, chosen_name = self.course_combo.currentData(), self.course_combo.currentText()
        self.course_combo.blockSignals(True)
        self.course_combo.clear()
        self.course_combo.addItem("Todos los cursos", None)
        for course in sorted(courses, key=lambda c: c["name"].casefold()):
            self.course_combo.addItem(course["name"], course["id"])
        index = self.course_combo.findData(chosen) if chosen is not None else 0
        if index < 0:
            # El curso elegido ya no está en el ciclo: se dice, en vez de cambiarlo sin avisar.
            missing = chosen_name.removesuffix(" (no disponible)") + " (no disponible)"
            self.course_combo.addItem(missing, chosen)
            index = self.course_combo.count() - 1
        self.course_combo.setCurrentIndex(index)
        self.course_combo.blockSignals(False)
        self.course_combo.setToolTip(self.course_combo.currentText())

    def _refresh_weeks(self) -> None:
        monday = wk.parse_start(self._settings.term_start)
        self.weeks_host.setVisible(monday is not None)
        if monday is None:
            self.weeks_hint.setText("Indica el inicio de clases para poder filtrar por semana.")
            return
        current = wk.current_week(monday)
        for week, chip in enumerate(self.week_buttons, start=1):
            chip.setToolTip(wk.week_label(monday, week))
            chip.setText(f"S{week} •" if week == current else f"S{week}")
        self.weeks_hint.setText(
            f"Vas en la semana {current}. Marca semanas para ver solo esas clases."
            if current
            else "Marca semanas para ver solo esas clases."
        )

    def clear_weeks(self) -> None:
        for chip in self.week_buttons:
            chip.blockSignals(True)
            chip.setChecked(False)
            chip.blockSignals(False)
        self._filters_changed()

    def _ranges(self) -> list[tuple[str, str]]:
        monday = wk.parse_start(self._settings.term_start)
        if monday is None:
            return []
        return [
            wk.week_range_str(monday, week)
            for week, chip in enumerate(self.week_buttons, start=1)
            if chip.isChecked()
        ]

    def _filters_changed(self) -> None:
        self.course_combo.setToolTip(self.course_combo.currentText())
        self.reload()

    def _configure_term_start(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Inicio de clases")
        lay = QVBoxLayout(dialog)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(12)
        lay.addWidget(QLabel("¿Qué día empezó la Semana 1 de este ciclo?"))
        field = QDateEdit()
        field.setCalendarPopup(True)
        field.setDisplayFormat("dddd dd/MM/yyyy")
        monday = wk.parse_start(self._settings.term_start)
        field.setDate(
            QDate(monday.year, monday.month, monday.day) if monday else QDate.currentDate()
        )
        lay.addWidget(field)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        lay.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._settings.term_start = field.date().toString("yyyy-MM-dd")
            self._settings.save()
            self.settings_changed()
            self.inventory_changed.emit()

    # ── Tabla ─────────────────────────────────────────────────────
    def reload(self) -> None:
        """Muestra lo pendiente del inventario guardado, según los filtros."""
        self.clear_weeks_btn.setVisible(bool(self._ranges()))
        items = pending_items(
            self._settings, self._ranges(), course_id=self.course_combo.currentData()
        )
        self._items = {item["job_key"]: item for item in items}
        self._rows = {}
        self.detail.hide()
        store = StateStore(self._settings)
        free = [key for key in self._items if self._is_free(key)]
        checked = set(free[: self._settings.batch_size])
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.table.setRowCount(len(items))
        for row, item in enumerate(items):
            self._fill_row(row, item, item["job_key"] in checked, store)
        self.table.blockSignals(False)
        self._apply_sort()
        self._show_status()
        self._refresh_actions()

    def refresh(self) -> None:
        """Quita lo que ya se transcribió. Conserva las marcas y los nombres editados."""
        for key in [key for key in self._rows if self._finished(key)]:
            self.table.removeRow(self._rows.pop(key).row())
            del self._items[key]
        self._show_status()
        self._refresh_actions()

    def _fill_row(self, row: int, item: dict, checked: bool, store: StateStore) -> None:
        key = item["job_key"]
        box = QTableWidgetItem()
        box.setData(Qt.ItemDataRole.UserRole, key)
        box.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self._rows[key] = box
        self.table.setItem(row, CHECK, box)
        monday = wk.parse_start(self._settings.term_start)
        week = wk.week_of_str(monday, item["start_time"]) if monday else None
        cells = {
            COURSE: QTableWidgetItem(item["course_name"]),
            NAME: QTableWidgetItem(self._names.get(key, item["name"])),
            WEEK: widgets.SortItem(f"S{week}" if week else "—", week or 0),
            DATE: widgets.SortItem(_short_date(item["start_time"]), item["start_time"]),
        }
        for column, cell in cells.items():
            if column != NAME:
                cell.setFlags(Qt.ItemFlag.ItemIsEnabled)
            cell.setToolTip(cell.text())
            self.table.setItem(row, column, cell)
        cells[WEEK].setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._set_status(key, store)

    def _finished(self, key: str) -> bool:
        entry = self._queue.find(key)
        return entry is not None and entry.state == "done"

    def _is_free(self, key: str) -> bool:
        """¿Se puede marcar? No, si ya está en la cola o acaba de terminar."""
        entry = self._queue.find(key)
        return entry is None or entry.state in ("paused", "failed")

    def _refresh_row(self, key: str) -> None:
        if key not in self._rows:
            return
        self.table.blockSignals(True)
        self._set_status(key, StateStore(self._settings))
        if not self._is_free(key):
            self._rows[key].setCheckState(Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._show_status()

    def _set_status(self, key: str, store: StateStore) -> None:
        """Estado de una fila: el de la cola o, si no está en ella, el último guardado."""
        entry = self._queue.find(key)
        if entry is not None:
            text, tone = entry_status(entry, self._queue.step)
            detail = entry.detail
        else:
            job = store.get("job", key)
            text, tone = job_status(job)
            detail = str(job.get("error") or "")
        box = self._rows[key]
        flags = Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
        box.setFlags(flags if self._is_free(key) else Qt.ItemFlag.NoItemFlags)
        self.table.setItem(box.row(), STATUS, widgets.status_item(text, tone, detail))

    def _apply_sort(self) -> None:
        column, order = self._sort
        self.table.horizontalHeader().setSortIndicator(column, order)
        self.table.sortItems(DATE if column == WEEK else column, order)

    def _header_clicked(self, column: int) -> None:
        if column == CHECK:
            self._toggle_all()
            self._apply_sort()
            return
        previous, order = self._sort
        ascending, descending = Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder
        flip = column == previous and order == ascending
        self._sort = (column, descending if flip else ascending)
        self._apply_sort()

    def _item_changed(self, cell: QTableWidgetItem) -> None:
        if cell.column() == NAME:
            key = self.table.item(cell.row(), CHECK).data(Qt.ItemDataRole.UserRole)
            self._names[key] = file_title(cell.text())
        elif cell.column() == CHECK:
            self._refresh_actions()

    def _show_detail(self, row: int, _column: int) -> None:
        status, name = self.table.item(row, STATUS), self.table.item(row, NAME)
        has_detail = status.toolTip() != status.text()
        self.detail.setText(f"{name.text()}: {status.toolTip()}")
        self.detail.setVisible(has_detail)

    # ── Selección ─────────────────────────────────────────────────
    def _free_boxes(self) -> list[QTableWidgetItem]:
        return [box for box in self._rows.values() if box.flags() & Qt.ItemFlag.ItemIsEnabled]

    def selected(self) -> list[dict]:
        """Las clases marcadas, en el orden de la tabla y con su nombre editado."""
        chosen = []
        for box in sorted(self._free_boxes(), key=lambda box: box.row()):
            if box.checkState() == Qt.CheckState.Checked:
                item = self._items[box.data(Qt.ItemDataRole.UserRole)]
                chosen.append({**item, "name": self._names.get(item["job_key"]) or item["name"]})
        return chosen

    def _toggle_all(self) -> None:
        boxes = self._free_boxes()
        every = all(box.checkState() == Qt.CheckState.Checked for box in boxes)
        self.table.blockSignals(True)
        for box in boxes:
            box.setCheckState(Qt.CheckState.Unchecked if every else Qt.CheckState.Checked)
        self.table.blockSignals(False)
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        boxes = self._free_boxes()
        marked = sum(box.checkState() == Qt.CheckState.Checked for box in boxes)
        noun = "clase" if marked == 1 else "clases"
        if self._queue.running():
            self.start_btn.setText(f"Agregar {marked} {noun} a la cola" if marked else "Agregar a la cola")
        else:
            self.start_btn.setText(f"Transcribir {marked} {noun}" if marked else "Transcribir")
        self.start_btn.setEnabled(marked > 0)
        self.skip_btn.setEnabled(marked > 0)
        self.select_all_btn.setText("Quitar marcas" if boxes and marked == len(boxes) else "Marcar todas")
        self.select_all_btn.setEnabled(bool(boxes))

    def _skip_selected(self) -> None:
        items = self.selected()
        count = "1 clase" if len(items) == 1 else f"{len(items)} clases"
        answer = QMessageBox.question(
            self,
            "Omitir clases",
            f"¿Quitar {count} de los pendientes sin transcribir? Puedes restaurarlas desde Historial.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        registry = Registry(self._settings)
        for item in items:
            registry.mark_skipped(
                item["course_id"], item["meeting_id"], "Omitida por el usuario", item["name"]
            )
        self.log.emit(f"[+] Omitidas sin transcribir: {count}. Se restauran en Historial.")
        self.reload()
        self.inventory_changed.emit()

    # ── Búsqueda en Blackboard ────────────────────────────────────
    def busy(self) -> bool:
        return self._scan is not None and self._scan.isRunning()

    def stop(self) -> None:
        if self._scan is not None:
            self._scan.cancel()

    def _scan_clicked(self) -> None:
        if self.busy():
            self.stop()
            self.scan_btn.setEnabled(False)
        else:
            self.scan()

    def scan(self, *, transcribe: bool = False) -> None:
        """Busca grabaciones nuevas. Con ``transcribe`` pone en cola lo que quede marcado."""
        if self.busy():
            return
        if "blackboard" in credentials_status(self._settings):
            self.account_needed.emit()
            return
        self._login_pending = False
        self._transcribe_after = transcribe
        course = self.course_combo.currentData()
        worker = self._make_scan(copy.copy(self._settings), self, course_id=course)
        self._scan = worker
        worker.log.connect(self.log)
        worker.courses_loaded.connect(self._set_courses)
        worker.needs_login.connect(self._on_needs_login)
        worker.done.connect(self._on_scanned)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        self.banner.hide()
        worker.start()
        self.course_combo.setEnabled(False)
        self.scan_btn.setText("Cancelar búsqueda")
        self.status.setText("Buscando grabaciones en Blackboard…")
        self.busy_changed.emit("Buscando clases…")

    def _on_needs_login(self) -> None:
        self._login_pending = True

    def _on_scanned(self, problems: list[str]) -> None:
        if problems:
            self.banner.show_message(
                "Quedó sin revisar, así que puede haber más clases:\n" + "\n".join(problems), "warning"
            )
        self.inventory_changed.emit()

    def _on_failed(self, error: str) -> None:
        self.banner.show_message(f"La búsqueda falló: {error}", "error")
        self.log.emit(f"[!] Búsqueda de clases: {error}")

    def _on_finished(self) -> None:
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("Buscar clases nuevas")
        self.course_combo.setEnabled(True)
        self.busy_changed.emit("")
        cancelled = self._scan.cancel_event.is_set()
        if self._login_pending and not cancelled:
            self.status.setText("Conecta Blackboard para buscar tus clases.")
            if connect_blackboard(self.window(), self._settings, self.log.emit):
                self.scan(transcribe=self._transcribe_after)
            return
        self.reload()
        if self._transcribe_after and not cancelled and self.selected():
            self.start_requested.emit(self.selected())

    def _show_status(self) -> None:
        rows = bool(self._items)
        self.table.setVisible(rows)
        self.empty.setVisible(not rows)
        self.select_all_btn.setVisible(rows)
        left = sum(not self._finished(key) for key in self._items)
        noun = "1 clase por transcribir" if left == 1 else f"{left} clases por transcribir"
        self.status.setText(" · ".join(filter(None, [noun if rows else "", self._last_scan()])))
        if rows:
            return
        if not WorkLedger(self._settings).courses():
            self.empty.set_content(
                "Busca tus clases por primera vez",
                "La app entra a tu Blackboard, encuentra las grabaciones de Zoom de cada curso y "
                "las muestra aquí para que elijas cuáles transcribir.",
                "scan-search",
            )
        elif self._ranges() or self.course_combo.currentData() is not None:
            self.empty.set_content(
                "Nada pendiente con este filtro",
                "Prueba con otro curso o con todas las semanas.",
                "circle-check",
            )
        else:
            self.empty.set_content(
                "Estás al día",
                "No falta transcribir ninguna de las grabaciones encontradas.",
                "circle-check",
            )

    def _last_scan(self) -> str:
        """Cuándo se revisó Blackboard por última vez, para saber si conviene buscar."""
        chosen = self.course_combo.currentData()
        stamps = [
            course["scanned_at"]
            for course in WorkLedger(self._settings).courses()
            if course.get("scanned_at") and chosen in (None, course["id"])
        ]
        if not stamps:
            return ""
        when = datetime.fromtimestamp(min(stamps), LOCAL_ZONE)
        today = datetime.now(LOCAL_ZONE).date()
        day = {0: "hoy", 1: "ayer"}.get((today - when.date()).days, f"el {when:%d/%m}")
        return f"Última búsqueda: {day} a las {when:%H:%M}"
