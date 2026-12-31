"""Las páginas de la ventana: una a la vista y las demás ocultas."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSize
from PySide6.QtWidgets import QWidget


class PageStack(QWidget):
    """Pide el alto que necesita la página a la vista con ese ancho, contando los textos de varias
    líneas. ``QStackedWidget`` pide el de la página más alta, aunque esté oculta."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pages: list[QWidget] = []
        self._current = 0

    def add(self, page: QWidget) -> None:
        page.setParent(self)
        page.setVisible(not self._pages)
        self._pages.append(page)

    def page(self) -> QWidget:
        return self._pages[self._current]

    def index(self) -> int:
        return self._current

    def show_page(self, index: int) -> None:
        previous = self.page()
        self._current = index
        self.page().setGeometry(self.rect())
        if previous is not self.page():
            previous.hide()
        self.page().show()
        self.updateGeometry()

    # ── Tamaño ────────────────────────────────────────────────────
    def sizeHint(self) -> QSize:
        return self.page().sizeHint()

    def minimumSizeHint(self) -> QSize:
        return self.page().minimumSizeHint()

    def hasHeightForWidth(self) -> bool:
        return self.page().hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:
        return self.page().layout().totalMinimumHeightForWidth(width)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.page().setGeometry(self.rect())

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.LayoutRequest:  # cambió algo dentro de la página
            self.updateGeometry()
        return super().event(event)
