"""La conversación con el asistente: mensajes, citas y cuadro para escribir."""

from __future__ import annotations

import html

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from zoom2txt.ai_models import AUTO_MODEL, ModelInfo, model_label
from zoom2txt.citations import without_marks
from zoom2txt.documents import SOURCE_KINDS
from zoom2txt.gui import style, widgets
from zoom2txt.gui.highlight import ScreenText, mark
from zoom2txt.gui.markdown import render_markdown_to_html
from zoom2txt.library import friendly_title

_SOURCE_ICONS = {
    "transcript": "captions",
    "pptx": "layers",
    "notebook": "notebook-pen",
    "code": "terminal",
    "web": "globe",
}
# Qué leyó el asistente para responder: (etiqueta, color, explicación).
MODES = {
    "full": ("Fuentes completas", "success", "Leyó de comienzo a fin las fuentes de esta respuesta."),
    "retrieval": (
        "Fragmentos relevantes",
        "info",
        "Tus fuentes no caben enteras: leyó los fragmentos que mejor calzan con la pregunta.",
    ),
    "sample": (
        "Muestra de tus fuentes",
        "info",
        "Tus fuentes no caben enteras: leyó partes repartidas de todas ellas.",
    ),
    "cards": (
        "Fichas de tus clases",
        "info",
        "Tus fuentes no caben enteras: leyó la ficha de cada clase y partes repartidas de todas.",
    ),
    "general": (
        "Conocimiento general",
        "warning",
        "Sin fuentes marcadas, la respuesta no sale de tus clases.",
    ),
}
MAX_CHIPS = 14


def source_badge(kind: str) -> tuple[str, str]:
    """(ícono, nombre) de un tipo de fuente."""
    return _SOURCE_ICONS.get(kind, "file-text"), SOURCE_KINDS.get(kind, "Archivo")


def source_label(title: str, kind: str) -> str:
    """Nombre corto de una fuente: «Semana 5 · 22/09/2026»."""
    return friendly_title(title, is_class=kind == "transcript")


# ── Cuadro para escribir ──────────────────────────────────────────
class ChatInputEdit(QPlainTextEdit):
    """Envía con Enter, salta de línea con Mayús+Enter y crece hasta seis líneas."""

    submitted = Signal()
    focused = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("composer")
        self.setPlaceholderText("Pregunta sobre tus clases o materiales…")
        self.textChanged.connect(self._fit)
        self.set_lines(2)

    def set_lines(self, least: int) -> None:
        """Cuántas líneas ocupa vacío: en una pantalla baja, una sola."""
        self._least = least
        self._fit()

    def _fit(self) -> None:
        # En QPlainTextEdit la «altura» del documento es su número de líneas visuales.
        visual = max(self._least, min(6, int(self.document().size().height())))
        # 8 de margen del documento, 8 del estilo y 1 que Qt se reserva: con menos sale una barra
        # de desplazamiento aunque todo quepa.
        self.setFixedHeight(self.fontMetrics().lineSpacing() * visual + 17)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.focused.emit(True)

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        self.focused.emit(False)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if enter and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.submitted.emit()
        else:
            super().keyPressEvent(event)


class Composer(QFrame):
    """Donde se escribe la pregunta y se elige con qué modelo y de qué forma se responde."""

    submitted = Signal()
    stopped = Signal()
    model_changed = Signal(str)
    grounding_changed = Signal(str)  # strict | tutor

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("composerBox")
        self._compact = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 8, 8)
        lay.setSpacing(4)
        self.input = ChatInputEdit()
        self.input.submitted.connect(self.submitted)
        self.input.focused.connect(self._show_focus)
        lay.addWidget(self.input)
        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.model_combo = QComboBox()
        self.model_combo.setAccessibleName("Modelo de Gemini")
        self.model_combo.setToolTip(
            "Automático elige el modelo según la tarea y la cuota disponible; también puedes fijar uno."
        )
        self.model_combo.activated.connect(
            lambda: self.model_changed.emit(self.model_combo.currentData())
        )
        self.grounding_btn = QPushButton()
        self.grounding_btn.setCheckable(True)
        self.grounding_btn.setProperty("variant", "chip")
        self.grounding_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.grounding_btn.setToolTip(
            "Activado: responde únicamente con lo que dicen tus fuentes.\n"
            "Desactivado: además puede complementar con conocimiento general, en un apartado aparte."
        )
        self.grounding_btn.toggled.connect(self._label_grounding)
        self.grounding_btn.clicked.connect(
            lambda strict: self.grounding_changed.emit("strict" if strict else "tutor")
        )
        self.summary = widgets.ElidedLabel("")
        self.summary.setObjectName("faint")
        self.stop_btn = widgets.button("Detener", "square", "secondary")
        self.stop_btn.clicked.connect(self._stop)
        self.stop_btn.hide()
        self.send_btn = widgets.button("Preguntar", "arrow-up", "primary", "Enviar (Enter)")
        self.send_btn.clicked.connect(self.submitted)
        controls.addWidget(self.model_combo)
        controls.addWidget(self.grounding_btn)
        controls.addWidget(self.summary, 1)
        controls.addWidget(self.stop_btn)
        controls.addWidget(self.send_btn)
        lay.addLayout(controls)
        self.set_compact(False)

    def text(self) -> str:
        return self.input.toPlainText().strip()

    def set_text(self, text: str) -> None:
        self.input.setPlainText(text)

    def show_models(self, models: list[ModelInfo], chosen: str) -> None:
        self.model_combo.clear()
        self.model_combo.addItem("Automático", AUTO_MODEL)
        for info in models:
            self.model_combo.addItem(info.short, info.id)
            self.model_combo.setItemData(
                self.model_combo.count() - 1, f"{info.id}\n{info.blurb}", Qt.ItemDataRole.ToolTipRole
            )
        self.model_combo.setCurrentIndex(max(0, self.model_combo.findData(chosen)))

    def show_grounding(self, grounding: str) -> None:
        self.grounding_btn.setChecked(grounding != "tutor")
        self._label_grounding()

    def set_compact(self, compact: bool) -> None:
        """En una ventana angosta las etiquetas se acortan."""
        self._compact = compact
        self.model_combo.setMinimumWidth(128 if compact else 150)
        self._label_grounding()

    def set_busy(self, busy: bool) -> None:
        self.send_btn.setVisible(not busy)
        self.stop_btn.setVisible(busy)
        self.stop_btn.setEnabled(True)
        self.input.setReadOnly(busy)
        self.model_combo.setEnabled(not busy)

    def _stop(self) -> None:
        self.stop_btn.setEnabled(False)
        self.stopped.emit()

    def _label_grounding(self) -> None:
        strict = self.grounding_btn.isChecked()
        texts = ("Solo mis fuentes", "Solo fuentes") if strict else ("Fuentes + general", "+ general")
        self.grounding_btn.setText(texts[self._compact])
        widgets.set_icon(self.grounding_btn, "shield-check", "ON_ACCENT" if strict else "MUTED", 14)

    def _show_focus(self, focused: bool) -> None:
        self.setProperty("focused", "true" if focused else "false")
        widgets.repolish(self)


# ── Citas ─────────────────────────────────────────────────────────
class SourcePeekDialog(QDialog):
    """La frase de la fuente que respalda cada cita de una respuesta, con lo que la rodea."""

    open_reader = Signal(object)  # la cita

    def __init__(self, citations: list[dict], number: int, parent=None):
        super().__init__(parent)
        self._citations = citations
        self._index = next(i for i, citation in enumerate(citations) if citation["n"] == number)
        self.setWindowTitle("Fuente citada")
        self.resize(660, 460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(10)
        head = QHBoxLayout()
        head.setSpacing(12)
        self._badge = widgets.icon_badge("file-text", "LINK", 38)
        head.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = QLabel()
        self.title.setObjectName("h2")
        self.title.setWordWrap(True)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.place = QLabel()
        self.place.setObjectName("muted")
        self.place.setWordWrap(True)
        self.place.setTextFormat(Qt.TextFormat.PlainText)
        titles.addWidget(self.title)
        titles.addWidget(self.place)
        head.addLayout(titles, 1)
        self.previous = widgets.icon_button("chevron-left", "Cita anterior (←)")
        self.previous.clicked.connect(lambda: self._move(-1))
        self.counter = QLabel()
        self.counter.setObjectName("muted")
        self.following = widgets.icon_button("chevron-right", "Cita siguiente (→)")
        self.following.clicked.connect(lambda: self._move(1))
        steps = QHBoxLayout()
        steps.setSpacing(6)
        for widget in (self.previous, self.counter, self.following):
            steps.addWidget(widget)
        head.addLayout(steps)
        lay.addLayout(head)
        self.previous.setVisible(len(citations) > 1)
        self.following.setVisible(len(citations) > 1)
        self.body = QTextBrowser()
        self.body.setObjectName("reader")
        lay.addWidget(self.body, 1)
        row = QHBoxLayout()
        self.note = QLabel()
        self.note.setObjectName("faint")
        self.note.setWordWrap(True)
        row.addWidget(self.note, 1)
        close = widgets.button("Cerrar", None, "secondary")
        close.clicked.connect(self.reject)
        read = widgets.button("Abrir en el lector", "book-open", "primary")
        read.clicked.connect(self._open)
        row.addWidget(close)
        row.addWidget(read)
        lay.addLayout(row)
        QShortcut(QKeySequence("Left"), self, activated=lambda: self._move(-1))
        QShortcut(QKeySequence("Right"), self, activated=lambda: self._move(1))
        self._show()

    def _show(self) -> None:
        citation = self._citations[self._index]
        icon, kind = source_badge(citation["source_type"])
        self._badge.set_icon(icon)
        self.title.setText(source_label(citation["source_title"], citation["source_type"]))
        self.place.setText(
            " · ".join(filter(None, (kind, citation["course_name"], citation["locator"])))
        )
        self.counter.setText(f"Cita {citation['n']} de {len(self._citations)}")
        self.previous.setEnabled(self._index > 0)
        self.following.setEnabled(self._index < len(self._citations) - 1)
        self.body.setPlainText(citation["snippet"])
        quote = ScreenText(self.body.toPlainText()).phrase(citation.get("quote", ""))
        self.body.setExtraSelections(
            [mark(self.body, span, style.MARKER, style.TEXT) for span in quote[:1]]
        )
        self.note.setText(
            "Resaltado: lo que respalda la respuesta."
            if quote
            else "Comienzo del pasaje que leyó el asistente."
        )

    def _move(self, step: int) -> None:
        if 0 <= self._index + step < len(self._citations):
            self._index += step
            self._show()

    def _open(self) -> None:
        self.open_reader.emit(self._citations[self._index])
        self.accept()


# ── Mensajes ──────────────────────────────────────────────────────
class _AutoBrowser(QTextBrowser):
    """QTextBrowser sin barras que ajusta su altura al contenido."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setOpenLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.document().setDocumentMargin(0)
        self.document().setIndentWidth(26)  # lo que se mete cada nivel de una lista
        self.document().documentLayout().documentSizeChanged.connect(self._fit)
        self.setMinimumWidth(80)

    def _fit(self, *_args) -> None:
        self.setFixedHeight(max(20, int(self.document().size().height()) + 2))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.document().setTextWidth(self.viewport().width())
        self._fit()

    def wheelEvent(self, event) -> None:
        event.ignore()  # el desplazamiento pertenece a la conversación


class MessageWidget(QFrame):
    cite_clicked = Signal(int)
    copy_requested = Signal(str)

    def __init__(self, role: str, parent=None):
        super().__init__(parent)
        self.role = role
        self.setObjectName("plain")
        self.markdown = ""
        self.citations: list[dict] = []
        self._streaming = False
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        if role == "user":
            self._build_question(outer)
        else:
            self._build_answer(outer)
        style.on_theme_change(self._paint)

    def _build_question(self, outer: QHBoxLayout) -> None:
        self.bubble = QFrame()
        self.bubble.setObjectName("userBubble")
        bubble_lay = QVBoxLayout(self.bubble)
        bubble_lay.setContentsMargins(14, 10, 14, 10)
        self.text = QLabel("")
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bubble_lay.addWidget(self.text)
        outer.addStretch(1)
        outer.addWidget(self.bubble, 5)

    def _build_answer(self, outer: QHBoxLayout) -> None:
        outer.addWidget(widgets.icon_badge("sparkles", "LINK", 30), 0, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout()
        column.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(8)
        name = QLabel("Asistente")
        name.setObjectName("h3")
        header.addWidget(name)
        self.model_chip = widgets.chip()
        self.mode_chip = widgets.chip()
        self.note_chip = widgets.chip("", "warning")
        for chip in (self.model_chip, self.mode_chip, self.note_chip):
            chip.hide()
            header.addWidget(chip)
        header.addStretch()
        self.copy_btn = widgets.icon_button("copy", "Copiar respuesta", "FAINT", 15)
        self.copy_btn.clicked.connect(lambda: self.copy_requested.emit(self.markdown))
        self.copy_btn.hide()
        header.addWidget(self.copy_btn)
        column.addLayout(header)
        self.body = _AutoBrowser()
        self.body.anchorClicked.connect(self._on_anchor)
        column.addWidget(self.body)
        self.sources_host = QWidget()
        self.sources_flow = widgets.FlowLayout(self.sources_host, 6)
        self.sources_host.hide()
        column.addWidget(self.sources_host)
        outer.addLayout(column, 1)

    def _on_anchor(self, url: QUrl) -> None:
        if url.scheme() == "cite":
            self.cite_clicked.emit(int(url.path()))
        elif url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)

    # ── Contenido ─────────────────────────────────────────────────
    def set_question(self, text: str) -> None:
        self.markdown = text
        self.text.setText(text)
        self._paint()

    def stream(self, text: str) -> None:
        """Lo que lleva escrito. Los números de las citas se ponen al terminar, cuando ya se sabe
        qué frase respalda cada una."""
        self.markdown = without_marks(text)
        self._streaming = True
        self._paint()

    def set_answer(self, text: str, citations: list[dict], model: str, meta: dict) -> None:
        self.markdown = text
        self.citations = citations
        self._streaming = False
        self._paint()
        self._show_sources()
        self.model_chip.setText(model_label(model) if model.startswith("gemini") else model)
        self.model_chip.setVisible(bool(model))
        read, written = meta.get("input_tokens", 0), meta.get("output_tokens", 0)
        if read:
            self.model_chip.setToolTip(
                f"{model}\nLeyó {widgets.number(read)} tokens y escribió {widgets.number(written)}."
            )
        label, tone, explanation = MODES.get(meta.get("mode"), ("", "", ""))
        self.mode_chip.setText(" · ".join(filter(None, (label, meta.get("scope")))))
        self.mode_chip.setToolTip(explanation)
        widgets.set_tone(self.mode_chip, tone)
        self.mode_chip.setVisible(bool(label))
        note = ""
        if meta.get("stopped"):
            note = "Detenida"
        elif meta.get("fallback_from"):
            note = f"{model_label(meta['fallback_from'])} no estaba disponible"
        self.note_chip.setText(note)
        self.note_chip.setVisible(bool(note))
        self.copy_btn.show()

    def _paint(self) -> None:
        if self.role == "user":
            self.bubble.setStyleSheet(
                f"QFrame#userBubble {{ background-color: {style.USER_BUBBLE}; border: 1px solid "
                f"{style.BORDER}; border-radius: 14px; }}"
            )
            return
        self.body.setHtml(
            f'<div style="color:{style.TEXT}; font-size:14px;">{self._answer_html() or "&nbsp;"}</div>'
        )

    def _answer_html(self) -> str:
        cursor = f'<span style="color:{style.LINK};">▍</span>' if self._streaming else ""
        numbers = {citation["n"] for citation in self.citations}
        return render_markdown_to_html(self.markdown, numbers) + cursor

    def _show_sources(self) -> None:
        """Un botón por fuente citada, con los números de sus citas."""
        while self.sources_flow.count():
            widget = self.sources_flow.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        by_source: dict[int, list[dict]] = {}
        for citation in self.citations:
            by_source.setdefault(citation["source_id"], []).append(citation)
        for group in list(by_source.values())[:MAX_CHIPS]:
            first = group[0]
            label = source_label(first["source_title"], first["source_type"])
            if len(group) == 1 and first["locator"] and len(first["locator"]) < 18:
                label += f" · {first['locator']}"
            numbers = "".join(f"[{citation['n']}]" for citation in group[:4])
            chip = QPushButton(f"{numbers}{'…' if len(group) > 4 else ''} {label}")
            chip.setProperty("variant", "chip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setToolTip(f"{first['source_title']}\n{first['course_name']}")
            chip.clicked.connect(lambda _=False, number=first["n"]: self.cite_clicked.emit(number))
            self.sources_flow.addWidget(chip)
            chip.show()
        self.sources_host.setVisible(bool(by_source))

    def html(self) -> str:
        return f"<p>{html.escape(self.markdown)}</p>" if self.role == "user" else self._answer_html()


class ChatTranscript(QScrollArea):
    """Conversación: lista vertical de mensajes con desplazamiento que sigue al
    texto mientras se genera."""

    cite_clicked = Signal(object, int)
    suggestion_clicked = Signal(str)
    link_clicked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._host = QWidget()
        self._host.setObjectName("plain")
        self._layout = QVBoxLayout(self._host)
        self._layout.setContentsMargins(4, 6, 10, 6)
        self._layout.setSpacing(18)
        self._layout.addStretch()
        self.setWidget(self._host)
        self._messages: list[MessageWidget] = []
        self._welcome: QWidget | None = None
        self._welcome_html = ""
        self._pinned = True
        self.verticalScrollBar().rangeChanged.connect(self._follow)
        self.verticalScrollBar().valueChanged.connect(self._track)
        self.setMinimumHeight(200)

    def _track(self, value: int) -> None:
        bar = self.verticalScrollBar()
        self._pinned = value >= bar.maximum() - 60

    def _follow(self, _minimum: int, maximum: int) -> None:
        if self._pinned:
            self.verticalScrollBar().setValue(maximum)

    def scroll_to_end(self) -> None:
        self._pinned = True
        bar = self.verticalScrollBar()
        QTimer.singleShot(0, bar, lambda: bar.setValue(bar.maximum()))

    def clear(self) -> None:
        for widget in [*self._messages, self._welcome]:
            if widget is not None:
                self._layout.removeWidget(widget)
                widget.hide()
                widget.deleteLater()
        self._messages = []
        self._welcome = None
        self._welcome_html = ""

    def show_welcome(self, title: str, body_html: str, suggestions: list[str], tone_note: tuple[str, str] | None) -> None:
        self.clear()
        box = QWidget()
        box.setObjectName("plain")
        row = QHBoxLayout(box)
        row.setContentsMargins(12, 12, 12, 10)
        column = QWidget()
        column.setObjectName("plain")
        column.setMaximumWidth(640)
        row.addStretch(1)
        row.addWidget(column, 20)
        row.addStretch(1)
        lay = QVBoxLayout(column)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(widgets.icon_badge("sparkles", "LINK", 48), 0, Qt.AlignmentFlag.AlignHCenter)
        head = QLabel(title)
        head.setObjectName("h1")
        head.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.setWordWrap(True)
        lay.addWidget(head)
        body = QLabel(body_html)
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setObjectName("muted")
        body.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body.setWordWrap(True)
        body.setOpenExternalLinks(False)
        body.linkActivated.connect(self.link_clicked.emit)
        lay.addWidget(body)
        if tone_note:
            banner = widgets.Banner(tone_note[1], tone_note[0])
            banner.label.setTextFormat(Qt.TextFormat.PlainText)
            lay.addWidget(banner)
        if suggestions:
            lay.addSpacing(6)
            for suggestion in suggestions:
                chip = QPushButton(suggestion)
                chip.setProperty("variant", "secondary")
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.setStyleSheet("text-align: left; padding: 9px 14px;")
                widgets.set_icon(chip, "message-square", "FAINT", 15)
                chip.clicked.connect(lambda _=False, s=suggestion: self.suggestion_clicked.emit(s))
                lay.addWidget(chip)
        self._welcome = box
        self._welcome_html = f"<h3>{html.escape(title)}</h3>{body_html}" + (
            f"<p>{html.escape(tone_note[1])}</p>" if tone_note else ""
        )
        self._layout.insertWidget(0, box)
        box.show()
        self._pinned = False
        bar = self.verticalScrollBar()
        QTimer.singleShot(0, bar, lambda: bar.setValue(0))

    def _drop_welcome(self) -> None:
        if self._welcome is not None:
            self._layout.removeWidget(self._welcome)
            self._welcome.hide()
            self._welcome.deleteLater()
            self._welcome = None
            self._welcome_html = ""

    def add_message(self, role: str) -> MessageWidget:
        if self._welcome is not None:
            self._pinned = True
        self._drop_welcome()
        widget = MessageWidget(role)
        widget.cite_clicked.connect(lambda n, w=widget: self.cite_clicked.emit(w, n))
        widget.copy_requested.connect(lambda text: QApplication.clipboard().setText(text))
        self._layout.insertWidget(self._layout.count() - 1, widget)
        widget.show()
        self._messages.append(widget)
        return widget

    def remove_message(self, widget: MessageWidget | None) -> None:
        if widget is not None and widget in self._messages:
            self._messages.remove(widget)
            self._layout.removeWidget(widget)
            widget.hide()
            widget.deleteLater()

    def messages(self) -> list[MessageWidget]:
        return list(self._messages)

    def toHtml(self) -> str:
        return self._welcome_html + "\n".join(
            f'<div class="{m.role}">{m.html()}</div>' for m in self._messages
        )

    def toPlainText(self) -> str:
        return "\n\n".join(m.markdown for m in self._messages)
