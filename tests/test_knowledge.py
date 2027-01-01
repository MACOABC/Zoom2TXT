"""Lo que el asistente guarda de tus archivos: una vez, en su curso y sin mezclar cuentas."""

from __future__ import annotations

import shutil
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import test_hardening as base
from cache_fixtures import varied

from zoom2txt import knowledge
from zoom2txt.documents import INDEX_VERSION
from zoom2txt.gui.reader_dialog import ReaderDialog
from zoom2txt.knowledge import ingest_file, source_text
from zoom2txt.storage import StateStore, atomic_write

NO_COURSE = "general"


@contextmanager
def observe_opened(folder: Path):
    """Archivos de esa carpeta que se abran mientras tanto."""
    paths: list[Path] = []
    native_open = Path.open

    def tracked(file: Path, *args, **kwargs):
        if file.is_relative_to(folder):
            paths.append(file)
        return native_open(file, *args, **kwargs)

    with patch.object(Path, "open", tracked):
        yield paths


class KnowledgeTestCase(unittest.TestCase):
    tearDown = base.HardeningTests.tearDown

    def setUp(self):
        base.HardeningTests.setUp(self)
        self.store = StateStore(self.s)

    def transcript(self, name: str, text: str) -> Path:
        path = self.s.transcripts_dir / f"{name}_Para_NotebookLM.txt"
        atomic_write(path, text)
        return path

    def material(self, name: str, text: str) -> Path:
        path = self.s.materials_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, text)
        return path

    def ingest(self, path: Path, course: str = "", name: str = "") -> int | None:
        return ingest_file(self.s, path, course, name, store=self.store)

    def sources(self) -> dict[int, dict]:
        return {row["id"]: row for row in self.store.list_knowledge_sources(all_courses=True)}

    def first_chunk(self) -> int:
        """Cambia solo si el texto se volvió a guardar."""
        with self.store.connect() as db:
            return db.execute("SELECT MIN(id) FROM knowledge_chunks").fetchone()[0]


class ReadingTests(KnowledgeTestCase):
    def test_a_file_is_read_again_only_if_it_changed(self):
        path = self.transcript("Redes_Semana02", "El modelo OSI tiene siete capas.")
        source = self.ingest(path, "redes", "Redes")
        before = self.first_chunk()
        self.assertEqual(self.ingest(path, "redes", "Redes"), source)
        self.assertEqual(self.first_chunk(), before)
        atomic_write(path, "El modelo OSI tiene siete capas. TCP está en la cuarta.")
        self.assertEqual(self.ingest(path, "redes", "Redes"), source)
        self.assertIn("TCP está en la cuarta", source_text(self.store, source))
        self.assertEqual(self.sources()[source]["word_count"], 11)
        self.assertNotEqual(self.first_chunk(), before)

    def test_a_moved_file_keeps_its_place(self):
        path = self.transcript("Redes_Semana02", "El modelo OSI tiene siete capas.")
        source = self.ingest(path, "redes", "Redes")
        self.store.set_sources_active({source: False})
        moved = self.s.transcripts_dir / "Ciclo 2026" / "Redes_Semana02_corregida_Para_NotebookLM.txt"
        moved.parent.mkdir()
        path.rename(moved)
        self.assertEqual(self.ingest(moved), source)
        (row,) = self.sources().values()
        self.assertEqual((row["file_path"], row["title"]), (str(moved.resolve()), "Redes_Semana02_corregida"))
        self.assertEqual((row["course_id"], row["is_active"]), ("redes", False))

    def test_a_file_without_text_is_not_a_source(self):
        self.assertIsNone(self.ingest(self.transcript("Vacía", "  \n\n ")))
        self.assertIsNone(self.ingest(self.s.transcripts_dir / "no existe.txt"))
        self.assertEqual(self.sources(), {})

    def test_what_an_older_version_saved_is_read_again_keeping_its_identity(self):
        text = "\n\n".join([varied("a", 300), varied("b", 900)])
        path = self.transcript("Redes_Semana02", text)
        source = self.ingest(path, "redes", "Redes")
        with self.store.connect() as db:  # como quedaba en 3.4.0: sin las primeras 300 palabras
            db.execute("UPDATE knowledge_sources SET index_version = 1, is_active = 0")
            db.execute("DELETE FROM knowledge_chunks WHERE chunk_index = 0")
        self.assertNotIn("a299", source_text(self.store, source).split())
        self.assertEqual(self.ingest(path, "redes", "Redes"), source)
        self.assertEqual(source_text(self.store, source).split(), text.split())
        self.assertFalse(self.sources()[source]["is_active"])  # la casilla del estudiante se respeta
        with self.store.connect() as db:
            version = db.execute("SELECT index_version FROM knowledge_sources").fetchone()[0]
        self.assertEqual(version, INDEX_VERSION)


class CourseTests(KnowledgeTestCase):
    def test_a_known_course_is_never_replaced_by_a_guess(self):
        path = self.transcript("Calculo_Semana01", "Derivadas e integrales.")
        source = self.ingest(path, "calc", "Cálculo I")
        self.assertEqual(knowledge.sync_transcripts(self.s), 1)
        self.assertEqual(self.sources()[source]["course_name"], "Cálculo I")
        self.ingest(path, "mate", "Matemática")  # indicado por la persona
        self.assertEqual(self.sources()[source]["course_id"], "mate")

    def test_a_guess_is_corrected_when_the_app_learns_the_course(self):
        path = self.transcript("AprendizDeMaquina_Semana14", "La regresión logística clasifica.")
        source = self.ingest(path)
        self.assertEqual(self.sources()[source]["course_id"], "AprendizDeMaquina")
        chat = self.store.create_chat_session("AprendizDeMaquina", title="Suposición")
        self.store.put("course", "_109096_1", name="APRENDIZ. DE MÁQUINA / 755")
        self.assertEqual(self.ingest(path), source)
        row = self.sources()[source]
        self.assertEqual(
            (row["course_id"], row["course_name"]), ("_109096_1", "APRENDIZ. DE MÁQUINA / 755")
        )
        # No queda un curso repetido y su conversación pasa al verdadero.
        self.assertNotIn("AprendizDeMaquina", [c["id"] for c in self.store.list_rag_courses()])
        self.assertEqual([s["id"] for s in self.store.list_chat_sessions("_109096_1")], [chat])

    def test_a_file_of_no_course_in_particular_goes_to_its_own_group(self):
        source = self.ingest(self.transcript("Suelto", "Texto suelto."))
        self.assertEqual(self.sources()[source]["course_id"], NO_COURSE)

    def test_materials_belong_to_the_course_of_their_folder(self):
        self.store.put("course", "_1_1", name="Redes")
        inside = self.material("Redes_1_1/Semana 02/guia.txt", "Guía de subredes.")
        loose = self.material("apuntes.txt", "Apuntes sueltos.")
        self.assertEqual(knowledge.sync_materials(self.s), 2)
        found = {row["file_path"]: row["course_id"] for row in self.sources().values()}
        self.assertEqual(found, {str(inside.resolve()): "_1_1", str(loose.resolve()): NO_COURSE})


class FolderTests(KnowledgeTestCase):
    def test_folders_are_read_once_with_progress(self):
        self.transcript("Redes_Semana02", "El protocolo TCP controla la congestión.")
        self.transcript("Datos_Semana04", "Los índices B-Tree aceleran las consultas.")
        self.material("~$abierto.docx", "temporal de Word")
        seen = []
        ready = knowledge.sync_transcripts(self.s, lambda *step: seen.append(step))
        self.assertEqual((ready, [step[:2] for step in seen]), (2, [(1, 2), (2, 2)]))
        self.assertEqual({row["source_type"] for row in self.sources().values()}, {"transcript"})
        before = self.first_chunk()
        self.assertEqual(knowledge.sync_transcripts(self.s), 2)
        self.assertEqual((len(self.sources()), self.first_chunk()), (2, before))
        self.assertEqual(knowledge.sync_materials(self.s), 0)
        self.assertEqual(knowledge.sync_transcripts(self.s, cancelled=lambda: True), 0)

    def test_a_damaged_file_does_not_stop_the_others(self):
        self.material("roto.pdf", "esto no es un PDF")
        good = self.material("z_guia.txt", "Guía de estudio.")
        self.assertEqual(knowledge.sync_materials(self.s), 1)
        self.assertEqual([r["file_path"] for r in self.sources().values()], [str(good.resolve())])

    def test_what_the_student_deletes_stops_being_cited(self):
        deleted = self.transcript("Redes_Semana02", "El modelo OSI tiene siete capas.")
        moved = self.transcript("Redes_Semana03", "TCP controla la congestión.")
        edited = self.transcript("Redes_Semana04", "UDP no confirma nada.")
        elsewhere = self.root / "Descargas" / "libro.txt"
        elsewhere.parent.mkdir()
        atomic_write(elsewhere, "Capítulo uno.")
        gone, same, old, book = (self.ingest(path) for path in (deleted, moved, edited, elsewhere))
        self.ingest(self.material("guia.txt", "Guía de subredes."))

        deleted.unlink()
        elsewhere.unlink()  # quizá en una memoria USB que ya no está conectada
        folder = self.s.transcripts_dir / "Ciclo pasado"
        folder.mkdir()
        moved.rename(folder / moved.name)
        edited.unlink()
        self.transcript("Ciclo pasado/Redes_Semana04", "UDP no confirma nada. Corregido.")
        knowledge.sync_transcripts(self.s, cancelled=lambda: True)
        self.assertEqual(len(self.sources()), 5)  # a medias no se decide nada
        knowledge.sync_transcripts(self.s)
        left = self.sources()
        self.assertFalse({gone, old} & set(left))
        self.assertLessEqual({same, book}, set(left))
        self.assertEqual(len(left), 4)  # la corregida, una sola vez; y el material

    def test_a_folder_that_is_not_connected_loses_nothing(self):
        self.ingest(self.transcript("Redes_Semana02", "El modelo OSI tiene siete capas."))
        shutil.rmtree(self.s.transcripts_dir)
        self.assertEqual(knowledge.sync_transcripts(self.s), 0)
        self.assertEqual(len(self.sources()), 1)

    def test_what_the_student_removes_does_not_come_back_by_itself(self):
        path = self.transcript("Redes_Semana02", "El modelo OSI tiene siete capas.")
        source = self.ingest(path, "redes", "Redes")
        knowledge.remove_source(self.store, source, str(path.resolve()))
        self.assertTrue(path.is_file())
        self.assertEqual(knowledge.sync_transcripts(self.s), 0)
        self.assertEqual(self.sources(), {})
        self.assertEqual(knowledge.removed_paths(self.store), [str(path.resolve())])
        self.assertIsNotNone(self.ingest(path))  # pedirlo de forma expresa lo devuelve
        self.assertEqual(knowledge.removed_paths(self.store), [])
        self.assertEqual(knowledge.sync_transcripts(self.s), 1)


class ProfileTests(KnowledgeTestCase):
    """Dos cuentas en la misma PC no ven lo que guardó la otra."""

    def setUp(self):
        super().setUp()
        self.other = replace(self.s, zoom_user="perfil-B")
        self.other_store = StateStore(self.other)
        self.folder = self.s.transcripts_dir / self.other_store.namespace
        self.folder.mkdir()
        self.path = self.folder / "clase.txt"
        self.path.write_text("Texto de la clase del segundo perfil.", encoding="utf-8")
        self.foreign = ingest_file(self.other, self.path, "c1", "Curso")
        self.text = source_text(self.other_store, self.foreign)

    def assert_untouched(self):
        (row,) = self.other_store.list_knowledge_sources()
        self.assertEqual((row["id"], row["is_active"]), (self.foreign, True))
        self.assertEqual(source_text(self.other_store, self.foreign), self.text)

    def test_a_source_of_another_account_cannot_be_read_nor_changed(self):
        self.assertIn("segundo perfil", self.text)
        self.assertEqual(source_text(self.store, self.foreign), "")
        self.assertEqual(self.sources(), {})
        self.store.set_sources_active({self.foreign: False})
        knowledge.remove_source(self.store, self.foreign, str(self.path))
        self.assert_untouched()
        self.assertEqual(knowledge.removed_paths(self.store), [])
        self.other_store.set_sources_active({self.foreign: False})
        self.assertFalse(self.other_store.list_knowledge_sources()[0]["is_active"])
        self.assertTrue(self.other_store.delete_knowledge_source(self.foreign))
        self.assertEqual(source_text(self.other_store, self.foreign), "")

    def test_folders_of_other_accounts_are_never_opened(self):
        self.path.write_text("Versión ampliada que solo puede leer su dueño.", encoding="utf-8")
        unregistered = self.material("0123456789abcdef0123/oculto.txt", "De un tercer perfil.")
        foreign = self.material(f"{self.other_store.namespace}/Curso_c1/diapositivas.txt", "Del B.")
        own = self.material(f"{self.store.namespace}/Curso_c1/guia.txt", "Material propio.")
        shared = self.material("Curso_c1/lectura.txt", "Lectura para todos.")
        self.store.put("material", "c1:ajeno", path=str(foreign))  # ni aunque esté anotado
        with observe_opened(self.s.materials_dir) as opened, observe_opened(self.folder) as classes:
            self.assertEqual(knowledge.sync_materials(self.s), 2)
            self.assertEqual(knowledge.sync_transcripts(self.s), 0)
            self.assertIsNone(self.ingest(foreign, "c1", "Curso"))
            self.assertIsNone(self.ingest(self.path, "c1", "Curso"))
        self.assertEqual(classes, [])
        self.assertFalse({unregistered, foreign} & {path.resolve() for path in opened})
        found = {row["file_path"] for row in self.sources().values()}
        self.assertEqual(found, {str(own.resolve()), str(shared.resolve())})
        self.assert_untouched()

    def test_a_shared_file_can_belong_to_both_accounts(self):
        book = self.root / "Documentos" / "libro.txt"
        book.parent.mkdir()
        atomic_write(book, "Capítulo uno.")
        mine = self.ingest(book, "c1", "Mi curso")
        theirs = ingest_file(self.other, book, "c9", "Su curso")
        self.assertNotIn(theirs, (None, mine))
        self.store.set_sources_active({mine: False})
        seen = next(r for r in self.other_store.list_knowledge_sources("c9") if r["id"] == theirs)
        self.assertEqual((seen["course_name"], seen["is_active"]), ("Su curso", True))
        atomic_write(book, "Capítulo uno. Segunda edición.")
        self.assertEqual(self.ingest(book), mine)
        self.assertIn("Segunda edición", source_text(self.store, mine))
        self.assertNotIn("Segunda edición", source_text(self.other_store, theirs))

    def test_the_reader_does_not_open_a_file_of_another_account(self):
        with observe_opened(self.folder) as opened:
            viewer = ReaderDialog(self.path, store=self.store, source_id=self.foreign)
        self.addCleanup(viewer.close)
        self.assertEqual(opened, [])
        self.assertNotIn("segundo perfil", viewer.view.toPlainText())
        allowed = ReaderDialog(self.path, store=self.other_store, source_id=self.foreign)
        self.addCleanup(allowed.close)
        self.assertIn("segundo perfil", allowed.view.toPlainText())


if __name__ == "__main__":
    unittest.main()
