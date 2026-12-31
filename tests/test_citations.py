"""Cada número de una respuesta lleva a la frase exacta que la respalda."""

from __future__ import annotations

import unittest

from zoom2txt.citations import cite, cite_item, without_marks
from zoom2txt.context import Passage

CLASS = """[0:35] Buenas tardes. ¿Me escuchan? La regla de dependencia dice que el código solo apunta \
hacia adentro, hacia el dominio.

[0:36] El examen parcial es el martes 5 de octubre y entra hasta la semana 7. Traigan calculadora."""
SLIDES = "Un puerto es una interfaz que define el dominio. Un adaptador la implementa."


def passage(number: int, text: str, kind: str = "transcript", **metadata) -> Passage:
    source = {
        "id": 10 + number,
        "course_id": "c1",
        "course_name": "Arquitectura",
        "source_type": kind,
        "title": f"Fuente {number}",
        "file_path": f"D:/fuente{number}.txt",
    }
    return Passage(number, source, text, metadata)


PASSAGES = [
    passage(1, CLASS, approx_minute=35, exact_minute=True),
    passage(2, SLIDES, "pptx", slide=4),
]


class CitationTests(unittest.TestCase):
    def test_each_claim_gets_its_own_sentence(self):
        text, citations = cite(
            "El código apunta al dominio [1]. El parcial es el 5 de octubre [1]. Un adaptador "
            "implementa el puerto [2].",
            PASSAGES,
        )
        self.assertEqual(
            text,
            "El código apunta al dominio [1]. El parcial es el 5 de octubre [2]. Un adaptador "
            "implementa el puerto [3].",
        )
        rule, exam, adapter = citations
        self.assertTrue(rule["quote"].startswith("La regla de dependencia dice"))
        self.assertTrue(exam["quote"].startswith("El examen parcial es el martes 5"))
        self.assertIn("Un adaptador la implementa.", adapter["quote"])
        self.assertEqual([c["locator"] for c in citations], ["min 35", "min 36", "diap. 4"])
        self.assertEqual([c["n"] for c in citations], [1, 2, 3])
        self.assertEqual((exam["source_id"], exam["path"]), (11, "D:/fuente1.txt"))
        for citation in citations:
            self.assertIn(citation["quote"], citation["snippet"])

    def test_the_same_sentence_keeps_its_number(self):
        text, citations = cite(
            "La dependencia apunta hacia adentro [1]. Repito: el código apunta hacia adentro [1].",
            PASSAGES,
        )
        self.assertEqual(text.count("[1]"), 2)
        self.assertEqual(len(citations), 1)

    def test_numbers_that_do_not_exist_disappear(self):
        text, citations = cite("Dato real [2]. Dato inventado [9]. Mixto [2, 9].", PASSAGES)
        self.assertNotIn("9", text)
        self.assertIn("Dato inventado.", text)
        self.assertEqual({c["source_id"] for c in citations}, {12})
        self.assertEqual(cite("Sin citas.", PASSAGES), ("Sin citas.", []))
        self.assertEqual(cite("Con número [1].", []), ("Con número.", []))

    def test_several_numbers_together(self):
        for written in ("[1][2]", "[1, 2]", "[1-2]", "[1 y 2]", "[1; 2]"):
            text, citations = cite(f"El dominio define la interfaz {written}.", PASSAGES)
            self.assertEqual(text, "El dominio define la interfaz [1][2].", written)
            self.assertEqual([c["source_id"] for c in citations], [11, 12], written)

    def test_code_is_not_a_citation(self):
        answer = "Usa `lista[1]` así:\n\n```python\nprint(datos[2])\n```\n\nEl dominio manda [1]."
        text, citations = cite(answer, PASSAGES)
        self.assertEqual(text, answer)
        self.assertEqual(len(citations), 1)

    def test_a_very_short_claim_is_placed_by_what_comes_before_it(self):
        spoken = passage(1, "La tarea es obligatoria. El proyecto es grupal y vale 40 %. Eso es todo.")
        _, (_, second) = cite("La tarea es obligatoria [1]. El proyecto es grupal. Vale bastante [1].", [spoken])
        self.assertIn("El proyecto es grupal y vale 40 %.", second["quote"])

    def test_a_short_sentence_brings_the_one_beside_it(self):
        spoken = passage(1, "Listo. ¿Dudas? El interruptor corta la llamada. Bien. Seguimos.")
        _, (citation,) = cite("Corta la llamada [1].", [spoken])
        self.assertIn("El interruptor corta la llamada.", citation["quote"])
        self.assertGreaterEqual(len(citation["quote"].split()), 6)

    def test_speech_without_punctuation_is_quoted_in_part(self):
        words = [f"palabra{i}" for i in range(200)]
        words[130] = "sigmoide"
        _, (citation,) = cite("La función sigmoide [1].", [passage(1, " ".join(words))])
        self.assertIn("sigmoide", citation["quote"])
        self.assertLessEqual(len(citation["quote"].split()), 40)

    def test_the_excerpt_shows_what_surrounds_the_sentence(self):
        text = " ".join(f"Antes {i}." for i in range(200)) + " La mediana resiste valores extremos. "
        text += " ".join(f"Después {i}." for i in range(200))
        _, (citation,) = cite("La mediana resiste valores extremos [1].", [passage(1, text)])
        self.assertTrue(citation["snippet"].startswith("… "))
        self.assertTrue(citation["snippet"].endswith(" …"))
        self.assertLess(len(citation["snippet"]), 800)
        self.assertIn("Antes 199. La mediana resiste", citation["snippet"])

    def test_cards_and_questions_are_cited_too(self):
        citation = cite_item("¿Cuándo es el examen parcial? El 5 de octubre", PASSAGES[0], 3)
        self.assertEqual(citation["n"], 3)
        self.assertTrue(citation["quote"].startswith("El examen parcial es el martes"))
        self.assertEqual(citation["locator"], "min 36")

    def test_old_marks_can_be_taken_out(self):
        self.assertEqual(without_marks("Uno [1]. Dos [2, 3]."), "Uno. Dos.")


if __name__ == "__main__":
    unittest.main()
