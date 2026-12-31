"""Tarjetas y simulacros: repasar, calificar, repetir y exportar."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import test_hardening as base
from PySide6.QtWidgets import QFileDialog

from zoom2txt import study
from zoom2txt.gui.study_dialogs import FlashcardsDialog, QuizDialog, StudySetupDialog
from zoom2txt.storage import StateStore

CITATION = {"n": 1, "source_title": "Datos_Semana02", "source_type": "transcript", "locator": "min 12"}


def cards(count: int = 3) -> study.StudyResult:
    return study.StudyResult(
        kind="flashcards",
        tool="flashcards",
        title="Mazo",
        items=[{"front": f"P{i}", "back": f"R{i}", "source": int(i == 0)} for i in range(count)],
        citations=[CITATION],
    )


def quiz() -> study.StudyResult:
    return study.StudyResult(
        kind="quiz",
        tool="quiz",
        title="Examen",
        items=[
            {
                "question": "2+2",
                "options": ["3", "4", "5", "6"],
                "answer": 1,
                "explanation": "Suma.",
                "source": 1,
            },
            {
                "question": "3+3",
                "options": ["6", "7", "8", "9"],
                "answer": 0,
                "explanation": "",
                "source": 0,
            },
        ],
        citations=[CITATION],
    )


class DialogTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp

    def tearDown(self):
        self.doCleanups()
        base.HardeningTests.tearDown(self)

    def keep(self, dialog):
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        return dialog

    def save_to(self, name: str):
        """Lo que se elige en la ventana de guardar."""
        self.target = self.root / name
        return patch.object(QFileDialog, "getSaveFileName", return_value=(str(self.target), ""))

    def test_cards_are_turned_marked_and_the_missed_ones_repeated(self):
        deck = self.keep(FlashcardsDialog(cards()))
        self.assertEqual((deck.text.text(), deck.counter.text()), ("P0", "1 / 3"))
        deck.flip()
        self.assertEqual(deck.text.text(), "R0")
        self.assertIn("min 12", deck.source.text())
        deck.known_btn.click()
        self.assertEqual((deck.text.text(), deck.counter.text()), ("P1", "2 / 3"))
        deck.missed_btn.click()
        self.assertIn("1 sabidas · 1 por repasar", deck.summary.text())

    def test_a_quiz_is_graded_and_its_best_score_saved(self):
        store = StateStore(self.s)
        exam = quiz()
        study.save_deck(store, exam, "c1")
        dialog = self.keep(QuizDialog(exam, store))
        self.assertFalse(dialog.next_btn.isEnabled())
        dialog.choose(1)
        dialog.choose(2)  # ya respondida: se ignora
        self.assertEqual(dialog.feedback.tone(), "success")
        dialog.next_btn.click()
        dialog.choose(3)
        self.assertEqual(dialog.feedback.tone(), "error")
        self.assertIn("La respuesta es A", dialog.feedback.text())
        dialog.next_btn.click()
        self.assertEqual((dialog.score(), dialog.pages.currentIndex()), ((1, 2), 1))
        (deck,) = study.list_decks(store, "quiz")
        self.assertEqual([(a["score"], a["total"]) for a in deck["attempts"]], [(1, 2)])
        self.assertEqual(study.result_from_deck(deck), exam)  # se repite sin volver a pedirlo
        dialog.retry_btn.click()
        self.assertEqual(dialog.pages.currentIndex(), 0)

    def test_both_can_be_taken_to_other_apps(self):
        deck = self.keep(FlashcardsDialog(cards(2)))
        with self.save_to("mazo.csv"):
            deck._export()
        self.assertEqual(self.target.read_text(encoding="utf-8-sig"), "P0,R0\nP1,R1\n")
        dialog = self.keep(QuizDialog(quiz()))
        dialog.choose(3)
        with self.save_to("examen.md"):
            dialog._export()
        text = self.target.read_text(encoding="utf-8")
        for part in ("# Simulacro — Examen", "- [x] B) 4", "- [ ] D) 6  ← tu respuesta", "> Suma."):
            self.assertIn(part, text)

    def test_the_setup_starts_with_the_topic_already_written(self):
        setup = self.keep(StudySetupDialog(study.TOOLS["quiz"], 3, "la mediana"))
        self.assertEqual(setup.values(), (study.TOOLS["quiz"].default_count, "la mediana"))


if __name__ == "__main__":
    unittest.main()
