"""La conversación con el asistente: mensajes, citas y cuadro para escribir."""

from __future__ import annotations

import html

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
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

from zoom2txt.ai_models import model_label
from zoom2txt.gui import style, widgets
from zoom2txt.gui.markdown import render_markdown_to_html
from zoom2txt.library import friendly_title

SOURCE_BADGES = {
    "transcript": ("captions", "Clase"),
    "pdf": ("file-text", "PDF"),
    "pptx": ("layers", "PPTX"),
    "docx": ("file-text", "DOCX"),
    "txt": ("file-text", "TXT"),
}
MODE_LABELS = {
    "full": ("Fuentes completas", "success"),
    "retrieval": ("Fragmentos relevantes", "info"),
    "sample": ("Muestra de todas las fuentes", "info"),
    "general": ("Conocimiento general", "warning"),
    "none": ("Sin fuentes", "warning"),
}


class ChatInputEdit(QPlainTextEdit):
    """Entrada que envía con Enter, salta de línea con Mayús+Enter y crece
    con el texto hasta seis líneas."""

    def __init__(self, on_submit, parent=None):
        super().__init__(parent)
        self._on_submit = on_submit
        self.setObjectName("composer")
        self.setPlaceholderText("Pregunta sobre tus clases o materiales…")
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.textChanged.connect(self._fit)
        self._fit()

    def _fit(self) -> None:
        # En QPlainTextEdit la «altura» del documento es su número de líneas visuales.
        visual = max(2, min(6, int(self.document().size().height())))
        self.setFixedHeight(self.fontMetrics().lineSpacing() * visual + 14)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                event.accept()
                self._on_submit()
                return
        super().keyPressEvent(event)


class SourcePeekDialog(QDialog):
    """Muestra el pasaje exacto detrás de una cita y permite abrir la fuente."""

    open_reader = Signal(dict)

    def __init__(self, citation: dict, parent=None):
        super().__init__(parent)
        self.citation = citation
        self.setWindowTitle("Fuente citada")
        self.resize(640, 460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(10)
        head = QHBoxLayout()
        head.setSpacing(12)
        icon_name, kind = SOURCE_BADGES.get(citation.get("source_type", ""), ("file-text", "Fuente"))
        head.addWidget(widgets.icon_badge(icon_name, "LINK", 38), 0, Qt.AlignmentFlag.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel(f"[{citation.get('n', '·')}] {citation.get('source_title', 'Fuente')}")
        title.setObjectName("h2")
        title.setWordWrap(True)
        title.setTextFormat(Qt.TextFormat.PlainText)
        meta = " · ".join(
            x for x in (kind, citation.get("course_name", ""), citation.get("locator", "")) if x
        )
        sub = QLabel(meta)
        sub.setObjectName("muted")
        sub.setWordWrap(True)
        titles.addWidget(title)
        titles.addWidget(sub)
        head.addLayout(titles, 1)
        lay.addLayout(head)
        body = QTextBrowser()
        body.setObjectName("reader")
        snippet = str(citation.get("snippet", "")).strip()
        body.setPlainText(
            (snippet + (" …" if len(snippet) >= 690 else ""))
            or "El pasaje no se guardó con este mensaje. Abre la fuente para leerla completa."
        )
        lay.addWidget(body, 1)
        row = QHBoxLayout()
        note = QLabel(
            "Inicio del pasaje entregado al modelo." if not citation.get("whole") else "Inicio de la fuente."
        )
        note.setObjectName("faint")
        row.addWidget(note, 1)
        open_btn = widgets.button("Abrir en el lector", "book-open", "primary")
        open_btn.clicked.connect(self._open)
        open_btn.setEnabled(bool(citation.get("path") or citation.get("source_id")))
        close_btn = widgets.button("Cerrar", None, "secondary")
        close_btn.clicked.connect(self.reject)
        row.addWidget(close_btn)
        row.addWidget(open_btn)
        lay.addLayout(row)

    def _open(self) -> None:
        self.open_reader.emit(self.citation)
        self.accept()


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
        self._markdown = ""
        self._citations: list[dict] = []
        self._html = ""
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        if role == "user":
            outer.addStretch(1)
            self.bubble = QFrame()
            self.bubble.setObjectName("userBubble")
            bubble_lay = QVBoxLayout(self.bubble)
            bubble_lay.setContentsMargins(14, 10, 14, 10)
            self.text = QLabel("")
            self.text.setWordWrap(True)
            self.text.setTextFormat(Qt.TextFormat.PlainText)
            self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            bubble_lay.addWidget(self.text)
            outer.addWidget(self.bubble, 5)
            self._restyle()
            style.on_theme_change(self._restyle)
            return
        outer.addWidget(widgets.icon_badge("sparkles", "LINK", 30), 0, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout()
        column.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(8)
        name = QLabel("Asistente")
        name.setObjectName("h3")
        header.addWidget(name)
        self.model_chip = widgets.chip("")
        self.model_chip.hide()
        self.mode_chip = widgets.chip("")
        self.mode_chip.hide()
        self.note_chip = widgets.chip("", "warning")
        self.note_chip.hide()
        header.addWidget(self.model_chip)
        header.addWidget(self.mode_chip)
        header.addWidget(self.note_chip)
        header.addStretch()
        column.addLayout(header)
        self.body = _AutoBrowser()
        self.body.anchorClicked.connect(self._on_anchor)
        column.addWidget(self.body)
        self.sources_host = QWidget()
        self.sources_flow = widgets.FlowLayout(self.sources_host, 6)
        self.sources_host.hide()
        column.addWidget(self.sources_host)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(2)
        self.copy_btn = widgets.icon_button("copy", "Copiar respuesta", "FAINT", 15)
        self.copy_btn.clicked.connect(lambda: self.copy_requested.emit(self._markdown))
        self.usage = QLabel("")
        self.usage.setObjectName("faint")
        self.actions.addWidget(self.copy_btn)
        self.actions.addWidget(self.usage)
        self.actions.addStretch()
        self.actions_host = QWidget()
        self.actions_host.setLayout(self.actions)
        self.actions_host.hide()
        column.addWidget(self.actions_host)
        outer.addLayout(column, 1)
        style.on_theme_change(self._rerender)

    def _restyle(self) -> None:
        self.bubble.setStyleSheet(
            f"QFrame#userBubble {{ background-color: {style.USER_BUBBLE}; border: 1px solid "
            f"{style.BORDER}; border-radius: 14px; }}"
        )

    def _on_anchor(self, url: QUrl) -> None:
        if url.scheme() == "cite":
            try:
                self.cite_clicked.emit(int(url.path() or url.toString().split(":", 1)[1]))
            except (ValueError, IndexError):
                pass
        elif url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def set_user_text(self, text: str) -> None:
        self._markdown = text
        self.text.setText(text)
        self._html = "<p>" + html.escape(text) + "</p>"

    def set_markdown(self, markdown: str, citations: list[dict] | None = None, streaming: bool = False) -> None:
        self._markdown = markdown
        if citations is not None:
            self._citations = citations
        self._rerender(streaming)

    def _rerender(self, streaming: bool = False) -> None:
        if self.role == "user":
            return
        valid = {int(c["n"]) for c in self._citations if c.get("n")} if self._citations else None
        if streaming:
            valid = None
        body = render_markdown_to_html(self._markdown, valid)
        if streaming:
            body += f'<span style="color:{style.LINK};">▍</span>'
        self._html = body
        self.body.setHtml(
            f'<div style="color:{style.TEXT}; font-size:14px;">{body or "&nbsp;"}</div>'
        )

    def set_meta(
        self, model: str = "", mode: str = "", note: str = "", usage: str = "", finished: bool = True
    ) -> None:
        if self.role == "user":
            return
        self.model_chip.setText(model_label(model) if model.startswith("gemini") else model)
        self.model_chip.setVisible(bool(model))
        label, tone = MODE_LABELS.get(mode, ("", ""))
        self.mode_chip.setText(label)
        widgets.set_tone(self.mode_chip, tone)
        self.mode_chip.setVisible(bool(label))
        self.note_chip.setText(note)
        self.note_chip.setVisible(bool(note))
        self.usage.setText(usage)
        self.actions_host.setVisible(finished)

    def set_sources(self, citations: list[dict]) -> None:
        if self.role == "user":
            return
        self._citations = citations
        while self.sources_flow.count():
            item = self.sources_flow.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        numbered = [c for c in citations if c.get("n")]
        for citation in numbered[:14]:
            title = str(citation.get("source_title", "Fuente"))
            short = friendly_title(title, is_class=citation.get("source_type") == "transcript")
            short = short if len(short) <= 34 else short[:32] + "…"
            where = citation.get("locator", "")
            chip = QPushButton(f"{citation['n']} · {short}" + (f" · {where}" if where and len(where) < 18 else ""))
            chip.setProperty("variant", "chip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setToolTip(f"{title}\n{citation.get('course_name', '')}\n{where}".strip())
            chip.clicked.connect(lambda _=False, n=int(citation["n"]): self.cite_clicked.emit(n))
            self.sources_flow.addWidget(chip)
            chip.show()
        self.sources_host.setVisible(bool(numbered))

    def citation(self, number: int) -> dict | None:
        return next((c for c in self._citations if c.get("n") == number), None)

    def html(self) -> str:
        return self._html

    def markdown(self) -> str:
        return self._markdown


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
        QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(self.verticalScrollBar().maximum()))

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
        row.setContentsMargins(12, 26, 12, 10)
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
        QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(0))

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
        return "\n\n".join(m.markdown() for m in self._messages)
