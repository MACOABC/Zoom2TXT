"""Rehace las imágenes de ``docs/images`` con la demostración: cursos inventados y sin conexión."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["ZOOM2TXT_DATA_DIR"] = tempfile.mkdtemp(prefix="zoom2txt-capturas-")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from zoom2txt import class_cards
from zoom2txt.demo import DemoMainWindow, demo_settings
from zoom2txt.gui import style
from zoom2txt.gui.main_window import PAGE_ASSISTANT, PAGE_CLASSES, PAGE_HOME
from zoom2txt.gui.reader_dialog import ReaderDialog

IMAGES = ROOT / "docs" / "images"
QUESTION = "¿Qué entra en el examen parcial?"


def settle(seconds: float = 0.4, until=lambda: False) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        QApplication.processEvents()
        time.sleep(0.01)


def save(widget, name: str) -> Path:
    settle()
    path = IMAGES / f"demo-{name}.png"
    if not widget.grab().save(str(path)):
        raise RuntimeError(f"No se pudo crear {path.name}")
    return path


def class_with_deadline(store) -> tuple[dict, dict]:
    """Una clase cuya ficha tiene una entrega o un examen con fecha."""
    for source in store.list_knowledge_sources(all_courses=True):
        card = class_cards.find(store, source["file_path"])
        if card and any(notice["kind"] == "examen" for notice in card["notices"]):
            return source, card
    raise RuntimeError("La demostración no tiene ninguna ficha con fecha")


def main() -> int:
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication([])
    style.apply_theme(app, "dark")
    window = DemoMainWindow(demo_settings())
    window.resize(1366, 820)
    window.show()
    window.navigate(PAGE_HOME)
    frames = [save(window, "home")]

    assistant = window.assistant
    source, card = class_with_deadline(assistant.store)
    quote = next(notice["quote"] for notice in card["notices"] if notice["kind"] == "examen")
    reader = ReaderDialog(
        Path(source["file_path"]),
        store=assistant.store,
        ai=assistant.ai,
        parent=window,
        quote=quote,
    )
    reader.resize(1180, 700)
    reader.show()
    save(reader, "reader")
    reader.close()

    window.navigate(PAGE_ASSISTANT)
    settle()
    assistant._ask(QUESTION, QUESTION)
    settle(20, until=lambda: not assistant.generating())
    frames.append(save(window, "assistant"))

    window.navigate(PAGE_CLASSES)
    window.dock.set_expanded(True)
    window.start_items(window.classes.selected())
    settle(6.5)  # la primera clase ya se está transcribiendo
    frames.insert(1, save(window, "queue"))

    images = [Image.open(path).convert("RGB") for path in frames]
    small = [image.resize((960, image.height * 960 // image.width)) for image in images]
    small = [image.quantize(128, dither=Image.Dither.NONE) for image in small]
    small[0].save(
        IMAGES / "demo-flow.gif", save_all=True, append_images=small[1:], duration=2600, loop=0,
        optimize=True,
    )  # fmt: skip
    window.close()
    print("Imágenes rehechas en docs/images")
    sys.stdout.flush()
    os._exit(0)  # los hilos de la demostración no tienen nada que guardar


if __name__ == "__main__":
    raise SystemExit(main())
