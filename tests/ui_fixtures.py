"""Clases sintéticas, dobles de los hilos y una ventana sin temporizadores ni bandeja."""

import time
from contextlib import contextmanager
from unittest.mock import Mock, patch

import test_hardening as base
from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal

from zoom2txt.blackboard.registry import recording_key
from zoom2txt.gui.health_view import HealthView
from zoom2txt.gui.main_window import MainWindow
from zoom2txt.workflow import WorkLedger


def class_item(number=1, course="curso-prueba", name="Curso de prueba"):
    meeting = f"reunion-{number}"
    return {
        "course_id": course,
        "course_name": name,
        "meeting_id": meeting,
        "job_key": recording_key(course, meeting),
        "name": f"Clase de prueba {number}",
        "start_time": f"2026-04-{number:02d} 17:00:00",
    }


def save_inventory(settings, items):
    """Guarda estas clases como si una búsqueda las hubiera encontrado."""
    ledger = WorkLedger(settings)
    courses = {item["course_id"]: item["course_name"] for item in items}
    ledger.remember_courses([{"id": cid, "name": name} for cid, name in courses.items()])
    for cid, name in courses.items():
        ledger.remember_course(cid, name, [item for item in items if item["course_id"] == cid])


def observe(signal):
    """Lista con cada emisión de la señal, también las que salen de otro hilo."""
    events = []
    signal.connect(lambda *args: events.append(args), Qt.ConnectionType.DirectConnection)
    return events


def wait_until(condition, seconds=10):
    """Atiende la ventana hasta que se cumpla la condición. Devuelve si se cumplió."""
    until = time.monotonic() + seconds
    while not condition() and time.monotonic() < until:
        base.APP.processEvents()
        time.sleep(0.01)
    return bool(condition())


class FakeQueueWorker(QObject):
    """El hilo de la cola visto desde fuera: la prueba emite sus señales a mano."""

    log = Signal(str)
    stage = Signal(int)
    progress = Signal(int, float, str)
    item_started = Signal(int)
    item_finished = Signal(int, str, str)
    waiting = Signal(int, str)
    quota_paused = Signal(list, float)
    login_needed = Signal(list)
    all_done = Signal(int, int)

    def __init__(self, items, settings, parent=None):
        super().__init__(parent)
        self.items, self.settings = list(items), settings
        self.accepting = True
        self.calls = []

    def start(self):
        self.calls.append("start")

    def cancel(self):
        self.calls.append("cancel")

    def retry_now(self):
        self.calls.append("retry_now")

    def skip(self, index):
        self.calls.append(("skip", index))

    def wait(self, *_):
        return True

    def enqueue(self, items):
        if self.accepting:
            self.items.extend(items)
        return self.accepting

    def finish(self, index, state="done", text=""):
        self.item_started.emit(index)
        self.item_finished.emit(index, state, text)


def without_tray(window):
    window.tray, window._tray_queue = Mock(), Mock()


@contextmanager
def window_for(settings):
    """La ventana real, sin arranque automático, sin bandeja y sin revisar Estado."""
    with (
        patch.object(HealthView, "refresh"),
        patch.object(MainWindow, "_setup_tray", without_tray),
        patch.object(QTimer, "singleShot"),
    ):
        window = MainWindow(settings)
        window.queue._make_worker = FakeQueueWorker
        try:
            yield window
        finally:
            window.hide()
            for timer in window.findChildren(QTimer):
                timer.stop()
            window._stop_all()
            for thread in window.findChildren(QThread):
                thread.wait(10_000)  # Qt termina el proceso si se borra un hilo en marcha
            window.deleteLater()
