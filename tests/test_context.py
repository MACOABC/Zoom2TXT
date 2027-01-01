"""Qué lee el modelo: todo si cabe, las clases que se nombran o los trozos que mejor calzan."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from assistant_fixtures import AssistantTestCase, long_text

from zoom2txt import context
from zoom2txt.context import choose
from zoom2txt.storage import StateStore


class ContextTestCase(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.store = StateStore(self.s)

    def sources(self) -> list[dict]:
        return self.store.list_knowledge_sources(all_courses=True)

    def choose(self, question: str, **options) -> context.Context:
        return choose(self.store, self.sources(), question, **options)

    def limit(self, words: int):
        """Como si el modelo solo pudiera leer esa cantidad de palabras."""
        return patch.dict(context.FULL_WORDS, {"chat": words, "deep": words})

    @staticmethod
    def titles(found: context.Context) -> list[str]:
        return list(dict.fromkeys(p.source["title"] for p in found.passages))


class SmallCourseTests(ContextTestCase):
    def test_everything_is_read_if_it_fits(self):
        text = long_text("osi")
        self.source("Redes_Semana02", text)
        found = self.choose("¿Qué es el modelo?")
        self.assertEqual((found.mode, found.titles, found.note), ("full", [], ""))
        # Entera, pero en pasajes numerados: cada cita puede señalar su minuto.
        self.assertEqual([p.number for p in found.passages], list(range(1, len(found.passages) + 1)))
        self.assertGreater(len(found.passages), 1)
        self.assertTrue(all(p.place().startswith("min ~") for p in found.passages))
        self.assertEqual(" ".join(p.text for p in found.passages).split(), text.split())

    def test_the_model_sees_each_source_with_its_course_and_place(self):
        self.source("Algebra_Semana03", "[0:05] La matriz inversa.")
        self.source("Algebra_Semana01", "Vectores y bases.")
        block = self.choose("matriz").block()
        self.assertTrue(block.startswith("<fuentes>") and block.endswith("</fuentes>"))
        self.assertIn("### Clase: Algebra_Semana01 · Curso: Curso 1\n[1] (min ~1)\nVectores", block)
        self.assertIn("### Clase: Algebra_Semana03 · Curso: Curso 1\n[2] (min 5)\n[0:05] La", block)

    def test_without_sources_there_is_nothing_to_read(self):
        found = choose(self.store, [], "¿Qué es una integral?")
        self.assertEqual((found.mode, found.passages), ("none", []))


class LargeCourseTests(ContextTestCase):
    def setUp(self):
        super().setUp()
        for week in range(1, 9):
            text = " ".join(f"s{week}palabra{i}" for i in range(400))
            self.source(f"Redes_Semana{week:02d}_2026-10-{week:02d}", text, "c1", "Redes")

    def weeks(self, found: context.Context) -> list[str]:
        return [title[6:14] for title in self.titles(found)]

    def test_named_weeks_are_read_whole(self):
        question = "háblame de las clases de las semanas 5, 6 y 7"
        everything = self.choose(question)
        self.assertEqual((everything.mode, len(self.titles(everything))), ("full", 8))
        self.assertIn("semanas 5, 6 y 7", everything.note)
        with self.limit(1300):
            found = self.choose(question)
            self.assertEqual((found.mode, found.scope), ("full", "semanas 5, 6 y 7"))
            self.assertEqual(self.weeks(found), ["Semana05", "Semana06", "Semana07"])
            self.assertEqual(len(found.titles), 8)  # sabe que existen las demás
            latest = self.choose("¿Qué vimos en la última clase?")
            self.assertEqual(self.weeks(latest), ["Semana08"])
            history = [
                {"role": "user", "content": question},
                {"role": "assistant", "content": "…"},
            ]
            follow = self.choose("¿y eso?", history=history)
            self.assertEqual(self.weeks(follow), ["Semana05", "Semana06", "Semana07"])

    def test_missing_weeks_are_declared_instead_of_guessed(self):
        note = self.choose("resume las semanas 2 y 12").note
        self.assertIn("No hay fuentes marcadas de la semana 12", note)
        none = self.choose("resume la semana 14")
        self.assertIn("Ninguna fuente marcada", none.note)
        self.assertEqual(len(self.titles(none)), 8)

    def test_an_overview_reads_a_part_of_every_class(self):
        with self.limit(500):
            found = self.choose("resume todo el curso")
        self.assertEqual((found.mode, len(self.titles(found))), ("sample", 8))
        with self.limit(500), patch.dict(context.SAMPLE_WORDS, {"chat": 650 * 4}):
            fewer = self.choose("resume todo el curso")
            guide = self.choose("resume todo el curso", deep=True)
            lighter = self.choose("resume todo el curso", deep=True, whole=False)
        self.assertEqual(self.weeks(fewer), ["Semana02", "Semana04", "Semana06", "Semana08"])
        self.assertEqual(len(self.weeks(guide)), 8)  # una guía lee más que una pregunta…
        self.assertEqual(self.weeks(lighter), self.weeks(fewer))  # …salvo que no quepa

    def test_a_fact_is_searched(self):
        with self.limit(500):
            found = self.choose("¿qué es s3palabra7?")
        self.assertEqual((found.mode, self.weeks(found)), ("retrieval", ["Semana03"]))
        self.assertEqual(len(found.titles), 8)
        self.assertEqual(found.note, "")

    def test_gemini_can_suggest_other_words(self):
        asked = []

        def hint():
            asked.append(1)
            return False, ["s6palabra9"]

        with self.limit(500):
            found = self.choose("¿cómo se llamaba aquello?", hint=hint)
            self.assertEqual((found.mode, self.weeks(found)), ("retrieval", ["Semana06"]))
            self.assertEqual(self.choose("¿qué onda?", hint=lambda: (True, [])).mode, "sample")
            self.choose("resume todo el curso", hint=hint)
        self.choose("¿qué es s3palabra7?", hint=hint)
        self.assertEqual(asked, [1])  # no se gasta si todo cabe o si ya se sabe que es un panorama

    def test_nothing_found_is_admitted(self):
        with self.limit(500):
            found = self.choose("¿qué es un transistor?")
        self.assertEqual(found.mode, "sample")
        self.assertTrue(found.note.startswith("Ningún fragmento contiene"))

    def test_a_tool_can_search_fixed_words(self):
        with self.limit(500):
            found = self.choose("", deep=True, overview=True, terms=("s2palabra1", "nada"))
            self.assertEqual((found.mode, self.weeks(found)), ("retrieval", ["Semana02"]))
            everything = self.choose("", deep=True, overview=True)
            self.assertEqual(everything.mode, "sample")
            topic = self.choose("s4palabra1", deep=True, overview=False)
            self.assertEqual((topic.mode, self.weeks(topic)), ("retrieval", ["Semana04"]))

    def test_whole_sources_can_be_avoided(self):
        self.assertEqual(self.choose("¿qué es s3palabra7?", whole=False).mode, "retrieval")
        named = self.choose("resume la semana 3", whole=False)
        self.assertEqual((named.mode, self.weeks(named)), ("sample", ["Semana03"]))


class FragmentTests(ContextTestCase):
    def test_fragments_of_a_class_come_together_with_what_surrounds_them(self):
        paragraphs = [" ".join(f"p{p}_{w}" for w in range(650)) for p in range(9)]
        paragraphs[4] = paragraphs[4].replace("p4_300", "osmosis")
        self.source("Bio_Semana03", "\n\n".join(paragraphs))
        with self.limit(500):
            found = self.choose("¿qué es la ósmosis?")
        text = " ".join(p.text for p in found.passages)
        self.assertEqual(len(found.passages), 3)
        self.assertLess(text.index("p3_600"), text.index("osmosis"))
        self.assertLess(text.index("osmosis"), text.index("p5_300"))
        self.assertEqual(len(text.split()), len(set(text.split())))  # sin repetir el solapamiento


if __name__ == "__main__":
    unittest.main()
