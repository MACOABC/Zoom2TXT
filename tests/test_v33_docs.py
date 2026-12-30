"""T20. Estructura de la propuesta que el autor revisará antes del piloto.

Aceptación de contenido (revisión del consejo, nota 14):

* Seguir una exportación de Fase 0 hasta Drive. Indicar quién eligió el TXT
  y qué ocurre al terminar la siguiente clase sin haberla seleccionado.
* Seguir una clase ya descargada cuando el miembro sale, cambia de cuenta
  o recibe una revocación. Identificar el alcance de la caché por cuenta y
  grupo, cuándo se purga y qué copias descargadas ya no pueden retirarse.
* Comprobar que cada tarifa indica fecha, fuente o verificación pendiente,
  que los consumos estimados se distinguen de las tarifas y que el piloto
  registra el alcance, la fuente y la fecha de los permisos.
"""

import re
import unittest
from pathlib import Path


class MobileProposalTests(unittest.TestCase):
    def test_proposal_has_the_councils_sections_and_attributes_each_position(self):
        path = Path(__file__).resolve().parents[1] / "docs" / "PROPUESTA_MOVIL_Y_SINCRONIZACION.md"
        self.assertTrue(path.is_file(), "Falta la propuesta móvil del consejo")
        document = path.read_text(encoding="utf-8-sig")
        headings = re.findall(r"^#{1,6}[ \t]+(.+?)\s*$", document, re.MULTILINE)
        for title in (
            "Recomendación",
            "Alternativas",
            "Opiniones de cada IA",
            "Costos",
            "Privacidad",
            "Fases",
            "Decisiones del autor",
        ):
            with self.subTest(title=title):
                self.assertIn(title, headings)
        for member in ("Claude", "Codex", "Gemini"):
            self.assertIn(member, document)
