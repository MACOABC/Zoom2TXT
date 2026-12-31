"""Buscar en las clases y los materiales, sin conexión ni clave."""

from __future__ import annotations

import unittest

from assistant_fixtures import AssistantTestCase

from zoom2txt.search import (
    Chunk,
    beside,
    find_text,
    fuse,
    key_words,
    load,
    pick,
    rank,
    root,
    words,
)
from zoom2txt.storage import StateStore


def chunk(number: int, source: int = 1) -> Chunk:
    return Chunk(number, source, number, f"texto {number}")


class WordTests(unittest.TestCase):
    def test_words_that_say_nothing_are_left_out(self):
        self.assertEqual(key_words("¿Qué es la DERIVACIÓN del tema 5?"), ["derivacion", "tema", "5"])
        self.assertEqual(key_words("¿Y eso qué es?"), [])
        self.assertEqual(words("¿Y eso qué es?"), ["eso", "que", "es"])  # si no hay más, sirven
        self.assertEqual(words("…"), [])

    def test_forms_of_a_word_share_their_root(self):
        for family in (
            ("derivada", "derivadas", "derivado"),
            ("calcular", "calcula", "calculas"),
            ("servidor", "servidores"),
        ):
            self.assertEqual(len({root(word) for word in family}), 1, family)
        self.assertEqual(root("red"), "red")
        self.assertNotEqual(root("redes"), root("reducir"))


class RankingTests(unittest.TestCase):
    def test_what_two_searches_agree_on_goes_first(self):
        a, b, c = chunk(1), chunk(2), chunk(3)
        self.assertEqual(fuse([a, b], [b, c])[0], b)
        self.assertEqual(fuse([], [a]), [a])

    def test_one_class_does_not_take_all_the_places(self):
        crowded = [chunk(i, source=1) for i in range(20)] + [chunk(50, source=2)]
        chosen = pick(crowded, 9)
        self.assertEqual(len(chosen), 9)
        self.assertIn(50, [c.id for c in chosen])
        self.assertEqual(len(pick([chunk(i) for i in range(20)], 9)), 9)  # si no hay otra, sí


class StoredTextTests(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.store = StateStore(self.s)

    def titles(self, text: str) -> list[str]:
        return [hit["title"] for hit in find_text(self.store, text)]

    def test_the_search_box_ignores_accents_and_word_forms(self):
        self.source("Historia_Semana05", "El virreinato del Perú se creó en 1542 por Carlos I.")
        self.source("Calculo_Semana03", "Las derivadas parciales miden cada razón de cambio.")
        self.source("Redes_Semana02", "Una red conmutada reduce las colisiones.")
        for asked, title in (
            ("virreinato", "Historia_Semana05"),
            ("PERU", "Historia_Semana05"),
            ("derivada parcial", "Calculo_Semana03"),
            ("razones", "Calculo_Semana03"),
            ("redes", "Redes_Semana02"),
        ):
            self.assertEqual(self.titles(asked), [title], asked)
        for asked in ("inexistente", "   ", '"', "¿?"):
            self.assertEqual(self.titles(asked), [], asked)

    def test_a_result_says_where_it_is_and_what_to_highlight(self):
        source = self.source("Historia_Semana05", "[0:35] El virreinato del Perú se creó en 1542.")
        (hit,) = find_text(self.store, "virreinato")
        self.assertEqual((hit["source_id"], hit["course_name"]), (source, "Curso 1"))
        self.assertEqual(hit["locator"], "min 35")
        self.assertIn("El [[virreinato]] del Perú", hit["snippet"])
        self.assertIn("El virreinato del Perú se creó", hit["quote"])

    def test_every_word_counts_and_a_quoted_phrase_is_exact(self):
        self.source("A_Semana01", "La validación cruzada reparte los datos.")
        self.source("B_Semana02", "La validación del formulario y una fecha cruzada.")
        self.source("C_Semana03", "Datos sin relación.")
        self.assertEqual(set(self.titles("validación cruzada")), {"A_Semana01", "B_Semana02"})
        self.assertEqual(self.titles('"validación cruzada"'), ["A_Semana01"])
        self.assertEqual(self.titles("«validación cruzada» datos"), ["A_Semana01"])
        # Si ninguna las tiene todas, sirven las que tengan alguna.
        self.assertIn("C_Semana03", self.titles("datos cuánticos"))

    def test_only_the_marked_sources_are_searched(self):
        text = "El cifrado autenticado protege la integridad."
        first = self.source("A_Semana01", text)
        self.source("B_Semana01", text + " Otra clase.", "c2", "Curso 2")
        found = rank(self.store, ["cifrado"], [first], 10)
        self.assertEqual([c.source_id for c in found], [first])
        self.assertEqual(rank(self.store, ["cifrado"], [], 10), [])
        self.assertEqual(rank(self.store, ["¿?"], [first], 10), [])

    def test_what_is_beside_a_fragment(self):
        paragraphs = [" ".join(f"p{p}_{w}" for w in range(700)) for p in range(4)]
        source = self.source("A_Semana01", "\n\n".join(paragraphs))
        chunks = load(self.store, [source])[source]
        self.assertGreaterEqual(len(chunks), 4)
        around = {c.index for c in beside(self.store, [chunks[1]])}
        self.assertEqual(around, {0, 2})
        self.assertEqual([c.index for c in beside(self.store, [chunks[0]])], [1])


if __name__ == "__main__":
    unittest.main()
