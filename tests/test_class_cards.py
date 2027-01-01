"""La ficha de cada clase: qué se guarda de lo que responde Gemini, la agenda y su uso al preguntar."""

from __future__ import annotations

import json
import unittest
from datetime import date
from types import SimpleNamespace as NS
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from assistant_fixtures import AssistantTestCase

from zoom2txt import class_cards, context
from zoom2txt.ai_gateway import AIAuthError, AIError, RateLimitExceededError
from zoom2txt.assistant import Assistant
from zoom2txt.citations import cite
from zoom2txt.context import Context, Passage, choose

NAME = "Curso_Semana03_2026-09-07"  # un lunes
CLASS = (
    "[0:00] Hoy vemos la varianza, que mide la dispersión de los datos.\n\n"
    "[0:12] La desviación estándar es la raíz de la varianza.\n\n"
    "[0:40] El jueves de la próxima semana entregan el informe del laboratorio.\n\n"
    "[0:45] " + " ".join(f"relleno{i}" for i in range(160))
)
REPLY = {
    "resumen": "Medidas de dispersión y sus usos.",
    "temas": [
        {"titulo": "Varianza", "idea": "Mide la dispersión de los datos.", "pasaje": 1},
        {"titulo": "Desviación estándar", "idea": "Es la raíz de la varianza.", "pasaje": 1},
    ],
    "avisos": [
        {"tipo": "entrega", "texto": "Entregar el informe del laboratorio.",
         "fecha": "2026-09-17", "semana": False, "pasaje": 1},
    ],
}  # fmt: skip


class CardCase(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.ai = Assistant(self.s)
        self.store = self.ai.store
        self.requests = []

    def replies(self, payload):
        def generate(**request):
            self.requests.append(NS(**request))
            if isinstance(payload, Exception):
                raise payload
            return NS(text=payload if isinstance(payload, str) else json.dumps(payload))

        self.client.models.generate_content.side_effect = generate

    def sources(self) -> list[dict]:
        return self.store.list_knowledge_sources(all_courses=True)

    def class_with(self, name: str, notices=(), course: str = "c1", topics=("Tema",)) -> dict:
        """Una clase con su ficha ya guardada."""
        number = self.source(name, f"[0:05] {name} explica riesgos.", course, f"Curso {course}")
        source = next(row for row in self.sources() if row["id"] == number)
        placed = {"locator": "min 5", "quote": f"{name} explica riesgos.", "snippet": "…"}
        card = {
            "summary": "Resumen.",
            "topics": [{"title": title, "idea": f"Idea de {title}.", **placed} for title in topics],
            "notices": [
                {"kind": kind, "text": text, "date": day, "whole_week": week, **placed}
                for kind, text, day, week in notices
            ],
        }
        class_cards.save(self.store, source, card, "gemini-3.5-flash-lite")
        return source


class MakeCardTests(CardCase):
    def test_gemini_reads_the_whole_class_and_a_calendar(self):
        self.s.term_start = "2026-08-24"
        self.source(NAME, CLASS)
        self.replies(REPLY)
        (source,) = class_cards.missing(self.store)
        card = self.ai.make_card(source)

        request = self.requests[0]
        self.assertIn("lite", request.model)  # nunca la cuota de los modelos capaces
        self.assertIn("La varianza".lower(), request.contents.lower())
        self.assertIn("La clase fue el lunes 2026-09-07.", request.contents)
        self.assertIn("La próxima semana (semana 4): lunes 2026-09-14", request.contents)
        self.assertIn("jueves 2026-09-17", request.contents)
        # Un modelo ligero se salta la fecha de «la semana 8» si el formato no la exige.
        notice = request.config.response_json_schema["properties"]["avisos"]["items"]
        self.assertLessEqual({"fecha", "semana"}, set(notice["required"]))

        self.assertEqual([topic["locator"] for topic in card["topics"]], ["min 0", "min 12"])
        self.assertEqual(
            card["topics"][1]["quote"], "La desviación estándar es la raíz de la varianza."
        )
        notice = card["notices"][0]
        self.assertEqual((notice["date"], notice["locator"]), ("2026-09-17", "min 40"))
        self.assertIn("entregan el informe", notice["quote"])
        self.assertEqual(class_cards.find(self.store, source["file_path"]), card)
        self.assertEqual(class_cards.missing(self.store), [])

    def test_editing_the_text_makes_the_card_old(self):
        self.source(NAME, CLASS)
        self.replies(REPLY)
        self.ai.make_card(self.sources()[0])
        self.source(NAME, CLASS.replace("varianza", "varianza muestral"))
        self.assertEqual(len(class_cards.missing(self.store)), 1)
        self.assertTrue(class_cards.find(self.store, self.sources()[0]["file_path"]))

    def test_short_texts_and_materials_do_not_need_a_card(self):
        self.source("Curso_Semana01_2026-08-24", "Hola a todos.")
        material = self.s.materials_dir / "guia.txt"
        material.parent.mkdir(parents=True, exist_ok=True)
        material.write_text(CLASS, encoding="utf-8")
        from zoom2txt.knowledge import ingest_file

        ingest_file(self.s, material, "c1", "Curso c1", store=self.store)
        self.assertEqual(len(self.sources()), 2)
        self.assertEqual(class_cards.missing(self.store), [])

    def test_a_useless_reply_saves_nothing(self):
        self.source(NAME, CLASS)
        source = self.sources()[0]
        for reply in ({}, [], {"resumen": "Algo", "temas": []}, "no es JSON"):
            with self.subTest(reply=reply), self.assertRaises(AIError):
                self.replies(reply)
                self.ai.make_card(source)
        self.assertEqual(class_cards.find(self.store, source["file_path"]), {})
        with patch.dict("os.environ", {"GEMINI_API_KEY": ""}), self.assertRaises(AIAuthError):
            self.ai.make_card(source)


class ParseTests(unittest.TestCase):
    SOURCE = {
        "id": 1, "source_type": "transcript", "title": NAME, "file_path": f"{NAME}.txt",
        "course_id": "c1", "course_name": "Curso 1",
    }  # fmt: skip

    def parse(self, *notices, source=None):
        payload = {**REPLY, "avisos": list(notices)}
        passage = Passage(1, self.SOURCE, CLASS, {"approx_minute": 0, "exact_minute": True})
        return class_cards.parse(payload, [passage], source or self.SOURCE)["notices"]

    def dates(self, *values, week=False, source=None):
        found = self.parse(
            *({"tipo": "tarea", "texto": "Leer", "fecha": v, "semana": week} for v in values),
            source=source,
        )
        return [notice["date"] for notice in found]

    def test_only_believable_dates_are_kept(self):
        self.assertEqual(self.dates("2026-09-07", "2026-12-01"), ["2026-09-07", "2026-12-01"])
        self.assertEqual(self.dates("2026-09-06", "2027-09-17", "jueves", None, 5), [""] * 5)

    def test_a_week_is_kept_as_its_monday(self):
        self.assertEqual(self.dates("2026-10-21", week=True), ["2026-10-19"])
        self.assertEqual(self.dates("2026-09-09", week=True), ["2026-09-07"])  # la de esa clase

    def test_without_the_day_of_the_class_there_are_no_dates(self):
        undated = {**self.SOURCE, "title": "Charla", "file_path": "Charla.txt"}
        self.assertEqual(self.dates("2026-09-17", source=undated), [""])
        self.assertIn("No se sabe qué día fue la clase", class_cards.task(undated, "2026-08-24"))

    def test_odd_items_are_tolerated(self):
        found = self.parse(
            "texto suelto",
            {"tipo": "tarea", "texto": "  "},
            {"tipo": "fiesta", "texto": "Traer\n el informe", "pasaje": "1"},
            {"tipo": "tarea", "texto": "Leer", "pasaje": [3]},
            {"tipo": "tarea", "texto": "Leer", "pasaje": 9},
        )
        self.assertEqual([n["kind"] for n in found], ["aviso", "tarea", "tarea"])
        self.assertEqual(found[0]["text"], "Traer el informe")
        self.assertEqual([bool(n["quote"]) for n in found], [True, False, False])


class AgendaTests(CardCase):
    TODAY = date(2026, 9, 16)  # miércoles

    def agenda(self):
        found = class_cards.agenda(self.store, self.TODAY)
        return [(item.notice["text"], str(item.day or "")) for item in found]

    def test_the_nearest_comes_first_and_the_past_is_gone(self):
        self.class_with(
            "Curso_Semana02_2026-09-01",
            [
                ("examen", "Parcial", "2026-10-12", True),
                ("tarea", "Leer", "2026-09-15", False),
                ("entrega", "Informe", "2026-09-17", False),
                ("tarea", "Problemas", "2026-09-14", True),  # vale toda la semana
            ],
        )
        self.assertEqual(
            self.agenda(),
            [("Problemas", "2026-09-14"), ("Informe", "2026-09-17"), ("Parcial", "2026-10-12")],
        )

    def test_a_reminder_replaces_what_was_said_before(self):
        exam = ("2026-10-12", False)
        self.class_with("Curso_Semana01_2026-08-25", [("examen", "Parcial", *exam)])
        self.class_with("Curso_Semana03_2026-09-08", [("examen", "Parcial: hasta CQRS", *exam)])
        self.class_with("Otro_Semana02_2026-09-01", [("examen", "Parcial de otro curso", *exam)], "c2")
        self.assertEqual({text for text, _ in self.agenda()}, {"Parcial: hasta CQRS", "Parcial de otro curso"})

    def test_undated_tasks_are_remembered_for_two_weeks(self):
        self.class_with("Curso_Semana01_2026-08-25", [("tarea", "Vieja", "", False)])
        self.class_with(
            "Curso_Semana03_2026-09-08",
            [("tarea", "Reciente", "", False), ("aviso", "Cambio de aula", "", False)],
        )
        self.assertEqual(self.agenda(), [("Reciente", "")])

    def test_what_is_done_leaves_the_agenda_and_can_return(self):
        self.class_with("Curso_Semana03_2026-09-08", [("entrega", "Informe", "2026-09-17", False)])
        (item,) = class_cards.agenda(self.store, self.TODAY)
        class_cards.set_done(self.store, item)
        self.assertEqual(self.agenda(), [])
        class_cards.set_done(self.store, item, done=False)
        self.assertEqual(self.agenda(), [("Informe", "2026-09-17")])

    def test_a_date_can_go_to_your_calendar(self):
        self.class_with(
            "Curso_Semana03_2026-09-08",
            [("entrega", "Informe & anexos", "2026-09-17", False), ("examen", "Parcial", "2026-10-12", True)],
        )
        urls = [urlsplit(class_cards.calendar_url(i)) for i in class_cards.agenda(self.store, self.TODAY)]
        day, week = (dict(parse_qsl(url.query)) for url in urls)
        self.assertEqual(urls[0].netloc, "calendar.google.com")
        self.assertEqual((day["text"], day["dates"]), ("Entrega · Curso c1", "20260917/20260918"))
        self.assertEqual(
            day["details"],
            "Informe & anexos\n\nLo dijo el profesor en: Semana 3 · 08/09/2026 (min 5)",
        )
        self.assertEqual(week["dates"], "20261012/20261019")

    def test_a_class_removed_from_the_assistant_leaves_the_agenda(self):
        source = self.class_with("Curso_Semana03_2026-09-08", [("entrega", "Informe", "2026-09-17", False)])
        self.store.delete_knowledge_source(source["id"])
        self.assertEqual(self.agenda(), [])


class AskingTests(CardCase):
    def setUp(self):
        super().setUp()
        for week in (1, 2, 3):
            self.class_with(
                f"Curso_Semana0{week}_2026-09-0{week}",
                [("examen", f"Entra la semana {week}", "2026-10-12", True)],
                topics=(f"Tema {week}a", f"Tema {week}b"),
            )

    def read(self, question: str, words: int = 5) -> Context:
        with patch.dict(context.FULL_WORDS, {"chat": words, "deep": words}):
            found = choose(self.store, self.sources(), question)
        class_cards.add_to(found, self.store)
        return found

    def test_an_overview_reads_the_card_of_every_class(self):
        found = self.read("Resume el curso")
        self.assertEqual(found.mode, "cards")
        self.assertEqual([p.number for p in found.passages], list(range(1, len(found.passages) + 1)))
        block = found.block()
        self.assertEqual(block.count("### Ficha de la clase"), 3)
        self.assertIn("[1] (min 5)\nTema 1a: Idea de Tema 1a.", block)
        self.assertIn("Aviso del profesor (examen · semana del 2026-10-12): Entra la semana 3", block)
        self.assertIn("Las fichas resumen cada clase entera", found.note)
        self.assertLess(block.index("Ficha de la clase"), block.index("### Clase"))

    def test_a_question_reads_only_what_the_teachers_announced(self):
        found = self.read("¿Qué riesgo hay?")
        self.assertEqual(found.mode, "retrieval")
        self.assertEqual([p.text.startswith("Aviso") for p in found.passages[:4]], [True] * 3 + [False])

    def test_nothing_is_added_if_everything_was_read(self):
        found = self.read("Resume el curso", words=10_000)
        self.assertEqual(found.mode, "full")
        self.assertFalse(any(p.quoted for p in found.passages))

    def test_citing_a_card_is_citing_the_class(self):
        found = self.read("Resume el curso")
        text, (first, second) = cite("Se vio el tema [1]. Otra vez [1]. Y el examen [3].", found.passages)
        self.assertEqual(text, "Se vio el tema [1]. Otra vez [1]. Y el examen [2].")
        self.assertEqual(first["quote"], "Curso_Semana01_2026-09-01 explica riesgos.")
        self.assertEqual((first["locator"], second["n"]), ("min 5", 2))

    def test_huge_sets_keep_a_share_of_every_class(self):
        with patch.object(class_cards, "MAX_LINES", 3):
            found = self.read("Resume el curso")
        cards = [p for p in found.passages if p.quoted]
        self.assertEqual(len({p.source["id"] for p in cards}), 3)
        self.assertEqual([p.number for p in found.passages], list(range(1, len(found.passages) + 1)))


class ExportTests(CardCase):
    def test_the_card_can_be_pasted_in_your_notes(self):
        source = self.class_with(NAME, [("entrega", "Informe", "2026-09-17", False)])
        text = class_cards.to_markdown("Semana 3", class_cards.find(self.store, source["file_path"]))
        self.assertTrue(text.startswith("# Semana 3\n\nResumen.\n\n## Temas\n- **Tema** (min 5): Idea"))
        self.assertIn("- (entrega · 2026-09-17): Informe", text)


class WorkerTests(CardCase):
    """Preparar las que faltan, una por una."""

    def run_worker(self, *outcomes, cancel_at=None):
        from ui_fixtures import observe

        from zoom2txt.gui.workers import CardsWorker

        pending = list(outcomes)
        sources = [{"title": f"Clase {i}"} for i in range(1, 4)]

        def make_card(source, cancel):
            if source["title"] == cancel_at:
                cancel.set()
            outcome = pending.pop(0) if pending else {}
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        worker = CardsWorker(NS(make_card=make_card), sources)
        done, progress = observe(worker.done), observe(worker.progress)
        with patch.object(worker.cancel_event, "wait", return_value=False) as waited:
            worker.run()
        self.waits = [call.args[0] for call in waited.call_args_list]
        return done[0], progress

    def test_one_difficult_class_does_not_stop_the_rest(self):
        done, progress = self.run_worker({}, AIError("Formato raro."), {})
        self.assertEqual(done, (2, "Formato raro."))
        self.assertEqual(progress, [(1, 3, "Clase 1"), (2, 3, "Clase 2"), (3, 3, "Clase 3")])

    def test_the_limit_per_minute_is_waited(self):
        busy = RateLimitExceededError("Espera.", retry_after=22)
        self.assertEqual(self.run_worker(busy, busy, {})[0], (3, ""))
        self.assertEqual(self.waits, [22, 22])

    def test_the_daily_limit_or_a_bad_key_stops(self):
        for problem in (RateLimitExceededError("Mañana.", daily=True), AIAuthError("Clave.")):
            done, progress = self.run_worker({}, problem)
            self.assertEqual(done, (1, str(problem)))
            self.assertEqual(len(progress), 2)

    def test_it_can_be_stopped(self):
        done, progress = self.run_worker({}, InterruptedError(), cancel_at="Clase 2")
        self.assertEqual((done, len(progress)), ((1, ""), 2))


if __name__ == "__main__":
    unittest.main()
