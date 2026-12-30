"""Materiales separados por perfil y cuota por huella de la clave."""

from __future__ import annotations

import hashlib
import json
import os
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import test_hardening as base

from zoom2txt import rag_engine
from zoom2txt.storage import StateStore
from zoom2txt.transcription import quota


@contextmanager
def observe_folder_opens(folder: Path):
    paths: list[Path] = []
    native_open = Path.open

    def tracked(file: Path, *args, **kwargs):
        if file.is_relative_to(folder):
            paths.append(file)
        return native_open(file, *args, **kwargs)

    with patch.object(Path, "open", tracked):
        yield paths


class MaterialNamespaceIsolationTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_sync_existing_materials_excludes_foreign_profile_folders_without_opening_them(self):
        other_settings = replace(self.s, zoom_user="perfil-B")
        other_store = StateStore(other_settings)
        other_store.put("course", "c1", name="Curso B")

        foreign_dir = self.s.materials_dir / other_store.namespace / "CursoB_c1"
        foreign_dir.mkdir(parents=True)
        foreign_doc = foreign_dir / "diapositivas_b.txt"
        foreign_doc.write_text("Material confidencial del perfil B.", encoding="utf-8")

        unregistered_ns = "0123456789abcdef0123"
        self.assertNotEqual(unregistered_ns, StateStore(self.s).namespace)
        unregistered_dir = self.s.materials_dir / unregistered_ns
        unregistered_dir.mkdir(parents=True)
        unregistered_doc = unregistered_dir / "oculto.txt"
        unregistered_doc.write_text("Material de un tercer perfil no registrado.", encoding="utf-8")

        current_store = StateStore(self.s)
        current_store.put("course", "c1", name="Curso A")
        own_ns_dir = self.s.materials_dir / current_store.namespace / "CursoA_c1"
        own_ns_dir.mkdir(parents=True)
        own_doc = own_ns_dir / "guia_a.txt"
        own_doc.write_text("Material propio del perfil A.", encoding="utf-8")

        shared_dir = self.s.materials_dir / "CursoA_c1"
        shared_dir.mkdir(parents=True)
        shared_doc = shared_dir / "lectura.txt"
        shared_doc.write_text("Lectura general del curso A.", encoding="utf-8")

        # Registro de material apuntando a una carpeta ajena tampoco debe indexarse.
        current_store.put("material", "c1:ajeno", path=str(foreign_doc))

        with (
            observe_folder_opens(self.s.materials_dir / other_store.namespace) as opened_b,
            observe_folder_opens(unregistered_dir) as opened_c,
        ):
            summary = rag_engine.sync_existing_materials(self.s)

        self.assertEqual(opened_b, [])
        self.assertEqual(opened_c, [])
        self.assertEqual(summary["indexed"], 2)
        indexed_paths = {s["file_path"] for s in current_store.list_knowledge_sources()}
        self.assertEqual(indexed_paths, {str(own_doc.resolve()), str(shared_doc.resolve())})

        with observe_folder_opens(self.s.materials_dir / other_store.namespace) as opened_direct:
            sid = rag_engine.ingest_file(self.s, foreign_doc, course_id="c1", course_name="Curso A")
        self.assertIsNone(sid)
        self.assertEqual(opened_direct, [])


class QuotaCredentialFingerprintTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_quota_rows_store_truncated_sha256_and_ignore_other_credentials(self):
        key_a = "clave-ficticia-alpha-001"
        key_b = "clave-ficticia-beta-002"
        expected_fp_a = hashlib.sha256(key_a.encode("utf-8")).hexdigest()[:16]
        store = StateStore(self.s)
        now = time.time()

        expected_ladder = set(quota.active_ladder())
        with patch.dict(os.environ, {"GEMINI_API_KEY": key_a}):
            for model in quota.active_ladder():
                quota.remember_exhausted(store, model, 3600, now=now)

            row = store.get("gemini_quota", quota.MODEL)
            self.assertEqual(row["key_fp"], expected_fp_a)
            self.assertEqual(quota.exhausted_models(store, now=now), expected_ladder)
            self.assertFalse(quota.quota_available(store, use_fallback=True))
            self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), now + 3600)

        with store.connect() as db:
            raw_records = json.dumps([tuple(r) for r in db.execute("SELECT * FROM records").fetchall()])
        self.assertNotIn(key_a, raw_records)
        self.assertNotIn(key_b, raw_records)

        # Con otra clave efectiva (p. ej. cambio de GEMINI_API_KEY sin pasar por UI), se ignora.
        with patch.dict(os.environ, {"GEMINI_API_KEY": key_b}):
            self.assertEqual(quota.exhausted_models(store, now=now), set())
            self.assertTrue(quota.quota_available(store, use_fallback=True))
            self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), 0.0)

        # Sin clave configurada, una fila etiquetada de otra clave tampoco bloquea.
        self.assertEqual(quota.exhausted_models(store, now=now), set())
        self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), 0.0)

        # Volver a la clave original recupera la cuota vigente de esa credencial.
        with patch.dict(os.environ, {"GEMINI_API_KEY": key_a}):
            self.assertEqual(quota.exhausted_models(store, now=now), expected_ladder)
            self.assertEqual(quota.quota_resume_time(store, use_fallback=True, now=now), now + 3600)

    def test_legacy_untagged_quota_row_remains_compatible(self):
        store = StateStore(self.s)
        now = time.time()
        store.put("gemini_quota", quota.MODEL, until=now + 3600)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "clave-ficticia-gamma-003"}):
            self.assertEqual(quota.exhausted_models(store, now=now), {quota.MODEL})
            self.assertEqual(quota.quota_resume_time(store, use_fallback=False, now=now), now + 3600)


if __name__ == "__main__":
    unittest.main()
