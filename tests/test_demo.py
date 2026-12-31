"""La demostración usa la app de verdad y no toca ningún servicio ni dato real."""

import unittest
from unittest.mock import patch

import test_hardening as base
from PySide6.QtCore import QThread
from ui_fixtures import wait_until, without_tray

from zoom2txt import demo
from zoom2txt.gui.class_card import AgendaRow
from zoom2txt.gui.main_window import (
    PAGE_ASSISTANT,
    PAGE_CLASSES,
    PAGE_HEALTH,
    PAGE_HOME,
    PAGE_LIBRARY,
    PAGE_MANUAL,
    PAGE_MATERIAL,
    MainWindow,
)
from zoom2txt.storage import file_ok


class DemoTests(unittest.TestCase):
    def tearDown(self):
        self.doCleanups()  # la ventana y sus hilos terminan antes de borrar la carpeta
        base.HardeningTests.tearDown(self)

    def setUp(self):
        base.HardeningTests.setUp(self)
        self.s.blackboard_url = demo.demo_settings().blackboard_url
        fast = tuple((0.01, detail) for _, detail in demo.STEPS)
        for change in (
            patch.multiple(demo, SCAN_SECONDS=0.01, STEPS=fast, TICKS=2, TYPING_SECONDS=0),
            patch.object(MainWindow, "_setup_tray", without_tray),
        ):
            change.start()
            self.addCleanup(change.stop)

    def window(self):
        window = demo.DemoMainWindow(self.s)
        self.addCleanup(self.close, window)
        return window

    @staticmethod
    def close(window):
        window.hide()
        window._stop_all()
        for thread in window.findChildren(QThread):
            thread.wait(10_000)  # Qt termina el proceso si se borra un hilo en marcha
        window.deleteLater()
        base.APP.processEvents()

    def test_every_course_and_class_is_made_up(self):
        rows = demo.demo_recordings()
        self.assertEqual(len(rows), 15)
        self.assertTrue(all(row["course_id"].startswith("demo-course-") for row in rows))
        self.assertTrue(all("DEMO-" in row["course_name"] for row in rows))
        self.assertFalse(any("play_url" in row for row in rows))
        self.assertTrue(demo.demo_settings().blackboard_url.endswith(".example.invalid"))

    def test_it_opens_full_and_without_the_pages_that_need_accounts(self):
        window = self.window()
        self.assertEqual(window.classes.table.rowCount(), 4)
        self.assertIn("inventados", window.home.setup_banner.label.text())
        self.assertFalse(window.settings_btn.isEnabled())
        for page in (PAGE_MANUAL, PAGE_MATERIAL, PAGE_HEALTH):
            self.assertFalse(window.nav[page].isEnabled())
        for page in (PAGE_HOME, PAGE_LIBRARY, PAGE_ASSISTANT):
            self.assertTrue(window.nav[page].isEnabled())
            window.navigate(page)
        self.assertTrue(wait_until(lambda: window.library.table.rowCount() == 11))

    def test_every_class_has_its_card_and_the_agenda_is_full(self):
        window = self.window()
        self.assertEqual(len(window.assistant.store.list("class_card")), 11)
        rows = window.home.agenda_card.findChildren(AgendaRow)
        self.assertEqual(sum(not row.isHidden() for row in rows), 4)
        window.navigate(PAGE_LIBRARY)
        self.assertTrue(wait_until(lambda: not window.library.busy()))
        base.APP.processEvents()
        self.assertTrue(window.library.cards_banner.isHidden())
        source = window.assistant.store.list_knowledge_sources("demo-course-2")[0]
        self.assertEqual(window.assistant.ai.make_card(source)["model"], "demostración")

    def test_the_real_queue_finishes_the_pending_classes(self):
        window = self.window()
        window.classes.start_btn.click()
        self.assertTrue(wait_until(lambda: window.queue.entries and not window.queue.running(), 20))
        self.assertEqual([entry.state for entry in window.queue.entries], ["done"] * 4)
        self.assertTrue(all(file_ok(entry.txt) for entry in window.queue.entries))
        window.navigate(PAGE_CLASSES)
        self.assertEqual(window.classes.table.rowCount(), 0)

    def test_searching_again_finds_nothing_new_without_a_connection(self):
        window = self.window()
        window.scan_classes()
        self.assertTrue(wait_until(lambda: not window.classes.busy()))
        self.assertTrue(window.classes.banner.isHidden())
        self.assertEqual(window.classes.table.rowCount(), 4)

    def test_the_assistant_answers_with_real_citations(self):
        window = self.window()
        window.navigate(PAGE_ASSISTANT)
        assistant = window.assistant

        def ask(question):
            assistant.composer.set_text(question)
            assistant.composer.send_btn.click()
            self.assertTrue(wait_until(lambda: assistant._question is None))
            return assistant.messages()[-1]

        assistant.course_combo.setCurrentIndex(assistant.course_combo.findData("demo-course-1"))
        reply = ask("¿Qué dice la regla de dependencia?")
        self.assertTrue(reply["content"].startswith("Así se ve una respuesta con sus citas"))
        self.assertIn("solo puede apuntar hacia adentro", reply["content"])
        cited = reply["citations"][0]
        self.assertIn("Semana02", cited["source_title"])
        self.assertIn(f"[{cited['n']}]", reply["content"])
        self.assertIn("Ninguna frase", ask("zzzz xxxx")["content"])


if __name__ == "__main__":
    unittest.main()
