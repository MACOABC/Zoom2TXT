"""T09 · Datos portátiles, aislamiento entre perfiles e importación clásica."""

import json
import sqlite3
import unittest
import zipfile
from contextlib import closing, suppress
from dataclasses import replace
from unittest.mock import patch

import test_hardening as base

from zoom2txt import APP_NAME, backup, config, edition_import, security
from zoom2txt.storage import StateStore

PRIVATE_LINK = "https://campus.zoom.us/rec/play/"
MATERIAL_LINK = "https://example.invalid/documento?token="
SECRETS = ("SECRETO123", "TEXTO456", "ANIDADO789", "DESCONOCIDO321")
LOCAL_ONLY = ("ai_usage", "gemini_quota", "study_deck")
JOB = "abc012345678abc012345678"
KEY = "clave-ficticia-123"


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def seed_history(store):
    store.put(
        "job",
        JOB,
        status="done",
        zoom_url=PRIVATE_LINK + SECRETS[0],
        extension_desconocida=MATERIAL_LINK + SECRETS[3],
        campo_sin_registrar="texto ordinario",
    )
    store.put("course", "c1", name="Curso", error="Error al abrir " + MATERIAL_LINK + SECRETS[1])
    store.put("recording", JOB, name="Mi clase", note="Enlace " + MATERIAL_LINK + SECRETS[1])
    store.put("catalog", JOB, course_id="c1", name="Mi clase")
    store.put("weekly_plan", "semana", course_id="c1")
    store.put(
        "meta",
        "current_courses",
        ids=["c1"],
        choices=[
            {"id": "c1", "name": "Curso", "detalle": {"nota": MATERIAL_LINK + SECRETS[2]}},
        ],
    )
    store.put("meta", "legacy_imported", imported=True)
    store.put("meta", "gemini_models", models=["modelo"])
    store.put("study_deck", "local", citations=[{"snippet": PRIVATE_LINK + SECRETS[0]}])
    for kind in (
        "quota",
        "daily_admissions",
        "ai_usage",
        "gemini_quota",
        "ai_model_state",
        "material",
    ):
        store.put(kind, "local", value="estado del donante")


def old_zip(root, store):
    """Formato 1 de la edición previa, con la SQLite completa del donante."""
    destination = root / "clasico.zip"
    with zipfile.ZipFile(destination, "w") as archive:
        archive.write(store.backup(), "state.sqlite3")
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "app": APP_NAME,
                    "format_version": 1,
                    "source_namespace": store.namespace,
                }
            ),
        )
    return destination


class PortableHistoryTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_export_contains_only_portable_rows_and_no_private_text_in_database_bytes(self):
        store = StateStore(self.s)
        seed_history(store)
        other = StateStore(replace(self.s, zoom_user="perfil-B"))
        other.put("job", "trabajo-b", status="pending")
        session = store.create_chat_session("c1")
        store.append_chat_message(session, "user", "CONSULTA_PRIVADA")
        archive = backup.export_history(self.s, self.root / "portatil.zip")
        with zipfile.ZipFile(archive) as zf:
            data = zf.read("state.sqlite3")
            manifest = json.loads(zf.read("manifest.json"))
        copy = self.root / "inspeccion.sqlite3"
        copy.write_bytes(data)
        with closing(sqlite3.connect(copy)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            rows = db.execute("SELECT namespace,kind,id,payload FROM records").fetchall()
        self.assertEqual(tables, [("records",)])
        self.assertEqual({row[0] for row in rows}, {store.namespace})
        self.assertEqual({row[1] for row in rows}, set(backup.PORTABLE_KINDS))
        self.assertEqual(
            {row[1] for row in rows},
            {"job", "recording", "catalog", "course", "weekly_plan", "meta"},
        )
        self.assertEqual(
            {key for _, kind, key, _ in rows if kind == "meta"},
            {"current_courses", "legacy_imported"},
        )
        self.assertIn(("job", JOB), [(kind, key) for _, kind, key, _ in rows])
        for _, _, _, payload in rows:
            fields = json.loads(payload)
            for unknown in ("zoom_url", "extension_desconocida", "campo_sin_registrar"):
                self.assertNotIn(unknown, fields)
        for secret in (*SECRETS, "rec/play", "CONSULTA_PRIVADA", "trabajo-b"):
            self.assertFalse(secret.encode() in data, f"SQLite exportada contiene {secret}")
        self.assertTrue(
            {
                "conversaciones",
                "fragmentos de fuentes",
                "mazos de estudio",
                "contadores de uso",
            }.issubset(manifest["excluded"])
        )

    def check_restore(self, classic):
        donor_settings = replace(self.s, zoom_user="donante")
        donor_dir = self.root / "donante"
        donor_dir.mkdir()
        with patch.object(config, "DATA_DIR", donor_dir):
            donor = StateStore(donor_settings)
            seed_history(donor)
            archive = (
                old_zip(donor_dir, donor)
                if classic
                else backup.export_history(donor_settings, self.root / "portatil.zip")
            )
        current = StateStore(self.s)
        before = {
            kind: current.put(kind, "local", value="valor previo local") for kind in LOCAL_ONLY
        }
        merged, _ = backup.restore_history(self.s, archive)
        self.assertEqual(merged, 7)
        self.assertEqual(current.get("job", JOB)["status"], "done")
        self.assertEqual(current.get("catalog", JOB)["name"], "Mi clase")
        self.assertEqual(
            {kind: current.get_many(kind) for kind in LOCAL_ONLY},
            {kind: {"local": before[kind]} for kind in LOCAL_ONLY},
        )
        with current.connect() as db:
            rows = db.execute(
                "SELECT kind,id,payload FROM records WHERE namespace=?", (current.namespace,)
            ).fetchall()
        self.assertEqual(
            {key for kind, key, _ in rows if kind == "meta"}, {"current_courses", "legacy_imported"}
        )
        text = "\n".join(payload for _, _, payload in rows)
        for secret in (
            *SECRETS,
            "zoom_url",
            "extension_desconocida",
            "campo_sin_registrar",
            PRIVATE_LINK,
        ):
            self.assertNotIn(secret, text)

    def test_restore_new_zip(self):
        self.check_restore(classic=False)

    def test_restore_complete_v1_database(self):
        self.check_restore(classic=True)

    def test_restore_skips_or_rejects_job_id_outside_cache(self):
        witness = self.root / "testigo"
        witness.mkdir()
        marker = witness / "conservar.txt"
        marker.write_bytes(b"testigo")
        donor = StateStore(replace(self.s, zoom_user="donante"), path=self.root / "donante.sqlite3")
        invalid = str(witness.resolve())
        donor.put("job", invalid, status="done", txt=str(marker))
        archive = old_zip(self.root, donor)
        with suppress(ValueError, RuntimeError, OSError):
            backup.restore_history(self.s, archive)
        self.assertEqual(marker.read_bytes(), b"testigo")
        self.assertFalse(StateStore(self.s).get("job", invalid))


class ProfileIsolationTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_foreign_chat_ids_never_read_modify_or_delete_messages(self):
        owner = StateStore(replace(self.s, zoom_user="perfil-B"))
        other = StateStore(self.s)
        sid = owner.create_chat_session("c1", title="Sesión B")
        owner.append_chat_message(sid, "user", "Pregunta del segundo perfil")
        before = owner.get_chat_messages(sid)
        self.assertEqual(other.get_chat_messages(sid), [])
        self.assertEqual(other.append_chat_message(sid, "assistant", "Mensaje ajeno"), 0)
        self.assertIs(other.delete_chat_session(sid), False)
        self.assertEqual(owner.get_chat_messages(sid), before)
        self.assertEqual([s["id"] for s in owner.list_chat_sessions("c1")], [sid])
        self.assertIs(owner.delete_chat_session(sid), True)
        self.assertEqual(owner.get_chat_messages(sid), [])
        self.assertEqual(owner.list_chat_sessions("c1"), [])


class ClassicImportTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def folders(self, **settings):
        source = self.root / "clasica"
        target = self.root / "gemini"
        source.mkdir()
        target.mkdir()
        write_json(source / "settings.json", settings)
        return source, target

    def assert_encrypted_key(self, target, key):
        path = target / "gemini_key.json"
        self.assertEqual(json.loads(path.read_bytes())["zoom2txt_encrypted"], 1)
        self.assertNotIn(key.encode(), path.read_bytes())
        self.assertEqual(security.read_private_json(path, migrate=False)["api_key"], key)

    def test_plain_classic_key_file_is_encrypted(self):
        source, target = self.folders()
        write_json(source / "gemini_key.json", {"api_key": KEY})
        self.assertEqual(
            edition_import.import_classic_data(source, target)["gemini_key"], "importada"
        )
        self.assert_encrypted_key(target, KEY)
        self.assertEqual(json.loads((source / "gemini_key.json").read_bytes()), {"api_key": KEY})

    def test_key_in_classic_settings_is_migrated(self):
        source, target = self.folders(gemini_api_key=KEY)
        self.assertEqual(
            edition_import.import_classic_data(source, target)["gemini_key"], "importada"
        )
        self.assertNotIn("gemini_api_key", json.loads((target / "settings.json").read_bytes()))
        self.assert_encrypted_key(target, KEY)
        self.assertEqual(json.loads((source / "settings.json").read_bytes())["gemini_api_key"], KEY)

    def test_encrypted_classic_key_is_copied_byte_for_byte(self):
        source, target = self.folders()
        encrypted = source / "gemini_key.json"
        security.write_private_json(encrypted, {"api_key": KEY})
        # Un espacio JSON insignificante distingue una copia de un nuevo cifrado.
        encrypted.write_bytes(encrypted.read_bytes() + b"\n ")
        original = encrypted.read_bytes()
        self.assertEqual(
            edition_import.import_classic_data(source, target)["gemini_key"], "importada"
        )
        self.assertEqual((target / "gemini_key.json").read_bytes(), original)
        self.assert_encrypted_key(target, KEY)

    def test_existing_encrypted_destination_key_takes_precedence(self):
        source, target = self.folders(gemini_api_key=KEY)
        write_json(source / "gemini_key.json", {"api_key": KEY})
        security.write_private_json(target / "gemini_key.json", {"api_key": "clave-actual-456"})
        before = (target / "gemini_key.json").read_bytes()
        self.assertEqual(
            edition_import.import_classic_data(source, target)["gemini_key"], "conservada"
        )
        self.assertEqual((target / "gemini_key.json").read_bytes(), before)
        self.assert_encrypted_key(target, "clave-actual-456")
        self.assertNotIn("gemini_api_key", json.loads((target / "settings.json").read_bytes()))

    def test_failed_encryption_never_copies_cleartext_to_destination(self):
        source, target = self.folders(gemini_api_key=KEY)
        write_json(source / "gemini_key.json", {"api_key": KEY})
        with patch.object(security, "_protect", side_effect=RuntimeError("Cifrado no disponible")):
            summary = edition_import.import_classic_data(source, target)
        for path in target.rglob("*"):
            if path.is_file():
                self.assertNotIn(KEY.encode(), path.read_bytes(), str(path))
        self.assertEqual(summary["gemini_key"], "no_importada")
        self.assertNotIn("gemini_api_key", json.loads((target / "settings.json").read_bytes()))

    def test_classic_database_without_records_has_zero_jobs(self):
        source, target = self.folders()
        with closing(sqlite3.connect(source / "state.sqlite3")) as db:
            db.execute("CREATE TABLE version_anterior (id INTEGER)")
            db.commit()
        summary = edition_import.import_classic_data(source, target)
        self.assertEqual(summary["jobs"], 0)
        self.assertEqual(summary["gemini_key"], "sin_clave")
