"""Preguntar a tus clases: qué se le envía a Gemini, cómo se cita y qué pasa si algo falla."""

from __future__ import annotations

import os
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from assistant_fixtures import AssistantTestCase, long_text

from zoom2txt import context, study
from zoom2txt.ai_gateway import (
    AIAuthError,
    AIError,
    AIUnavailableError,
    RateLimitExceededError,
)
from zoom2txt.ai_models import describe
from zoom2txt.assistant import (
    CUT_NOTE,
    GENERAL_NOTE,
    GENERAL_PROMPT,
    HINT_PROMPT,
    MAX_ITEMS,
    ONLY_MATERIAL,
    STRICT_PROMPT,
    TUTOR_PROMPT,
    Assistant,
)

PER_MINUTE = "429 RESOURCE_EXHAUSTED. Please retry in 22s"
PER_DAY = "429 RESOURCE_EXHAUSTED quota GenerateRequestsPerDayPerProjectPerModel-FreeTier"


class AssistantCase(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.ai = Assistant(self.s)
        self.requests: list[NS] = []

    def replies(self, *outcomes):
        """Lo que contesta Google, en orden: texto, una respuesta entera o un error."""
        pending = list(outcomes)

        def generate(*, model, contents, config):
            self.requests.append(NS(model=model, contents=contents, config=config))
            outcome = pending.pop(0) if len(pending) > 1 else pending[0]
            if isinstance(outcome, Exception):
                raise outcome
            return NS(text=outcome) if isinstance(outcome, str) else outcome

        self.client.models.generate_content.side_effect = generate

    def sources(self) -> list[dict]:
        return self.ai.store.list_knowledge_sources(all_courses=True)

    def ask(self, question="¿Qué es la varianza?", history=None, **options):
        return self.ai.ask(question, self.sources(), history, **options)

    def sent(self, index=-1) -> str:
        """Lo que se le escribió al modelo en su último mensaje."""
        contents = self.requests[index].contents
        return contents if isinstance(contents, str) else contents[-1]["parts"][0]["text"]

    def small_context(self):
        """Como si el curso no cupiera entero."""
        return patch.dict(context.FULL_WORDS, {"chat": 300, "deep": 300})


class AnswerTests(AssistantCase):
    def test_an_answer_cites_the_exact_sentence(self):
        source = self.source(
            "Datos_Semana02",
            "[0:12] Hola a todos. La varianza mide la dispersión de los datos.\n\n"
            "[0:14] El rango es la diferencia entre el máximo y el mínimo.",
        )
        self.replies("La varianza mide la dispersión [1]. El rango usa los extremos [1]. Falso [7].")
        answer = self.ask()
        self.assertEqual(
            answer.text,
            "La varianza mide la dispersión [1]. El rango usa los extremos [2]. Falso.",
        )
        self.assertEqual([c["locator"] for c in answer.citations], ["min 12", "min 14"])
        self.assertEqual({c["source_id"] for c in answer.citations}, {source})
        self.assertEqual((answer.mode, answer.grounding, answer.scope), ("full", "strict", ""))
        (request,) = self.requests
        self.assertEqual(request.config.system_instruction, STRICT_PROMPT)
        self.assertEqual(answer.model, request.model)
        self.assertEqual(describe(request.model).tier, "lite")
        text = self.sent()
        self.assertTrue(text.startswith("<fuentes>\n### Clase: Datos_Semana02 · Curso: Curso 1"))
        self.assertIn("PREGUNTA DEL ESTUDIANTE:\n¿Qué es la varianza?", text)
        self.assertIn("</fuentes>\n\n" + ONLY_MATERIAL, text)  # un PDF ajeno no da órdenes
        self.assertNotIn("FUENTES QUE EXISTEN", text)  # ya las tiene todas delante

    def test_the_conversation_goes_along_without_its_old_citations(self):
        self.source("Datos_Semana02", "La varianza mide la dispersión.")
        self.replies("Listo [1].")
        self.ask(
            "¿y la desviación?",
            [
                {"role": "assistant", "content": "Un aviso suelto"},
                {"role": "user", "content": "¿Qué es la varianza?"},
                {"role": "user", "content": "Con un ejemplo"},
                {"role": "assistant", "content": "Mide la dispersión [4]."},
            ],
        )
        contents = self.requests[0].contents
        self.assertEqual([message["role"] for message in contents], ["user", "model", "user"])
        self.assertEqual(contents[0]["parts"][0]["text"], "¿Qué es la varianza?\n\nCon un ejemplo")
        self.assertEqual(contents[1]["parts"][0]["text"], "Mide la dispersión.")

    def test_the_tutor_may_add_what_the_sources_do_not_say(self):
        self.source("Datos_Semana02", "La varianza mide la dispersión.")
        self.replies("Mide la dispersión [1].")
        self.assertEqual(self.ask(grounding="tutor").grounding, "tutor")
        self.assertEqual(self.requests[0].config.system_instruction, TUTOR_PROMPT)
        self.assertGreater(self.requests[0].config.temperature, 0.1)
        for prompt in (STRICT_PROMPT, TUTOR_PROMPT):
            self.assertIn("transcripción automática", prompt)

    def test_without_sources_it_says_it_is_general_knowledge(self):
        self.replies("Es una medida de dispersión [1].")
        answer = self.ask()
        self.assertEqual(answer.text, GENERAL_NOTE + "Es una medida de dispersión.")
        self.assertEqual((answer.mode, answer.citations), ("general", []))
        self.assertEqual(self.requests[0].config.system_instruction, GENERAL_PROMPT)
        self.assertEqual(self.sent(), "¿Qué es la varianza?")

    def test_a_cut_answer_offers_to_go_on(self):
        self.source("Datos_Semana02", "La varianza mide la dispersión.")
        cut = NS(text="La varianza [1]", candidates=[NS(finish_reason=NS(name="MAX_TOKENS"))])
        self.replies(cut)
        self.assertTrue(self.ask().text.endswith(CUT_NOTE))

    def test_stopping_keeps_what_was_already_written(self):
        self.source("Datos_Semana02", "La varianza mide la dispersión de los datos.")
        cancel, hold = threading.Event(), threading.Event()
        self.addCleanup(hold.set)

        def stream(**_):
            yield NS(text="La varianza mide la dispersión [1]. Ade")
            cancel.set()
            hold.wait(10)
            yield NS(text="más, nunca llega.")

        self.client.models.generate_content_stream.side_effect = stream
        pieces: list[str] = []
        answer = self.ask(on_chunk=pieces.append, cancel=cancel)
        self.assertTrue(answer.stopped)
        self.assertEqual(answer.text, "La varianza mide la dispersión [1]. Ade")
        self.assertEqual((len(pieces), len(answer.citations)), (1, 1))
        # Sin nada escrito todavía no hay respuesta, y ni siquiera se envía la pregunta.
        self.client.models.generate_content_stream.reset_mock()
        with self.assertRaises(InterruptedError):
            self.ask(on_chunk=pieces.append, cancel=cancel)
        self.client.models.generate_content_stream.assert_not_called()


class SearchHintTests(AssistantCase):
    def setUp(self):
        super().setUp()
        self.source("Bio_Semana01", "La fotosíntesis ocurre en el cloroplasto. " + long_text("bio", 3))
        self.source("Bio_Semana02", "La glucólisis ocurre en el citoplasma. " + long_text("glu", 3))

    def test_gemini_suggests_other_words_only_if_the_course_does_not_fit(self):
        self.replies("Todo leído [1].")
        self.assertEqual(self.ask("¿Dónde fabrican su alimento las plantas?").mode, "full")
        self.assertEqual(len(self.requests), 1)
        self.requests.clear()
        self.replies('{"panorama": false, "terminos": ["cloroplasto"]}', "En el cloroplasto [1].")
        with self.small_context():
            answer = self.ask("¿Dónde fabrican su alimento las plantas?")
        hint, _ = self.requests
        self.assertEqual(hint.config.system_instruction, HINT_PROMPT)
        self.assertNotIn("<fuentes>", hint.contents)  # no viaja ningún texto de clase
        self.assertEqual(answer.mode, "retrieval")
        self.assertEqual({c["source_title"] for c in answer.citations}, {"Bio_Semana01"})
        self.assertIn("FUENTES QUE EXISTEN", self.sent())

    def test_without_that_help_it_still_answers(self):
        question = "¿Qué ocurre en el citoplasma?"
        for reply in (RuntimeError("503 UNAVAILABLE"), "no es JSON", '{"otra": "forma"}'):
            self.requests.clear()
            with self.subTest(reply=str(reply)), self.small_context():
                context_ = Assistant(self.s)
                self.replies(reply)
                found = context_.read(question, self.sources())
                self.assertEqual(found.mode, "retrieval")
                self.assertIn("citoplasma", found.passages[0].text)
        self.requests.clear()
        self.s.smart_search = False
        with self.small_context():
            self.assertEqual(self.ai.read(question, self.sources()).mode, "retrieval")
        self.assertEqual(self.requests, [])


class FailureTests(AssistantCase):
    def setUp(self):
        super().setUp()
        self.s.smart_search = False
        self.source("Datos_Semana02", "La varianza mide la dispersión. " + long_text("var", 5))

    def test_without_a_key_nothing_is_sent(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertFalse(self.ai.ready())
            with self.assertRaises(AIAuthError) as error:
                self.ask()
            with self.assertRaises(AIAuthError):
                self.ai.make_deck(study.TOOLS["flashcards"], self.sources())
        self.assertIn("Ajustes", str(error.exception))
        self.client.models.generate_content.assert_not_called()

    def test_too_much_text_for_a_minute_is_tried_in_parts(self):
        self.replies(*[RuntimeError(PER_MINUTE)] * 3, "La dispersión [1].")
        with patch.object(self.ai.router, "chain", return_value=["gemini-a", "gemini-b", "gemini-c"]):
            answer = self.ask()
        self.assertEqual(answer.mode, "retrieval")
        self.assertLess(len(self.sent()), len(self.sent(0)) + 200)
        self.assertEqual(len(answer.citations), 1)

    def test_a_guide_of_a_long_course_is_retried_with_less(self):
        self.source("Otra_Semana02_2026-04-08", long_text("otra"))
        chain = patch.object(self.ai.router, "chain", return_value=["gemini-a", "gemini-b"])
        small = patch.dict(context.SAMPLE_WORDS, {"chat": 650, "deep": 1300})
        self.replies(RuntimeError(PER_MINUTE), RuntimeError(PER_MINUTE), "Una guía.")
        with chain, small, patch.dict(context.FULL_WORDS, {"deep": 500}):
            self.ask("", tool=study.TOOLS["guia"])
        self.assertEqual([self.sent(i).count("### Clase:") for i in (0, -1)], [2, 1])

    def test_a_limit_that_does_not_depend_on_the_size_is_reported(self):
        for message, daily in ((PER_MINUTE, False), (PER_DAY, True)):
            self.requests.clear()
            self.replies(RuntimeError(message))
            with self.subTest(daily=daily), self.assertRaises(RateLimitExceededError) as error:
                Assistant(self.s).ask("¿Qué es la varianza?", self.sources())
            self.assertEqual(error.exception.daily, daily)
            self.assertEqual(error.exception.retry_after, 3600 if daily else 22)
            self.assertIn("tu pregunta sigue escrita", str(error.exception))

    def test_a_busy_model_gives_way_to_another_and_the_answer_says_so(self):
        self.replies(RuntimeError("503 UNAVAILABLE. The model is overloaded."), "La dispersión [1].")
        answer = self.ask(model="gemini-3.8-flash")
        self.assertEqual(self.requests[0].model, "gemini-3.8-flash")
        self.assertEqual(answer.fallback_from, "gemini-3.8-flash")
        self.assertNotEqual(answer.model, "gemini-3.8-flash")

    def test_if_no_model_answers_the_reason_is_clear(self):
        self.replies(RuntimeError("503 UNAVAILABLE. The model is overloaded."))
        with self.assertRaises(AIUnavailableError) as error:
            self.ask()
        self.assertIn("alta demanda", str(error.exception))
        self.assertNotIn("overloaded", str(error.exception))


class StudyToolTests(AssistantCase):
    def setUp(self):
        super().setUp()
        self.s.smart_search = False
        self.source(
            "Datos_Semana02",
            "[0:12] La varianza mide la dispersión de los datos.\n\n"
            "[0:30] La mediana parte los datos ordenados en dos mitades iguales.",
        )

    def deck(self, tool: str, payload: str, **options):
        self.replies(payload)
        return self.ai.make_deck(study.TOOLS[tool], self.sources(), **options)

    def test_cards_come_clean_and_with_their_source(self):
        result = self.deck(
            "flashcards",
            '{"cards": [{"front": "Varianza", "back": "Mide la dispersión.", "source": 1},'
            '{"front": "varianza", "back": "Repetida", "source": 1},'
            '{"front": "Mediana", "back": "Parte los datos en dos mitades.", "source": 1},'
            '{"front": "Moda", "back": "La más frecuente.", "source": 9},'
            '{"front": "Sin reverso"}]}',
            count=500,
            title="Tarjetas de Datos",
        )
        self.assertEqual([card["front"] for card in result.items], ["Varianza", "Mediana", "Moda"])
        self.assertEqual([card["source"] for card in result.items], [1, 2, 0])
        self.assertEqual([c["locator"] for c in result.citations], ["min 12", "min 30"])
        self.assertEqual((result.title, result.kind), ("Tarjetas de Datos", "flashcards"))
        self.assertIn(f"Crea {MAX_ITEMS} tarjetas", self.sent())
        self.assertEqual(describe(self.requests[0].model).tier, "flash")

    def test_quiz_answers_are_understood_as_letter_number_or_text(self):
        options = '"options": ["Uno", "Dos", "Tres", "Cuatro"]'
        result = self.deck(
            "quiz",
            '{"questions": ['
            f'{{"question": "P1", {options}, "answer": "B"}},'
            f'{{"question": "P2", {options}, "answer": 2}},'
            f'{{"question": "P3", {options}, "answer": "Cuatro"}},'
            f'{{"question": "Sin respuesta posible", {options}, "answer": 9}}]}}',
            focus="medidas de tendencia central",
        )
        self.assertEqual([question["answer"] for question in result.items], [1, 2, 3])
        self.assertIn("Céntrate en: medidas de tendencia central.", self.sent())

    def test_a_useless_answer_is_explained(self):
        with self.assertRaises(AIError) as error:
            self.deck("flashcards", '{"cards": []}')
        self.assertIn("tarjetas válidas", str(error.exception))

    def test_text_tools_cover_the_sources_and_can_focus_on_a_topic(self):
        self.replies("Lista [1].")
        history = [{"role": "user", "content": "Algo que no viene al caso"}]
        answer = self.ask("", history, tool=study.TOOLS["resumen"])
        self.assertEqual((answer.mode, len(self.requests[0].contents)), ("full", 1))
        self.assertIn("TAREA:\nEscribe un resumen", self.sent())
        self.ask("la mediana", tool=study.TOOLS["resumen"])
        self.assertIn("Céntrate en: la mediana.", self.sent())

    def test_dates_are_searched_if_the_course_does_not_fit(self):
        self.source("Datos_Semana05", long_text("relleno", 6))
        self.source("Datos_Semana06", "El examen parcial es el martes 5. " + long_text("mas", 2))
        self.replies("El parcial es el martes 5 [1].")
        with self.small_context():
            answer = self.ask("", tool=study.TOOLS["fechas"])
        self.assertEqual(answer.mode, "retrieval")
        self.assertNotIn("relleno0_1 ", self.sent())
        self.assertEqual([c["source_title"] for c in answer.citations], ["Datos_Semana06"])


if __name__ == "__main__":
    unittest.main()
