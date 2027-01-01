"""La base local: migraciones, huellas, registro, conversaciones y registro de actividad."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import test_hardening as base

from zoom2txt import config, logs
from zoom2txt.blackboard.registry import Registry, recording_key
from zoom2txt.knowledge import ingest_file, source_text
from zoom2txt.search import find_text
from zoom2txt.storage import SCHEMA_VERSION, StateStore, atomic_write, digest_cached, file_ok
from zoom2txt.workflow import WorkLedger


class StorageTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_schema_upgrade_backs_up_and_keeps_data(self):
        path = self.root / "old.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE records (namespace TEXT, kind TEXT, id TEXT, payload TEXT NOT NULL, "
                "updated REAL NOT NULL, PRIMARY KEY(namespace,kind,id))"
            )
            db.execute("INSERT INTO records VALUES ('ns', 'job', 'j1', '{\"status\":\"done\"}', 1.0)")
            db.execute("PRAGMA user_version=2")
        store = StateStore(self.s, path=path)
        backup = path.with_name(f"state-backup-v2-antes-de-v{SCHEMA_VERSION}.sqlite3")
        self.assertTrue(backup.is_file())
        with store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records").fetchone()[0], 1)
            columns = {row[1] for row in db.execute("PRAGMA table_info(knowledge_sources)")}
            self.assertIn("word_count", columns)
            self.assertIn("meta_json", {r[1] for r in db.execute("PRAGMA table_info(chat_messages)")})
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
        # Abrirla de nuevo no repite la migración ni crea otra copia.
        before = sorted(p.name for p in path.parent.glob("state-backup-*"))
        StateStore(self.s, path=path)
        self.assertEqual(before, sorted(p.name for p in path.parent.glob("state-backup-*")))

    def test_cached_digest_detects_changes(self):
        target = self.root / "clase.txt"
        atomic_write(target, "uno")
        first = digest_cached(target)
        self.assertEqual(first, digest_cached(target))
        self.assertTrue(file_ok(target, first, cached=True))
        atomic_write(target, "otro contenido")
        self.assertNotEqual(first, digest_cached(target))
        self.assertFalse(file_ok(target, first, cached=True))

    def test_processed_keys_matches_per_item_check(self):
        registry = Registry(self.s)
        done = self.root / "done.txt"
        atomic_write(done, base.VTT)
        registry.mark_done("c", "hecha", "Hecha", done)
        registry.mark_skipped("c", "omitida", "Omitida por el usuario")
        broken = self.root / "rota.txt"
        atomic_write(broken, base.VTT)
        registry.mark_done("c", "rota", "Rota", broken)
        atomic_write(broken, "modificada después")
        keys = registry.processed_keys()
        for meeting in ("hecha", "omitida", "rota", "inexistente"):
            self.assertEqual(
                recording_key("c", meeting) in keys, registry.is_processed("c", meeting), meeting
            )
        self.assertNotIn(recording_key("c", "rota"), keys)

    def test_overview_summarizes_inventory_by_week(self):
        ledger = WorkLedger(self.s)
        ledger.remember_courses([{"id": "c", "name": "Curso"}])
        ledger.remember_course(
            "c",
            "Curso",
            [
                dict(meeting_id="a", start_time="2026-03-31 18:00:00", duration=90, name="A"),
                dict(meeting_id="b", start_time="2026-04-07 18:00:00", duration=90, name="B"),
            ],
        )
        done = self.root / "a.txt"
        atomic_write(done, base.VTT)
        Registry(self.s).mark_done("c", "a", "A", done)
        overview = ledger.overview()
        self.assertEqual(overview["inventory"], 2)
        self.assertEqual(overview["transcribed"], 1)
        self.assertEqual([row["meeting_id"] for row in overview["pending"]], ["b"])
        self.assertEqual(overview["by_week"], {1: (1, 0), 2: (1, 1)})
        self.assertEqual(len(overview["pending"]), len(ledger.pending()))

    def test_chat_sessions_are_independent(self):
        store = StateStore(self.s)
        first = store.create_chat_session("c1", title="Curso")
        store.append_chat_message(first, "user", "hola", meta={"mode": "full"})
        second = store.create_chat_session("c1", title="Curso")
        self.assertNotEqual(first, second)
        sessions = store.list_chat_sessions("c1")
        self.assertEqual([s["id"] for s in sessions], [second, first])
        self.assertEqual(sessions[1]["first_question"], "hola")
        self.assertEqual(store.get_chat_messages(first)[0]["meta"], {"mode": "full"})
        store.delete_chat_session(second)
        self.assertEqual([s["id"] for s in store.list_chat_sessions("c1")], [first])
        self.assertEqual(store.list_chat_sessions("c2"), [])

    def test_a_version_3_database_is_upgraded_with_a_backup(self):
        store = StateStore(self.s)
        store.put("job", "uno", name="Clase")
        with closing(sqlite3.connect(store.path)) as db:
            db.execute("ALTER TABLE knowledge_sources DROP COLUMN index_version")
            db.execute("PRAGMA user_version=3")
            db.commit()
        upgraded = StateStore(self.s)
        self.assertEqual(upgraded.get("job", "uno")["name"], "Clase")
        with upgraded.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            columns = {r[1] for r in db.execute("PRAGMA table_info(knowledge_sources)")}
        self.assertIn("index_version", columns)
        self.assertTrue(store.path.with_name(f"state-backup-v3-antes-de-v{SCHEMA_VERSION}.sqlite3").exists())

    def test_a_version_4_database_keeps_its_sources_and_their_numbers(self):
        """Las citas de las conversaciones apuntan al número de la fuente."""
        store = StateStore(self.s)
        file = self.root / "libro.txt"
        file.write_text("La mediana resiste valores extremos.", encoding="utf-8")
        with closing(sqlite3.connect(store.path)) as db, db:
            sql = db.execute("SELECT sql FROM sqlite_master WHERE name = 'knowledge_sources'")
            old = sql.fetchone()[0].replace("file_path TEXT NOT NULL", "file_path TEXT UNIQUE NOT NULL")
            old = old.replace(",\n                UNIQUE (namespace, file_path)", "")
            db.execute("DROP TABLE knowledge_sources")
            db.execute(old)  # como era hasta la versión 4
            db.execute("PRAGMA user_version=4")
        with patch("zoom2txt.storage.SCHEMA_VERSION", 4):
            first = ingest_file(self.s, file, "c1", "Curso")
            last = ingest_file(self.s, self.transcript("otra"), "c1", "Curso")
            store.delete_knowledge_source(last)

        upgraded = StateStore(self.s)
        (source,) = upgraded.list_knowledge_sources("c1")
        self.assertEqual((source["id"], source["file_path"]), (first, str(file.resolve())))
        self.assertEqual(source_text(upgraded, first), file.read_text(encoding="utf-8"))
        self.assertTrue(find_text(upgraded, "mediana"))
        other = replace(self.s, zoom_user="otra@example.com")
        self.assertGreater(ingest_file(other, file, "c2", "Otro"), last)  # no repite uno borrado
        upgraded.delete_knowledge_source(first)
        with upgraded.connect() as db:
            chunks = db.execute("SELECT COUNT(DISTINCT source_id) FROM knowledge_chunks").fetchone()
        self.assertEqual(chunks, (1,))

    def transcript(self, name):
        path = self.s.transcripts_dir / f"{name}.txt"
        path.write_text(f"Texto de {name}.", encoding="utf-8")
        return path

    def test_activity_log_is_redacted_and_rotates(self):
        with patch.object(config, "DEBUG_DIR", self.root / "debug"):
            logs.write("[i] acceso con password=secreto123 de alguien@example.com")
            content = logs.log_path().read_text(encoding="utf-8")
            self.assertNotIn("secreto123", content)
            self.assertNotIn("alguien@example.com", content)
            self.assertIn("[OCULTO]", content)
            with patch.object(logs, "MAX_BYTES", 200):
                for index in range(30):
                    logs.write(f"línea de relleno número {index} " + "x" * 40)
            self.assertTrue(logs.log_path().with_name("actividad.log.1").is_file())
            self.assertIn("relleno", logs.tail(5))

    def test_wal_mode_fts5_tables_and_lossless_migration(self):
        """Verifica migración sin pérdida de datos, modo WAL, busy_timeout=30000 y FTS5 sincronizado."""
        db_path = self.root / "legacy_state.sqlite3"
        # Simular una base de datos de versión anterior con solo la tabla records
        with closing(sqlite3.connect(db_path)) as old_db, old_db:
            old_db.execute(
                "CREATE TABLE records (namespace TEXT, kind TEXT, id TEXT, payload TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(namespace,kind,id))"
            )
            old_db.execute(
                "INSERT INTO records VALUES ('ns1', 'job', 'j1', '{\"status\":\"done\"}', 100.0)"
            )

        store = StateStore(self.s, path=db_path)
        with store.connect() as db:
            journal = db.execute("PRAGMA journal_mode").fetchone()[0].lower()
            busy = db.execute("PRAGMA busy_timeout").fetchone()[0]
            fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
            self.assertEqual(journal, "wal")
            self.assertEqual(busy, 30000)
            self.assertEqual(fk, 1)

            # Verificar que los datos previos en records siguen intactos
            old_row = db.execute(
                "SELECT payload FROM records WHERE namespace='ns1' AND kind='job' AND id='j1'"
            ).fetchone()
            self.assertIsNotNone(old_row)

            # Verificar que las tablas nuevas existen
            tables = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                ).fetchall()
            }
            for expected in (
                "records",
                "courses",
                "knowledge_sources",
                "knowledge_chunks",
                "knowledge_chunks_fts",
                "chat_sessions",
                "chat_messages",
            ):
                self.assertIn(expected, tables)

            # Verificar ON DELETE CASCADE y sincronización con FTS5
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                """
                INSERT INTO knowledge_sources
                    (namespace, course_id, course_name, source_type, title, file_path, file_hash, is_active, created_at)
                VALUES (?, 'c1', 'Curso 1', 'transcript', 'Clase 1', '/tmp/c1.txt', 'h1', 1, '2026-10-27')
                """,
                (store.namespace,),
            )
            src_id = cur.lastrowid
            db.execute(
                """
                INSERT INTO knowledge_chunks (source_id, course_id, chunk_index, content, metadata_json)
                VALUES (?, 'c1', 0, 'Arquitectura de microservicios con eventos asíncronos', '{}')
                """,
                (src_id,),
            )

            fts_hit = db.execute(
                "SELECT chunk_id FROM knowledge_chunks_fts WHERE knowledge_chunks_fts MATCH '\"microservicios\"'"
            ).fetchall()
            self.assertEqual(len(fts_hit), 1)

            # Al borrar la fuente, ON DELETE CASCADE y el trigger deben limpiar chunks y FTS5
            db.execute("DELETE FROM knowledge_sources WHERE id = ?", (src_id,))
            rem_chunks = db.execute(
                "SELECT COUNT(*) FROM knowledge_chunks WHERE source_id = ?", (src_id,)
            ).fetchone()[0]
            rem_fts = db.execute(
                "SELECT COUNT(*) FROM knowledge_chunks_fts WHERE knowledge_chunks_fts MATCH '\"microservicios\"'"
            ).fetchone()[0]
            self.assertEqual(rem_chunks, 0)
            self.assertEqual(rem_fts, 0)


if __name__ == "__main__":
    unittest.main()
