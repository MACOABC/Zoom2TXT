"""De qué clases habla una pregunta y si pide un panorama o un dato."""

from __future__ import annotations

import unittest

from zoom2txt.question_scope import is_broad, parse_question, source_date, with_previous


class ParseTests(unittest.TestCase):
    def test_questions(self):
        cases = {
            "hablame de la clases de semana 10 ,11 y 12": ([10, 11, 12], [], 0),
            "resume de la semana 3 a la 5": ([3, 4, 5], [], 0),
            "semanas 1-3 y 8": ([1, 2, 3, 8], [], 0),
            "¿Qué se vio en la semana diez?": ([10], [], 0),
            "la primera semana": ([1], [], 0),
            "S9 y S10": ([9, 10], [], 0),
            "resume la clase de S7": ([7], [], 0),
            "¿Qué vimos en la última clase?": ([], [], 1),
            "resume las últimas 3 clases": ([], [], 3),
            "la clase del 24 de noviembre": ([], [(11, 24)], 0),
            "clase del 24/11": ([], [(11, 24)], 0),
            # No son semanas del curso.
            "¿qué es S3 de AWS?": ([], [], 0),
            "en 2 semanas es el examen": ([], [], 0),
            "¿Cuántas semanas dura el proyecto?": ([], [], 0),
            "dame 5 ejemplos de regresión": ([], [], 0),
        }
        for question, expected in cases.items():
            scope = parse_question(question)
            self.assertEqual((scope.weeks, scope.days, scope.latest), expected, question)
            self.assertEqual(bool(scope), any(expected), question)

    def test_labels_and_dates(self):
        self.assertEqual(parse_question("semanas 10, 11 y 12").label, "semanas 10, 11 y 12")
        self.assertEqual(parse_question("clase del 4/11").label, "clase del 04/11")
        self.assertIsNone(source_date({"title": "Clase_2026-13-40"}))

    def test_a_follow_up_is_read_with_the_previous_question(self):
        history = [
            {"role": "user", "content": "Explica la varianza"},
            {"role": "assistant", "content": "Mide la dispersión."},
        ]
        self.assertIn("varianza", with_previous("¿y eso cómo se calcula?", history))
        alone = "¿Qué diferencia hay entre covarianza y correlación de Pearson?"
        self.assertEqual(with_previous(alone, history), alone)
        self.assertEqual(with_previous("hola", []), "hola")

    def test_an_overview_is_told_apart_from_a_fact(self):
        for question in (
            "Resume las semanas 10 a 12",
            "¿Cuáles fueron las ideas principales?",
            "Hazme un resumen de la última clase",
            "¿Qué temas vimos en noviembre?",
        ):
            self.assertTrue(is_broad(question), question)
        for question in (
            "¿Qué es la varianza?",
            "¿Qué dijo el profesor sobre el examen parcial?",
            "Resume la regresión logística",
        ):
            self.assertFalse(is_broad(question), question)


if __name__ == "__main__":
    unittest.main()
