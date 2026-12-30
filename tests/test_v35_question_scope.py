"""3.5: el asistente entiende de qué clases habla la pregunta."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import test_hardening as base

from zoom2txt import rag_engine as rag
from zoom2txt.question_scope import parse_question, source_date
from zoom2txt.storage import StateStore, atomic_write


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


class ContextScopeTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def course(self, weeks) -> rag.RAGEngine:
        store = StateStore(self.s)
        for week in weeks:
            path = self.s.transcripts_dir / f"Redes_Semana{week:02d}_2026-10-{week:02d}_Para_NotebookLM.txt"
            atomic_write(path, " ".join(f"s{week}palabra{i}" for i in range(400)))
            rag.ingest_file(self.s, path, "c1", "Redes", "transcript", store=store)
        self.s.use_semantic_embeddings = False
        return rag.RAGEngine(self.s, store)

    def titles(self, plan) -> list[str]:
        return list(dict.fromkeys(p.title[6:14] for p in plan.passages))

    def test_named_weeks_are_read_whole_when_the_course_does_not_fit(self):
        engine = self.course(range(1, 13))
        question = "hablame de la clases de semana 10 ,11 y 12"
        everything = engine.build_context(question, course_id="c1")
        self.assertEqual((everything.mode, len(self.titles(everything))), ("full", 12))
        self.assertIn("semanas 10, 11 y 12", everything.note)
        with patch.dict(rag.FULL_CONTEXT_WORDS, {"chat": 1300}):
            plan = engine.build_context(question, course_id="c1")
            self.assertEqual((plan.mode, plan.scope), ("full", "semanas 10, 11 y 12"))
            self.assertEqual(self.titles(plan), ["Semana10", "Semana11", "Semana12"])
            latest = engine.build_context("¿Qué vimos en la última clase?", course_id="c1")
            self.assertEqual(self.titles(latest), ["Semana12"])
            history = [{"role": "user", "content": question}, {"role": "assistant", "content": "…"}]
            follow = engine.build_context("¿y eso?", course_id="c1", history=history)
            self.assertEqual(self.titles(follow), ["Semana10", "Semana11", "Semana12"])

    def test_missing_weeks_are_declared_instead_of_guessed(self):
        engine = self.course([1, 2])
        note = engine.build_context("resume las semanas 2 y 9", course_id="c1").note
        self.assertIn("No hay fuentes marcadas de la semana 9", note)
        none = engine.build_context("resume la semana 14", course_id="c1")
        self.assertIn("Ninguna fuente marcada", none.note)
        self.assertEqual(len(self.titles(none)), 2)

    def test_overviews_sample_every_class_and_facts_are_searched(self):
        engine = self.course(range(1, 9))
        with patch.dict(rag.FULL_CONTEXT_WORDS, {"chat": 500}):
            overview = engine.build_context("resume todo el curso", course_id="c1")
            self.assertEqual((overview.mode, len(self.titles(overview))), ("sample", 8))
            fact = engine.build_context("¿qué es s3palabra7?", course_id="c1", top_k=1)
            self.assertEqual((fact.mode, self.titles(fact)), ("retrieval", ["Semana03"]))
            self.assertEqual(len(fact.outline), 8)


if __name__ == "__main__":
    unittest.main()
