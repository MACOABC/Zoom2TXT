"""Clases sintéticas y ventanas Qt sin temporizadores de arranque ni bandeja."""

from contextlib import contextmanager
from unittest.mock import patch

from PySide6.QtCore import QTimer

from zoom2txt.blackboard.registry import recording_key
from zoom2txt.gui.health_view import HealthView
from zoom2txt.gui.main_window import MainWindow
from zoom2txt.workflow import WorkLedger


def class_item(number=1):
    course, meeting = "curso-prueba", f"reunion-{number}"
    return {
        "course_id": course,
        "course_name": "Curso de prueba",
        "meeting_id": meeting,
        "job_key": recording_key(course, meeting),
        "name": f"Clase de prueba {number}",
        "start_time": f"2026-04-{number:02d}",
        "play_url": "",
    }


def save_inventory(settings, items):
    ledger = WorkLedger(settings)
    item = items[0]
    ledger.remember_courses([{"id": item["course_id"], "name": item["course_name"]}])
    ledger.remember_course(item["course_id"], item["course_name"], items)


@contextmanager
def window_for(settings):
    with (
        patch.object(MainWindow, "_load_saved_work"),
        patch.object(HealthView, "refresh"),
        patch.object(MainWindow, "_setup_tray"),
        patch.object(QTimer, "singleShot"),
    ):
        window = MainWindow(settings)
        try:
            yield window
        finally:
            window.hide()
            for timer in window.findChildren(QTimer):
                timer.stop()
            window.deleteLater()
