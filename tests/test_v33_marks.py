"""Marcas aproximadas, integridad del ensamblado y escritura final de una clase."""

from __future__ import annotations

import re
import unittest

import test_hardening as base
from v33_cache_fixtures import ScriptedTranscriber, make_job, save_manifest, sentences, write_cache

from zoom2txt.transcription import gemini_engine as ge
from zoom2txt.transcription import quota, timing

MARK = re.compile(r"\[~\d+:\d\d\]")


class MarksTests(unittest.TestCase):
    setUp = base.HardeningTests.setUp
    tearDown = base.HardeningTests.tearDown

    def test_five_minute_boundaries_and_original_words(self):
        original = sentences()
        marked = timing.approximate_marks(original, 0, 1200, [])
        expected = ["[~0:00]", "[~0:05]", "[~0:10]", "[~0:15]"]
        self.assertEqual(MARK.findall(marked), expected)
        self.assertEqual([p.split()[0] for p in marked.split("\n\n")], expected)
        self.assertEqual(MARK.sub("", marked).split(), original.split())
        self.assertEqual(timing.spoken_words(marked), 200)
        self.assertEqual(timing.approximate_marks("", 0, 1200, []), "")

    def test_first_sentence_starts_at_first_voiced_interval_and_includes_offset(self):
        for start, silences, first in (
            (0, [(0, 600)], "[~0:10]"),
            (1200, [], "[~0:20]"),
            (3900, [], "[~1:05]"),
        ):
            with self.subTest(start=start, silences=silences):
                result = timing.approximate_marks(sentences(), start, 1200, silences)
                self.assertTrue(result.startswith(first + " "), result[:70])
                self.assertEqual(MARK.sub("", result).split(), sentences().split())

    def test_job_applies_marks_only_to_assembled_text_and_preserves_spoken_count(self):
        original = sentences()
        for index, options in enumerate(({}, {"time_marks": True}), start=1):
            with self.subTest(options=options):
                fake = ScriptedTranscriber(original)
                job, _ = make_job(
                    self, fake, key=str(index) * 24, analysis=(180, [], []), **options
                )
                text = job.run()
                if options:
                    self.assertTrue(text.startswith("[~0:00] "))
                else:
                    self.assertEqual(text, original)
                self.assertEqual(job.stats["words"], 200)
                self.assertEqual(
                    (job.workspace / "tramo_01.txt").read_text(encoding="utf-8").strip(), original
                )
                self.assertEqual(job.assembled.text, text)
                self.assertEqual(fake.calls, [180])

    def test_all_silent_spans_produce_no_transcript(self):
        fake = ScriptedTranscriber()
        job, log = make_job(self, fake, analysis=(800, [(0, 800)], [(0, 800)]), chunk_seconds=400)
        self.assertEqual(job.run(), "")
        self.assertEqual(fake.calls, [])
        self.assertTrue(job.assembled.no_speech)
        with self.assertRaisesRegex(RuntimeError, "No se detectó voz"):
            ge.finish_class(job.assembled, "Silencio", self.s.transcripts_dir)
        self.assertEqual(list(self.s.transcripts_dir.rglob("*.txt")), [])

    def test_cleanup_can_be_deferred_and_repeated(self):
        original = sentences()
        fake = ScriptedTranscriber(original)
        job, log = make_job(self, fake, analysis=(180, [], []))
        txt, stats = ge.transcribir_con_gemini(
            job.media,
            "Clase",
            self.s.transcripts_dir,
            job.workspace,
            "x",
            log.append,
            transcriber=fake,
            time_marks=True,
            cleanup=False,
        )
        self.assertTrue(txt.read_text(encoding="utf-8").startswith("[~0:00] "))
        self.assertEqual(stats["words"], 200)
        self.assertTrue((job.workspace / "manifest.json").is_file())
        ge.cleanup_workspace(job.workspace)
        self.assertFalse(job.workspace.exists())
        ge.cleanup_workspace(job.workspace)
        self.assertFalse(job.workspace.exists())

    def test_complete_cache_retains_per_piece_metadata_even_without_chunk_seconds(self):
        workspace, manifest = write_cache(
            self.s, "a" * 24, ["uno dos", "tres"], warnings=[["primer aviso"], ["otro aviso"]]
        )
        del manifest["chunk_seconds"]
        save_manifest(workspace, manifest)
        result = ge.assemble_cached(workspace, expected_source=manifest["source"])
        self.assertIsInstance(result, ge.AssembledClass)
        self.assertEqual(result.text, "uno dos\n\ntres")
        self.assertEqual(result.words, 3)
        self.assertEqual(result.warnings, ["primer aviso", "otro aviso"])
        self.assertTrue(result.quality_known)
        self.assertFalse(result.no_speech)
        self.assertEqual(result.stats["models"], {quota.MODEL: 2})
        self.assertEqual(
            result.stats["piece_spans"],
            [
                {"start": 0, "duration": 600, "words": 2, "models": [quota.MODEL]},
                {"start": 600, "duration": 600, "words": 1, "models": [quota.MODEL]},
            ],
        )
        del manifest["done"]["1"]["warnings"]
        save_manifest(workspace, manifest)
        legacy = ge.assemble_cached(workspace)
        self.assertFalse(legacy.quality_known)
        self.assertEqual(legacy.warnings, ["primer aviso"])

    def test_wrong_source_incomplete_or_corrupt_cache_cannot_be_assembled(self):
        for reason in ("source", "entry", "file", "sha256", "pieces", "json", "manifest"):
            with self.subTest(reason=reason):
                workspace, manifest = write_cache(self.s, "b" * 24, ["primero", "segundo"])
                path = workspace / manifest["done"]["1"]["file"]
                expected = manifest["source"]
                if reason == "source":
                    expected = "otro video"
                elif reason == "entry":
                    del manifest["done"]["1"]
                elif reason == "file":
                    path.unlink()
                elif reason == "sha256":
                    path.write_text("dañado", encoding="utf-8")
                elif reason == "pieces":
                    manifest["pieces"] = []
                save_manifest(workspace, manifest)
                if reason == "json":
                    (workspace / "manifest.json").write_text("{", encoding="utf-8")
                if reason == "manifest":
                    (workspace / "manifest.json").unlink()
                self.assertIsNone(ge.assemble_cached(workspace, expected_source=expected))

    def test_manifest_rejects_a_piece_stored_outside_its_workspace(self):
        workspace, manifest = write_cache(self.s, "c" * 24, ["texto testigo"])
        piece = workspace / manifest["done"]["0"]["file"]
        witness = workspace.parent / "testigo.txt"
        witness.write_bytes(piece.read_bytes())
        for filename in (str(witness), "../testigo.txt"):
            with self.subTest(file=filename):
                manifest["done"]["0"]["file"] = filename
                save_manifest(workspace, manifest)
                self.assertIsNone(ge.assemble_cached(workspace))
                self.assertEqual(witness.read_text(encoding="utf-8"), "texto testigo")

    def test_empty_sent_audio_has_a_different_outcome_from_silence(self):
        workspace, manifest = write_cache(self.s, "d" * 24, [""], sent=[True])
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    del manifest["done"]["0"]["sent"]
                    save_manifest(workspace, manifest)
                result = ge.assemble_cached(workspace)
                self.assertFalse(result.no_speech)
                with self.assertRaisesRegex(RuntimeError, "Gemini no devolvió texto"):
                    ge.finish_class(result, "Clase", self.s.transcripts_dir)
                self.assertEqual(list(self.s.transcripts_dir.rglob("*.txt")), [])

    def test_write_transcript_rejects_empty_and_backs_up_previous_text(self):
        folder = self.s.transcripts_dir
        with self.assertRaises(ValueError):
            ge.write_transcript(folder, "Clase", "  \n ")
        self.assertEqual(list(folder.iterdir()), [])
        txt = ge.write_transcript(folder, "Clase", "  Primer texto.  ")
        self.assertEqual(txt, folder / "Clase_Para_NotebookLM.txt")
        self.assertEqual(txt.read_text(encoding="utf-8"), "Primer texto.\n")
        same = ge.write_transcript(folder, "Clase", "Primer texto.")
        previous = txt.with_name(txt.name + ".previous")
        self.assertEqual(same, txt)
        self.assertFalse(previous.exists())
        ge.write_transcript(folder, "Clase", "Segundo texto.")
        self.assertEqual(previous.read_text(encoding="utf-8"), "Primer texto.\n")
        self.assertEqual(txt.read_text(encoding="utf-8"), "Segundo texto.\n")
