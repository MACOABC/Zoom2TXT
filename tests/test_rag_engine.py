"""El asistente: qué lee de tus clases, cómo cita y qué hace si algo falla."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import numpy as np
from assistant_fixtures import AssistantTestCase, long_text

from zoom2txt import study
from zoom2txt.ai_gateway import AIError
from zoom2txt.ai_models import describe
from zoom2txt.rag_engine import (
    NO_INFO_RESPONSE,
    STRICT_SYSTEM_PROMPT,
    RAGEngine,
    RateLimitExceededError,
    chunk_text,
    cited_numbers,
    cosine_similarity,
    deserialize_embedding,
    extract_sections_from_file,
    ingest_file,
    search_query,
    serialize_embedding,
    stitch_chunks,
    sync_existing_transcripts,
)
from zoom2txt.storage import StateStore, atomic_write


class KnowledgeEngineTests(AssistantTestCase):
    def test_text_helpers(self):
        words = [f"w{i}" for i in range(300)]
        first, second = " ".join(words[:200]), " ".join(words[100:300])
        self.assertEqual(stitch_chunks([first, second]).split(), words)
        self.assertEqual(stitch_chunks(["uno dos", "tres cuatro"]), "uno dos\n\ntres cuatro")
        self.assertEqual(cited_numbers("a [1] b [2, 3] c [5-7] d [1] e [9 y 10]"), [1, 2, 3, 5, 6, 7, 9, 10])
        self.assertEqual(cited_numbers("vector [x] y lista [a, b]"), [])
        history = [{"role": "user", "content": "Explica la varianza"}, {"role": "assistant", "content": "…"}]
        self.assertIn("varianza", search_query("¿y eso cómo se calcula?", history))
        standalone = "¿Qué diferencia hay entre covarianza y correlación de Pearson?"
        self.assertEqual(search_query(standalone, history), standalone)
        self.assertEqual(search_query("hola", None), "hola")

    def test_small_scope_uses_whole_sources_and_large_scope_retrieves(self):
        sid = self.source("Redes_Semana02", long_text("osi"))
        engine = RAGEngine(self.s)
        self.assertGreater(engine.store.list_knowledge_sources(all_courses=True)[0]["word_count"], 2000)
        plan = engine.build_context("modelo", course_id="c1")
        self.assertEqual(plan.mode, "full")
        # Entera, pero en pasajes numerados: cada cita puede señalar su minuto.
        self.assertGreater(len(plan.passages), 1)
        self.assertEqual({p.source_id for p in plan.passages}, {sid})
        self.assertTrue(all(p.locator.startswith("min ~") for p in plan.passages))
        self.assertEqual(" ".join(p.text for p in plan.passages).split(), long_text("osi").split())
        self.assertEqual(sum(len(p.text.split()) for p in plan.passages), plan.words)
        with patch.dict("zoom2txt.rag_engine.FULL_CONTEXT_WORDS", {"chat": 500, "deep": 500}):
            retrieval = engine.build_context("tema osi número 3", course_id="c1", top_k=2)
            self.assertEqual(retrieval.mode, "retrieval")
            self.assertLess(retrieval.words, plan.words)
            sample = engine.build_context("guía", course_id="c1", task="deep")
            self.assertEqual(sample.mode, "sample")
            self.assertTrue(sample.passages)
        self.assertEqual(engine.build_context("x", course_id="otro").mode, "none")
        self.assertEqual(engine.build_context("x", course_id="c1", active_source_ids=[]).mode, "none")

    def test_adjacent_fragments_merge_into_one_numbered_passage(self):
        self.source("Algebra_Semana03", long_text("matriz"))
        engine = RAGEngine(self.s)
        chunks, _ = engine.retrieve("tema matriz", course_id="c1", top_k=8, use_embeddings=False)
        passages = engine.passages_from_chunks(chunks)
        self.assertEqual([p.number for p in passages], list(range(1, len(passages) + 1)))
        self.assertLess(len(passages), len(chunks))
        block = engine.format_sources_block(passages)
        self.assertTrue(block.startswith("<fuentes>") and block.endswith("</fuentes>"))
        self.assertIn("### Clase: Algebra_Semana03 · Curso: Curso 1\n[1] (min ~", block)

    def test_ask_sends_history_sources_and_returns_numbered_citations(self):
        self.source("Stats_Semana01", "La varianza mide la dispersión respecto de la media.")
        self.source("Stats_Semana02", "La covarianza relaciona dos variables aleatorias.")
        self.s.use_semantic_embeddings = False
        captured = {}

        def generate(*, model, contents, config):
            captured.update(model=model, contents=contents, config=config)
            return NS(
                text="La varianza mide la dispersión [1]. No aparece en [7].",
                usage_metadata=NS(prompt_token_count=120, candidates_token_count=15),
            )

        self.client.models.generate_content.side_effect = generate
        history = [
            {"role": "user", "content": "¿Qué vimos en la primera clase?"},
            {"role": "assistant", "content": "Vimos medidas de dispersión [1]."},
        ]
        engine = RAGEngine(self.s)
        resp = engine.ask("¿y eso cómo se interpreta?", course_id="c1", history=history)
        contents = captured["contents"]
        self.assertEqual([c["role"] for c in contents], ["user", "model", "user"])
        final = contents[-1]["parts"][0]["text"]
        self.assertIn("<fuentes>", final)
        self.assertIn("### Clase: Stats_Semana01 · Curso: Curso 1\n[1] (min ~1)", final)
        self.assertIn("### Clase: Stats_Semana02 · Curso: Curso 1\n[2] (min ~1)", final)
        self.assertIn("¿y eso cómo se interpreta?", final)
        self.assertEqual(resp.mode, "full")
        self.assertEqual([c["n"] for c in resp.citations], [1])  # el 7 no existe: no se cita
        self.assertEqual(resp.citations[0]["source_title"], "Stats_Semana01")
        self.assertTrue(resp.citations[0]["path"].endswith("Stats_Semana01_Para_NotebookLM.txt"))
        self.assertEqual((resp.input_tokens, resp.output_tokens), (120, 15))
        self.assertEqual(describe(captured["model"]).tier, "lite")

    def test_tutor_mode_and_general_answers_are_labelled(self):
        from zoom2txt.rag_engine import GENERAL_NOTE, STRICT_SYSTEM_PROMPT, TUTOR_SYSTEM_PROMPT

        self.source("Fisica_Semana01", "La segunda ley de Newton relaciona fuerza y aceleración.")
        self.s.use_semantic_embeddings = False
        systems = []

        def generate(*, model, contents, config):
            systems.append(config.system_instruction)
            return NS(text="Respuesta sin numerar.")

        self.client.models.generate_content.side_effect = generate
        engine = RAGEngine(self.s)
        strict = engine.ask("¿Qué dice Newton?", course_id="c1")
        tutor = engine.ask("¿Qué dice Newton?", course_id="c1", grounding="tutor")
        general = engine.ask("¿Qué es una integral?", course_id="c1", active_source_ids=[])
        self.assertEqual(systems[0], STRICT_SYSTEM_PROMPT)
        self.assertEqual(systems[1], TUTOR_SYSTEM_PROMPT)
        self.assertEqual(tutor.grounding, "tutor")
        # Sin números en la respuesta se conserva la procedencia como cita implícita.
        self.assertTrue(strict.citations and strict.citations[0]["implicit"])
        self.assertEqual(general.mode, "general")
        self.assertTrue(general.answer.startswith(GENERAL_NOTE))
        self.assertEqual(general.citations, [])

    def test_full_context_over_quota_falls_back_to_fragments(self):
        self.source("Quimica_Semana04", long_text("enlace"))
        self.s.use_semantic_embeddings = False
        sizes = []

        def generate(*, model, contents, config):
            size = len(contents[-1]["parts"][0]["text"].split())
            sizes.append(size)
            if size > 1800:
                raise RuntimeError("429 RESOURCE_EXHAUSTED tokens per minute, retry in 12s")
            return NS(text="Con fragmentos [1].")

        self.client.models.generate_content.side_effect = generate
        resets = []
        engine = RAGEngine(self.s)
        resp = engine.ask(
            "tema enlace número 2", course_id="c1", top_k=1, on_reset=lambda: resets.append(1)
        )
        self.assertEqual(resp.mode, "retrieval")
        self.assertEqual(resp.answer, "Con fragmentos [1].")
        self.assertLess(sizes[-1], sizes[0])
        self.assertEqual(resets, [1])

    def test_semantic_rerank_uses_task_types_and_caches_vectors(self):
        import numpy as np

        self.source("Bio_Semana01", "La mitocondria produce energía celular mediante respiración.")
        self.source("Bio_Semana02", "El cloroplasto realiza la fotosíntesis en células vegetales.")
        self.s.use_semantic_embeddings = True
        calls = []

        def embed(*, model, contents, config):
            calls.append((config.task_type, contents))
            if config.task_type == "RETRIEVAL_QUERY":
                return NS(embeddings=[NS(values=[0.0, 1.0, 0.0])])
            texts = contents if isinstance(contents, list) else [contents]
            return NS(
                embeddings=[
                    NS(values=[0.0, 1.0, 0.0] if "cloroplasto" in t else [1.0, 0.0, 0.0])
                    for t in texts
                ]
            )

        self.client.models.embed_content.side_effect = embed
        engine = RAGEngine(self.s)
        chunks, used = engine.retrieve("energía de la planta", course_id="c1")
        self.assertTrue(used)
        self.assertIn("cloroplasto", chunks[0].content)
        self.assertEqual([c[0] for c in calls], ["RETRIEVAL_QUERY", "RETRIEVAL_DOCUMENT"])
        engine.retrieve("energía de la planta", course_id="c1")
        self.assertEqual([c[0] for c in calls][2:], ["RETRIEVAL_QUERY"])  # documentos ya en caché
        stats = engine.store.knowledge_stats()
        self.assertEqual((stats["sources"], stats["embedded"]), (2, 2))
        self.assertEqual(np.dtype("float32").itemsize * 3, 12)

    def test_folder_sync_never_moves_a_source_to_a_guessed_course(self):
        from zoom2txt.rag_engine import sync_existing_transcripts

        sid = self.source("Calculo_Semana01", "Derivadas e integrales.", "calc", "Cálculo I")
        stats = sync_existing_transcripts(self.s)
        self.assertEqual(stats["indexed"], 1)
        source = StateStore(self.s).list_knowledge_sources(all_courses=True)[0]
        self.assertEqual((source["id"], source["course_id"], source["course_name"]), (sid, "calc", "Cálculo I"))
        # Un curso indicado de forma explícita sí reubica la fuente.
        path = Path(source["file_path"])
        ingest_file(self.s, path, course_id="mate", course_name="Matemática")
        moved = StateStore(self.s).list_knowledge_sources(all_courses=True)[0]
        self.assertEqual((moved["id"], moved["course_id"]), (sid, "mate"))
        # Y una fuente sin curso conocido adopta el que la app logre identificar.
        loose = self.s.transcripts_dir / "Suelto_Para_NotebookLM.txt"
        atomic_write(loose, "Texto suelto.")
        loose_id = ingest_file(self.s, loose, course_id="general", course_name="General")
        ingest_file(self.s, loose)
        again = {s["id"]: s for s in StateStore(self.s).list_knowledge_sources(all_courses=True)}
        self.assertEqual(again[loose_id]["course_id"], "Suelto")

    def test_local_full_text_search_needs_no_key(self):
        self.source("Historia_Semana05", "El virreinato del Perú se creó en 1542 por Carlos I.")
        engine = RAGEngine(self.s)
        hits = engine.search_text("virreinato")
        self.assertEqual(len(hits), 1)
        self.assertIn("[[virreinato]]", hits[0]["snippet"])
        self.assertEqual(hits[0]["title"], "Historia_Semana05")
        self.assertEqual(engine.search_text("inexistente"), [])
        self.assertEqual(engine.search_text("   "), [])
        self.assertIn("1542", engine.source_text(hits[0]["source_id"]))

    def test_study_tools_parse_validate_and_persist(self):
        self.source("Derecho_Semana02", long_text("contrato", paragraphs=4))
        self.s.use_semantic_embeddings = False
        captured = {}

        def generate(*, model, contents, config):
            captured.update(model=model, mime=config.response_mime_type, contents=contents)
            if "simulacro" in contents:
                return NS(
                    text='{"questions": [{"question": "¿Qué es un contrato?", "options": ["A1", "B1", "C1", "D1"], '
                    '"answer": "B", "explanation": "Acuerdo de voluntades.", "source": 1}, '
                    '{"question": "mala", "options": ["sola"], "answer": 0}]}'
                )
            return NS(
                text='```json\n{"cards": [{"front": "Contrato", "back": "Acuerdo de voluntades", "source": 1}, '
                '{"front": "contrato", "back": "duplicada"}, {"front": "", "back": "vacía"}]}\n```'
            )

        self.client.models.generate_content.side_effect = generate
        engine = RAGEngine(self.s)
        cards = engine.generate_study("flashcards", course_id="c1", count=6, title="Derecho")
        quiz = engine.generate_study("quiz", course_id="c1", focus="obligaciones")
        with self.assertRaises(RuntimeError):
            engine.generate_study("flashcards", course_id="c1", active_source_ids=[])
        with self.assertRaises(ValueError):
            engine.generate_study("resumen", course_id="c1")
        self.assertEqual(captured["mime"], "application/json")
        self.assertEqual(describe(captured["model"]).tier, "flash")  # tarea profunda
        self.assertIn("obligaciones", captured["contents"])
        self.assertEqual(len(cards.items), 1)
        self.assertEqual(cards.citations[0]["n"], 1)
        self.assertEqual(len(quiz.items), 1)
        self.assertEqual(quiz.items[0]["answer"], 1)  # «B» → índice 1
        store = engine.store
        deck_id = study.save_deck(store, quiz, "c1")
        study.record_attempt(store, deck_id, 1, 1)
        saved = study.list_decks(store, "quiz")[0]
        self.assertEqual((saved["title"], saved["attempts"][0]["score"]), ("Simulacro", 1))
        study.delete_deck(store, deck_id)
        self.assertEqual(study.list_decks(store), [])
        self.assertEqual(study.flashcards_to_csv(cards.items), "Contrato,Acuerdo de voluntades\n")
        exported = study.quiz_to_markdown("Derecho", quiz.items, {0: 2})
        self.assertIn("- [x] B) B1", exported)
        self.assertIn("C) C1  ← tu respuesta", exported)

    def test_bad_study_payload_is_a_friendly_error(self):
        self.source("Etica_Semana01", "La ética estudia la moral.")
        self.client.models.generate_content.return_value = NS(text='{"cards": []}')
        with self.assertRaises(AIError) as ctx:
            RAGEngine(self.s).generate_study("flashcards", course_id="c1")
        self.assertIn("tarjetas válidas", str(ctx.exception))

    def test_smart_text_chunker_bounds_and_overlap(self):
        """Verifica que el Text Chunker genere bloques de ~600-800 palabras con solapamiento de 100 palabras."""
        paragraphs = []
        for p_idx in range(12):
            words = [f"palabra_{p_idx}_{w}" for w in range(180)]
            paragraphs.append(" ".join(words))
        full_text = "\n\n".join(paragraphs)  # 2160 palabras en 12 párrafos

        chunks = chunk_text(
            full_text,
            target_words=650,
            max_words=800,
            overlap_words=100,
            is_transcript=True,
        )
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks[:-1]:
            w_count = len(ch.content.split())
            self.assertGreaterEqual(w_count, 600)
            self.assertLessEqual(w_count, 800)
            self.assertIn("approx_minute", ch.metadata)

        # Verificar que las últimas 100 palabras del primer bloque están al inicio del segundo bloque
        first_tail = chunks[0].content.split()[-100:]
        second_head = chunks[1].content.split()[:100]
        self.assertEqual(first_tail, second_head)

    def test_multi_format_material_extraction_and_hash_deduplication(self):
        """Verifica la ingesta de transcripciones y materiales (.pdf, .pptx, .docx, .txt) y SHA-256."""
        from docx import Document
        from pptx import Presentation
        from pypdf import PdfWriter

        # 1. TXT / Transcripción
        txt_path = self.s.transcripts_dir / "IngenieriaSoftware_Semana01_Para_NotebookLM.txt"
        atomic_write(
            txt_path,
            "El patrón Repository desacopla la lógica de dominio del acceso a datos SQLite.",
        )
        sid1 = ingest_file(
            self.s,
            txt_path,
            course_id="ing-soft",
            course_name="Ingeniería de Software",
            source_type="transcript",
        )
        self.assertIsNotNone(sid1)

        # Re-ingestar sin cambios no debe duplicar ni recrear chunks
        sid1_again = ingest_file(
            self.s,
            txt_path,
            course_id="ing-soft",
            course_name="Ingeniería de Software",
            source_type="transcript",
        )
        self.assertEqual(sid1, sid1_again)

        # 2. PPTX
        pptx_path = self.s.materials_dir / "Diapositivas_Semana01.pptx"
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[0])
        slide.shapes.title.text = " Principios SOLID "
        slide.placeholders[1].text = "Inversión de dependencias y responsabilidad única."
        prs.save(str(pptx_path))
        pptx_sections = extract_sections_from_file(pptx_path)
        self.assertEqual(len(pptx_sections), 1)
        self.assertEqual(pptx_sections[0].metadata["slide"], 1)
        self.assertIn("SOLID", pptx_sections[0].text)
        sid_pptx = ingest_file(
            self.s,
            pptx_path,
            course_id="ing-soft",
            course_name="Ingeniería de Software",
        )
        self.assertIsNotNone(sid_pptx)

        # 3. DOCX
        docx_path = self.s.materials_dir / "Silabo_Curso.docx"
        doc = Document()
        doc.add_heading("Evaluación Parcial", level=1)
        doc.add_paragraph("El examen parcial abarca hasta la semana 7 del curso.")
        doc.save(str(docx_path))
        docx_sections = extract_sections_from_file(docx_path)
        self.assertEqual(len(docx_sections), 1)
        self.assertEqual(docx_sections[0].metadata.get("section"), "Evaluación Parcial")
        sid_docx = ingest_file(
            self.s,
            docx_path,
            course_id="ing-soft",
            course_name="Ingeniería de Software",
        )
        self.assertIsNotNone(sid_docx)

        # 4. PDF válido
        pdf_path = self.s.materials_dir / "Lectura.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with pdf_path.open("wb") as f:
            writer.write(f)
        # Página en blanco devuelve 0 secciones sin lanzar excepción
        self.assertEqual(extract_sections_from_file(pdf_path), [])

    def test_sync_reads_the_classes_already_on_disk(self):
        for name, text in (
            ("RedesComputadoras_Semana02", "El protocolo TCP y el control de congestión."),
            ("BaseDeDatos_Semana04", "Los índices B-Tree aceleran las consultas por rango."),
        ):
            atomic_write(self.s.transcripts_dir / f"{name}_Para_NotebookLM.txt", text)
        self.assertEqual(sync_existing_transcripts(self.s)["indexed"], 2)
        sources = StateStore(self.s).list_knowledge_sources(all_courses=True)
        self.assertEqual({s["source_type"] for s in sources}, {"transcript"})
        self.assertEqual(len(sources), 2)
        sync_existing_transcripts(self.s)  # la segunda vez no las duplica
        self.assertEqual(len(StateStore(self.s).list_knowledge_sources(all_courses=True)), 2)

    def test_strict_single_course_filtering_versus_all_courses_mode(self):
        """Verifica el aislamiento estricto por course_id frente al modo global (all_courses=True)
        y la activación/desactivación de fuentes."""
        c1_txt = self.s.transcripts_dir / "CursoIA_Clase1_Para_NotebookLM.txt"
        c2_txt = self.s.transcripts_dir / "CursoSeguridad_Clase1_Para_NotebookLM.txt"
        atomic_write(
            c1_txt,
            "Las redes neuronales transformadoras utilizan mecanismos de atención multicabeza.",
        )
        atomic_write(
            c2_txt,
            "El cifrado autenticado AES-GCM protege la confidencialidad e integridad de los paquetes.",
        )

        sid1 = ingest_file(
            self.s,
            c1_txt,
            course_id="curso-ia",
            course_name="Inteligencia Artificial",
            source_type="transcript",
        )
        sid2 = ingest_file(
            self.s,
            c2_txt,
            course_id="curso-seg",
            course_name="Seguridad Informática",
            source_type="transcript",
        )
        self.assertIsNotNone(sid1)
        self.assertIsNotNone(sid2)

        engine = RAGEngine(self.s)

        # 1. Consulta filtrada estrictamente a 'curso-ia': nunca debe devolver chunks de 'curso-seg'
        chunks_ia, _ = engine.retrieve(
            "atención multicabeza o cifrado AES-GCM",
            course_id="curso-ia",
            all_courses=False,
            use_embeddings=False,
        )
        self.assertTrue(chunks_ia)
        self.assertEqual({c.course_id for c in chunks_ia}, {"curso-ia"})

        # 2. Consulta filtrada estrictamente a 'curso-seg': nunca debe devolver chunks de 'curso-ia'
        chunks_seg, _ = engine.retrieve(
            "atención multicabeza o cifrado AES-GCM",
            course_id="curso-seg",
            all_courses=False,
            use_embeddings=False,
        )
        self.assertTrue(chunks_seg)
        self.assertEqual({c.course_id for c in chunks_seg}, {"curso-seg"})

        # 3. Modo Global (all_courses=True): recupera fuentes compartidas de ambos cursos simultáneamente
        chunks_global, _ = engine.retrieve(
            "atención multicabeza cifrado AES-GCM",
            course_id=None,
            all_courses=True,
            use_embeddings=False,
        )
        self.assertEqual({c.course_id for c in chunks_global}, {"curso-ia", "curso-seg"})

        # 4. Si se desmarca una fuente en la UI (is_active=False), queda excluida
        engine.store.set_source_active(sid2, False)
        chunks_after_disable, _ = engine.retrieve(
            "atención multicabeza cifrado AES-GCM",
            course_id=None,
            all_courses=True,
            use_embeddings=False,
        )
        self.assertEqual({c.course_id for c in chunks_after_disable}, {"curso-ia"})

    def test_hybrid_embeddings_and_model_fallback_on_429(self):
        """Verifica serialización float32, similitud coseno, fallback de modelos ante 429
        y cumplimiento del Strict Grounding System Prompt."""
        v1 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        v2 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        v3 = np.array([0.0, 1.0, 0.0], dtype=np.float32)
        blob = serialize_embedding(v1)
        restored = deserialize_embedding(blob)
        self.assertTrue(np.allclose(v1, restored))
        self.assertAlmostEqual(cosine_similarity(v1, v2), 1.0, places=5)
        self.assertAlmostEqual(cosine_similarity(v1, v3), 0.0, places=5)

        # Ingestar una fuente de prueba
        txt = self.s.transcripts_dir / "Arquitectura_Clase01_Para_NotebookLM.txt"
        atomic_write(
            txt, "El examen final será en la semana 16 sobre arquitecturas limpias."
        )
        ingest_file(
            self.s,
            txt,
            course_id="arq-101",
            course_name="Arquitectura de Software",
            source_type="transcript",
        )
        self.s.use_semantic_embeddings = False

        called_models = []
        captured_configs = []

        def fake_generate_content(*, model, contents, config):
            called_models.append(model)
            captured_configs.append(config)
            if model == "gemini-3.6-flash":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded, retry in 15s")
            return NS(
                text="El examen final se realiza en la semana 16 `[Curso: Arquitectura de Software | Fuente: Arquitectura_Clase01]`."
            )

        self.client.models.generate_content.side_effect = fake_generate_content

        engine = RAGEngine(self.s)
        resp = engine.ask(
            "¿Cuándo es el examen final?",
            course_id="arq-101",
            all_courses=False,
            preferred_model="gemini-3.6-flash",
        )

        self.assertEqual(called_models[0], "gemini-3.6-flash")
        self.assertEqual(resp.model_used, "gemini-3.5-flash-lite")
        self.assertEqual(resp.fallback_from, "gemini-3.6-flash")
        self.assertIn("semana 16", resp.answer)
        self.assertEqual(captured_configs[0].system_instruction, STRICT_SYSTEM_PROMPT)
        self.assertAlmostEqual(captured_configs[0].temperature, 0.1)

    def test_all_models_429_raises_rate_limit_error_with_retry_seconds(self):
        txt = self.s.transcripts_dir / "Curso_Clase01_Para_NotebookLM.txt"
        atomic_write(txt, "Contenido académico de prueba para verificar manejo 429.")
        ingest_file(self.s, txt, course_id="c1", course_name="Curso 1")
        self.s.use_semantic_embeddings = False

        self.client.models.generate_content.side_effect = RuntimeError(
            "429 RESOURCE_EXHAUSTED: retry in 22 seconds"
        )
        engine = RAGEngine(self.s)
        with self.assertRaises(RateLimitExceededError) as ctx:
            engine.ask("¿Qué se vio en clase?", course_id="c1")
        self.assertEqual(ctx.exception.retry_after, 22)

    def test_model_fallback_on_503_high_demand(self):
        """Verifica que si un modelo (e.g. gemini-3.8-flash) devuelve 503 UNAVAILABLE por alta demanda,
        la consulta rote automáticamente al siguiente modelo disponible y agregue una nota explicativa."""
        txt = self.s.transcripts_dir / "Ciberseguridad_Semana01_Para_NotebookLM.txt"
        atomic_write(txt, "El modelo Zero Trust no confía en ninguna conexión por defecto.")
        ingest_file(self.s, txt, course_id="cyb-755", course_name="Ciberseguridad")
        self.s.use_semantic_embeddings = False

        called_models = []

        def fake_generate(*, model, contents, config):
            called_models.append(model)
            if model == "gemini-3.8-flash":
                raise RuntimeError(
                    "Error al consultar Gemini API: 503 UNAVAILABLE. {'error': {'code': 503, "
                    "'message': 'This model is currently experiencing high demand. Spikes in demand are usually temporary. Please try again later.', 'status': 'UNAVAILABLE'}}"
                )
            return NS(text="Zero Trust requiere autenticación continua y mínima confianza `[Curso: Ciberseguridad | Fuente: Ciberseguridad_Semana01]`.")

        self.client.models.generate_content.side_effect = fake_generate

        engine = RAGEngine(self.s)
        resp = engine.ask(
            "¿Qué es Zero Trust?",
            course_id="cyb-755",
            preferred_model="gemini-3.8-flash",
        )

        self.assertEqual(called_models[0], "gemini-3.8-flash")
        # La cadena de conversación continúa con el modelo ligero de mayor cuota.
        self.assertEqual(resp.model_used, "gemini-3.5-flash-lite")
        self.assertEqual(resp.fallback_from, "gemini-3.8-flash")
        self.assertIn("Zero Trust", resp.answer)

    def test_all_models_503_raises_friendly_unavailable_error(self):
        """Verifica que si todos los modelos arrojan 503, se devuelva un mensaje amigable al estudiante."""
        txt = self.s.transcripts_dir / "Ciberseguridad_Semana01_Para_NotebookLM.txt"
        atomic_write(txt, "El modelo Zero Trust no confía en ninguna conexión por defecto.")
        ingest_file(self.s, txt, course_id="cyb-755", course_name="Ciberseguridad")
        self.s.use_semantic_embeddings = False

        self.client.models.generate_content.side_effect = RuntimeError(
            "503 UNAVAILABLE. This model is currently experiencing high demand."
        )

        engine = RAGEngine(self.s)
        with self.assertRaises(RuntimeError) as ctx:
            engine.ask("¿Qué es Zero Trust?", course_id="cyb-755", preferred_model="gemini-3.8-flash")
        self.assertIn("503 UNAVAILABLE", str(ctx.exception))
        self.assertIn("alta demanda temporal", str(ctx.exception))

    def test_without_sources_nor_a_key_nothing_is_sent(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            resp = RAGEngine(self.s).ask("¿Hay fecha de examen?", course_id="curso-inexistente")
        self.assertEqual(resp.answer, NO_INFO_RESPONSE)
        self.client.models.generate_content.assert_not_called()

    def test_weeks_restrict_what_is_searched(self):
        w2 = self.s.transcripts_dir / "Redes_Semana02_Para_NotebookLM.txt"
        w12 = self.s.transcripts_dir / "Redes_Semana12_Para_NotebookLM.txt"
        atomic_write(w2, "En la semana 2 revisamos el modelo OSI y direccionamiento IPv4.")
        atomic_write(w12, "En la semana 12 revisamos BGP, OSPF y enrutamiento dinámico.")
        ingest_file(self.s, w2, course_id="redes", course_name="Redes", source_type="transcript")
        ingest_file(self.s, w12, course_id="redes", course_name="Redes", source_type="transcript")

        engine = RAGEngine(self.s)
        parcial_chunks, _ = engine.retrieve(
            "modelo OSI BGP OSPF",
            course_id="redes",
            weeks=list(range(1, 8)),
            use_embeddings=False,
        )
        self.assertEqual(len(parcial_chunks), 1)
        self.assertIn("Semana02", parcial_chunks[0].source_title)

        final_chunks, _ = engine.retrieve(
            "modelo OSI BGP OSPF",
            course_id="redes",
            weeks=list(range(8, 17)),
            use_embeddings=False,
        )
        self.assertEqual(len(final_chunks), 1)
        self.assertIn("Semana12", final_chunks[0].source_title)


if __name__ == "__main__":
    unittest.main()
