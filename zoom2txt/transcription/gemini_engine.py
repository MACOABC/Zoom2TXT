"""Transcripción de una clase completa (edición Gemini de Zoom2TXT).

1. ``audio`` mide el MP4 descargado y planifica tramos de unos 20 min cortados en silencios.
2. ``gemini_client`` pide cada tramo al mejor modelo que tenga cuota.
3. ``quality`` revisa lo que volvió: repeticiones, inventos, texto escaso o vacío. Si algo
   falla se pide de nuevo y, si persiste, por mitades.
4. Con Transcribe 1 cada palabra trae su tiempo: si hay un rato con voz y sin palabras,
   se pide solo ese rato y se inserta en su sitio.
5. ``timing`` une todo en párrafos con su minuto (``[0:35]``; ``[~0:35]`` si es estimado).

Cada parte terminada se guarda en disco: una pausa, un corte de luz o el fin de la cuota
diaria nunca obligan a repetir lo ya transcrito."""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from zoom2txt.progress import STAGE_AUDIO, STAGE_TRANSCRIBE, report
from zoom2txt.storage import atomic_write, safe_name
from zoom2txt.transcription import timing
from zoom2txt.transcription.audio import (
    CHUNK_SECONDS,
    Piece,
    Span,
    analyze_audio,
    cut_audio,
    measure_voice_seconds,
    plan_pieces,
    speech_seconds,
)
from zoom2txt.transcription.gemini_client import ChunkResult, GeminiTranscriber, NeedsSplit
from zoom2txt.transcription.quality import (
    MIN_REAL_SOUND_SECONDS,
    PROBLEM_TEXT,
    assess,
    ended_well,
    sparse_is_plausible,
)
from zoom2txt.transcription.quota import (
    FALLBACK_MODEL,
    MODEL,
    exhausted_models,
    model_name,
    remember_exhausted,
)

Log = Callable[[str], None]

MIN_SPEECH_SECONDS = 3.0  # con menos voz, el tramo es silencio y no se envía
MIN_SOUND_SECONDS = 5.0  # con menos sonido que esto: tramo mudo, no se envía
MIN_CLEAR_VOICE_SECONDS = 10.0  # si no volvió texto y hay menos voz clara, no se insiste
MIN_SPLIT_SECONDS = 4 * 60  # un tramo dudoso no se divide en mitades más cortas que esto
MAX_QUALITY_SPLITS = 2
# Los huecos se piden aparte. Tras tres respuestas vacías seguidas se entiende que lo que
# suena ahí no es una voz (ruido, murmullo, un video sin diálogo).
MAX_REPAIR_LEVEL = 2
MAX_EMPTY_REPAIRS = 3


def _fmt(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# ── Partes transcritas y su caché ─────────────────────────────────
@dataclass
class Segment:
    """Un rato de la clase ya transcrito, en segundos desde su inicio.

    ``words`` es None cuando el modelo no dio tiempos y solo se tiene el texto."""

    start: float
    duration: float
    text: str
    words: list[timing.Word] | None = None

    def packed(self) -> dict:
        base = {"start": self.start, "duration": self.duration}
        if self.words is None:
            return {**base, "text": self.text}
        return {**base, "words": [[round(w.start, 2), round(w.end, 2), w.text] for w in self.words]}

    @staticmethod
    def unpacked(data: dict) -> Segment:
        start, duration = float(data["start"]), float(data["duration"])
        if "words" not in data:
            return Segment(start, duration, str(data["text"]))
        words = _unpack_words(data["words"])
        return Segment(start, duration, timing.plain_text(words), words)


def _unpack_words(rows: list) -> list[timing.Word]:
    return [timing.Word(float(start), float(end), str(text)) for start, end, text in rows]


def _plain(segments: list[Segment]) -> str:
    return "\n\n".join(s.text.strip() for s in segments if s.text.strip())


def span_key(start: float, duration: float) -> str:
    return f"{start:.3f}+{duration:.3f}"


def _read_verified(workspace: Path, name: object, sha256: object, required: bool) -> bytes | None:
    """Contenido de un archivo de la caché, solo si está dentro de ella e íntegro."""
    if not isinstance(name, str) or not name:
        return None
    if not isinstance(sha256, str) or not sha256:
        if required:
            return None
        sha256 = ""
    try:
        root = workspace.resolve()
        path = (root / name).resolve()
        if path == root or not path.is_relative_to(root):
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return data if not sha256 or hashlib.sha256(data).hexdigest() == sha256 else None


def _restore(
    workspace: Path, entry: object, start: float, duration: float, *, require_sha: bool = False
) -> list[Segment] | None:
    """Partes guardadas de un tramo, o None si faltan o están dañadas."""
    if not isinstance(entry, dict):
        return None
    data = _read_verified(workspace, entry.get("file"), entry.get("sha256"), require_sha)
    if data is None:
        return None
    timed = _read_verified(workspace, entry.get("timing"), entry.get("timing_sha256"), True)
    if timed is not None:
        try:
            return [Segment.unpacked(item) for item in json.loads(timed)]
        except (ValueError, KeyError, TypeError):
            pass  # quedan las palabras, sin sus tiempos
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return [Segment(start, duration, text)] if text else []


def _store(workspace: Path, label: str, segments: list[Segment]) -> dict:
    """Guarda un tramo (texto y, si los hay, tiempos) y devuelve su ficha para el manifiesto."""
    text = _plain(segments)
    entry = {"file": f"tramo_{label}.txt", "words": len(text.split())}
    files = [("sha256", entry["file"], text)]
    if any(s.words for s in segments):
        entry["timing"] = f"tramo_{label}.json"
        packed = json.dumps([s.packed() for s in segments], ensure_ascii=False)
        files.append(("timing_sha256", entry["timing"], packed))
    for checksum, name, content in files:
        data = content.encode("utf-8")
        atomic_write(workspace / name, data)
        entry[checksum] = hashlib.sha256(data).hexdigest()
    return entry


# ── Ensamblado y cierre ───────────────────────────────────────────
def render(segments: list[Segment], silences: list[Span], *, marks: bool) -> str:
    """Texto final en párrafos. Las palabras con tiempo de partes vecinas se leen de corrido."""
    blocks: list[str] = []
    run: list[timing.Word] = []

    def flush() -> None:
        if run:
            blocks.append(timing.render(run, marks))
            run.clear()

    for segment in segments:
        if segment.words:
            run.extend(segment.words)
        elif segment.text.strip():
            flush()
            text = segment.text.strip()
            if marks:
                text = timing.approximate_marks(text, segment.start, segment.duration, silences)
            blocks.append(text)
    flush()
    return "\n\n".join(blocks)


@dataclass
class AssembledClass:
    text: str
    words: int
    warnings: list[str]
    quality_known: bool
    no_speech: bool
    stats: dict
    segments: list[Segment] = field(default_factory=list)


def assemble_manifest(
    workspace: Path, manifest: dict, *, time_marks: bool = False
) -> AssembledClass | None:
    """Une los tramos de un manifiesto, o devuelve None si alguno falta o está dañado."""
    pieces = manifest.get("pieces") if isinstance(manifest, dict) else None
    done = manifest.get("done") if isinstance(manifest, dict) else None
    if not isinstance(pieces, list) or not pieces or not isinstance(done, dict):
        return None
    segments: list[Segment] = []
    warnings: list[str] = []
    spans: list[dict] = []
    models: Counter = Counter()
    quality_known, any_sent = True, False
    try:
        silences = [(float(a), float(b)) for a, b in manifest.get("silences") or []]
        for index, piece in enumerate(pieces):
            start, duration = float(piece[0]), float(piece[1])
            entry = done.get(str(index))
            restored = _restore(Path(workspace), entry, start, duration)
            if restored is None:
                return None
            segments.extend(restored)
            used = [str(m) for m in entry.get("models") or []]
            models.update(used)
            words = len(_plain(restored).split())
            spans.append({"start": start, "duration": duration, "words": words, "models": used})
            quality_known = quality_known and isinstance(entry.get("warnings"), list)
            warnings.extend(entry.get("warnings") or [])
            # Las cachés antiguas no anotaban si el tramo se envió: se supone que sí.
            any_sent = any_sent or bool(entry.get("sent", True))
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    total = sum(span["words"] for span in spans)
    no_speech = total == 0 and not any_sent
    return AssembledClass(
        text=render(segments, silences, marks=time_marks),
        words=total,
        warnings=warnings,
        quality_known=quality_known,
        no_speech=no_speech,
        segments=segments,
        stats={
            "pieces": len(pieces),
            "models": dict(models),
            "piece_spans": spans,
            "words": total,
            "no_speech": no_speech,
            "quality_known": quality_known,
            "has_time_marks": bool(time_marks and total > 0),
            "exact_times": bool(total) and all(s.words for s in segments if s.text.strip()),
            "warnings": list(warnings),
        },
    )


def assemble_cached(
    workspace: Path, *, expected_source: str = "", time_marks: bool = False
) -> AssembledClass | None:
    """Ensambla una clase desde ``workspace`` sin cliente ni red, o devuelve None."""
    try:
        manifest = json.loads((Path(workspace) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    if expected_source and manifest.get("source") != expected_source:
        return None
    return assemble_manifest(Path(workspace), manifest, time_marks=time_marks)


def write_transcript(transcripts_dir: Path, output_name: str, text: str) -> Path:
    """Guarda ``<nombre>_Para_NotebookLM.txt`` y respalda ``.previous`` si cambia."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("No se puede escribir una transcripción vacía.")
    folder = Path(transcripts_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{safe_name(output_name, 150)}_Para_NotebookLM.txt"
    data = (cleaned + "\n").encode("utf-8")
    if target.exists() and target.read_bytes() != data:
        atomic_write(target.with_name(target.name + ".previous"), target.read_bytes())
    atomic_write(target, data)
    return target


def finish_class(
    assembled: AssembledClass,
    output_name: str,
    transcripts_dir: Path,
    subtitles: Path | None = None,
) -> Path:
    """Escribe el TXT final, nunca uno vacío, y los subtítulos si se pidieron y hay tiempos."""
    if assembled.words:
        target = write_transcript(transcripts_dir, output_name, assembled.text)
        if subtitles and assembled.stats["exact_times"]:
            words = [word for segment in assembled.segments for word in segment.words or []]
            with contextlib.suppress(OSError):  # son un extra: el TXT ya está guardado
                atomic_write(subtitles, timing.to_srt(words))
        return target
    if assembled.no_speech:
        raise RuntimeError(
            "No se detectó voz en esta grabación (¿micrófono apagado o clase sin audio?). "
            "No se gastó cuota de Gemini; puedes omitirla desde Historial."
        )
    raise RuntimeError("Gemini no devolvió texto para esta clase. Se conserva el video.")


def cleanup_workspace(workspace: Path, *, allowed_root: Path | None = None) -> None:
    """Elimina la carpeta de caché de tramos (tolera que no exista)."""
    if not workspace:
        return
    path = Path(workspace)
    resolved = path.resolve()
    if resolved == resolved.parent:
        return
    if allowed_root is not None:
        root = Path(allowed_root).resolve()
        if resolved == root or not resolved.is_relative_to(root):
            raise ValueError("La carpeta de trabajo está fuera de la caché permitida.")
    shutil.rmtree(path, ignore_errors=True)


# ── Mejor de dos intentos ─────────────────────────────────────────
# Un texto escaso y uno cortado por una repetición valen lo mismo: gana el que trae más.
_RANK = {"": 3, "escaso": 2, "bucle": 2, "vacío": 1, "inventado": 0}


def pick_better_attempt(
    first: ChunkResult, first_problem: str, retry: ChunkResult, retry_problem: str
) -> tuple[ChunkResult, str]:
    """Elige el mejor intento manteniendo juntos el texto y su diagnóstico."""

    def value(result: ChunkResult, problem: str) -> tuple[int, int]:
        partial = problem in ("escaso", "bucle")
        return _RANK[problem], len(result.text.split()) if partial else 0

    if value(retry, retry_problem) > value(first, first_problem):
        return retry, retry_problem
    return first, first_problem


# ── Una clase ─────────────────────────────────────────────────────
class ClassTranscription:
    """Transcribe una clase guardando en ``workspace`` cada parte terminada."""

    def __init__(
        self,
        media: Path,
        workspace: Path,
        transcriber: GeminiTranscriber,
        log: Log,
        cancel=None,
        *,
        source_id: str = "",
        chunk_seconds: float = CHUNK_SECONDS,
        time_marks: bool = False,
    ):
        self.media = Path(media)
        self.workspace = Path(workspace)
        self.transcriber = transcriber
        self.log = log
        self.cancel = cancel
        self.source_id = source_id or f"{self.media.name}:{self.media.stat().st_size}"
        self.chunk_seconds = chunk_seconds
        self.time_marks = bool(time_marks)
        self.assembled: AssembledClass | None = None
        self.manifest_path = self.workspace / "manifest.json"
        self.stats: dict = {
            "requests": 0,
            "retries": 0,
            "splits": 0,
            "recovered_words": 0,
            "warnings": [],
            "rate_waits": 0,
            "models": {},
        }
        self._manifest: dict = {}
        self._silences: list[Span] = []
        self._quiet: list[Span] | None = None
        self._span_models: list[str] = []
        self._span_sent = False

    # Manifiesto ----------------------------------------------------
    def _load(self) -> dict:
        """Avance guardado de este mismo video. Un plan de otra versión de la app se
        respeta si ya tiene partes transcritas; si no, se planifica de nuevo."""
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("source") != self.source_id:
            return {}
        started = data.get("done") or data.get("spans") or data.get("pending")
        return data if started or data.get("chunk_seconds") == self.chunk_seconds else {}

    def _plan(self) -> dict:
        report(self.log, STAGE_AUDIO, None, "Analizando el audio…")
        self.log("[*] Analizando el audio de la clase (silencios y duración)…")
        duration, silences, *rest = analyze_audio(self.media, self.cancel)
        quiet = rest[0] if rest else None
        pieces = plan_pieces(duration, silences, self.chunk_seconds, quiet=quiet)
        return {
            "source": self.source_id,
            "chunk_seconds": self.chunk_seconds,
            "duration": duration,
            "silences": [[round(a, 2), round(b, 2)] for a, b in silences],
            "quiet": None if quiet is None else [[round(a, 2), round(b, 2)] for a, b in quiet],
            "pieces": [p.as_list() for p in pieces],
        }

    def _save(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        atomic_write(self.manifest_path, json.dumps(self._manifest, ensure_ascii=False))

    # Respuestas a medio revisar ------------------------------------
    def _pending(self, key: str) -> tuple[ChunkResult, str] | None:
        entry = self._manifest["pending"].get(key)
        try:
            words = entry.get("words")
            result = ChunkResult(
                text=str(entry["text"]),
                finish=str(entry.get("finish") or ""),
                input_tokens=0,
                output_tokens=0,
                attempts=0,
                model=str(entry.get("model") or MODEL),
                words=_unpack_words(words) if words else None,
            )
            return result, str(entry["problem"])
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def _save_pending(self, key: str, result: ChunkResult, problem: str) -> None:
        self._manifest["pending"][key] = {
            "text": result.text,
            "finish": result.finish,
            "model": result.model,
            "problem": problem,
            "words": result.words,
        }
        self._save()

    # Mitades -------------------------------------------------------
    def _saved_halves(self, key: str) -> list[list[float]] | None:
        try:
            halves = [[float(a), float(b)] for a, b in self._manifest["splits"][key]["halves"]]
        except (KeyError, TypeError, ValueError):
            return None
        return halves if len(halves) == 2 else None

    def _has_saved_part(self, halves: list[list[float]]) -> bool:
        """True si alguna mitad, o una parte de ella, ya está transcrita."""
        for start, duration in halves:
            key = span_key(start, duration)
            entry = self._manifest["spans"].get(key)
            if _restore(self.workspace, entry, start, duration, require_sha=True) is not None:
                return True
            nested = self._saved_halves(key)
            if self._pending(key) is not None or (nested and self._has_saved_part(nested)):
                return True
        return False

    def _halves_to_resume(self, key: str) -> list[list[float]] | None:
        """División ya decidida. La que solo exigía un modelo de respaldo se olvida si no
        se llegó a transcribir nada: quizá ahora toque uno que acepta el tramo entero."""
        if key not in self._manifest["splits"]:
            return None
        halves = self._saved_halves(key)
        if halves:
            by_quality = self._manifest["splits"][key].get("reason") == "calidad"
            if by_quality or self._has_saved_part(halves):
                return halves
        del self._manifest["splits"][key]
        self._save()
        return None

    def _split(
        self, start: float, duration: float, label: str, depth: int, level: int, reason: str
    ) -> list[Segment]:
        key = span_key(start, duration)
        half = duration / 2
        halves = [[start, half], [start + half, duration - half]]
        self._manifest["splits"][key] = {"halves": halves, "reason": reason}
        self._save()
        return self._run_halves(halves, label, depth, level)

    def _run_halves(
        self, halves: list[list[float]], label: str, depth: int, level: int
    ) -> list[Segment]:
        (start, duration), (middle, rest) = halves
        first_warning = len(self.stats["warnings"])
        parts = [
            *self._transcribe_span(start, duration, label + "a", depth + 1, level),
            *self._transcribe_span(middle, rest, label + "b", depth + 1, level),
        ]
        whole = self._pending(span_key(start, duration + rest))
        if whole and whole[1] in ("escaso", "bucle"):
            result, problem = whole
            if len(result.text.split()) > len(_plain(parts).split()):
                # Por mitades salió peor: vale más lo que se obtuvo del tramo entero.
                del self.stats["warnings"][first_warning:]
                self._span_models.append(result.model)
                return self._accept(result, problem, start, duration + rest, level)
        return parts

    # Un pedido -----------------------------------------------------
    def _levels(self, start: float, duration: float) -> tuple[float, float]:
        """(segundos con voz, segundos con algún sonido o -1 si no se midió)."""
        end = start + duration
        sound = -1.0 if self._quiet is None else speech_seconds(start, end, self._quiet)
        return speech_seconds(start, end, self._silences), sound

    def _warn(self, start: float, duration: float, text: str) -> None:
        note = f"{_fmt(start)}–{_fmt(start + duration)}: {text}"
        self.stats["warnings"].append(note)
        self.log(f"[!] Revisa {note}.")

    def _ask(
        self, audio: Path, start: float, duration: float, label: str, level: int
    ) -> tuple[ChunkResult, str]:
        """Pide un rato de audio y diagnostica la respuesta ('' si se puede usar)."""
        self._span_sent = True
        result = self.transcriber.transcribe(audio, self.log, self.cancel, seconds=duration)
        self.stats["requests"] += result.attempts
        speech, sound = self._levels(start, duration)
        if result.words:
            result.words = timing.tidy(result.words, duration)
            if result.words is None:
                self.log(f"[i] Tramo {label}: los tiempos no sirven; sus minutos serán aproximados.")
        if result.words:
            words = timing.shift(result.words, start)  # contados desde el inicio de la clase
            result.words = timing.drop_silent_words(words, self._quiet or []) or None
            result.text = timing.plain_text(result.words or [])
        problem = assess(result.text, speech, result.finish, sound)
        if result.words:
            # Lo que falte se ve en los tiempos y se pide aparte, sin repetir lo demás.
            return result, problem if problem == "inventado" else ""
        if problem not in ("vacío", "escaso"):
            return result, problem
        if level and ended_well(result.finish):
            return result, ""  # en un hueco, que no haya más texto es una respuesta válida
        if level:
            return result, problem
        count = len(result.text.split())
        voice = measure_voice_seconds(audio, self.cancel)
        measured = "voz sin medir" if voice is None else f"{voice:.0f} s de voz clara"
        self.log(f"[i] Tramo {label} ({_fmt(start)}): {count} palabras; {measured}.")
        if problem == "vacío" and voice is not None and voice < MIN_CLEAR_VOICE_SECONDS:
            return result, ""
        if problem == "escaso" and sparse_is_plausible(count, result.finish, voice, result.model):
            self._warn(start, duration, "hay poca voz clara y poco texto")
            return result, ""
        return result, problem

    def _best_answer(
        self, key: str, start: float, duration: float, label: str, depth: int, level: int
    ) -> tuple[ChunkResult, str]:
        """Pide el tramo y, si algo no cuadra, lo pide otra vez y se queda con lo mejor."""
        saved = self._pending(key)
        if saved is not None and saved[1] == "huecos":
            self._span_sent = True
            return saved[0], ""
        audio = self.workspace / f"tramo_{label}.m4a"
        cut_audio(self.media, start, duration, audio, self.cancel)
        try:
            result, problem = saved or self._ask(audio, start, duration, label, level)
            if not problem or (problem == "vacío" and depth):
                return result, problem  # del tramo entero tampoco volvió nada: no se insiste
            if saved is None:
                self._save_pending(key, result, problem)
            self.stats["retries"] += 1
            self.log(f"[i] Tramo {label} ({_fmt(start)}): {PROBLEM_TEXT[problem]}; se pide de nuevo.")
            retry, retry_problem = self._ask(audio, start, duration, label, level)
            result, problem = pick_better_attempt(result, problem, retry, retry_problem)
            if problem:
                self._save_pending(key, result, problem)
            return result, problem
        finally:
            audio.unlink(missing_ok=True)

    # Un tramo ------------------------------------------------------
    def _transcribe_span(
        self, start: float, duration: float, label: str, depth: int = 0, level: int = 0
    ) -> list[Segment]:
        """Texto de un rato de la clase. ``depth`` cuenta las divisiones y ``level`` los
        huecos: el tramo planificado tiene 0 en ambos."""
        speech, sound = self._levels(start, duration)
        if (0 <= sound < MIN_SOUND_SECONDS) or (sound < 0 and speech < MIN_SPEECH_SECONDS):
            self.stats["silent_pieces"] = self.stats.get("silent_pieces", 0) + 1
            self.log(f"[i] Tramo {label} ({_fmt(start)}): sin voz detectable; no se envía a Gemini.")
            return []
        key = span_key(start, duration)
        is_part = bool(depth or level)
        if is_part:
            entry = self._manifest["spans"].get(key)
            saved = _restore(self.workspace, entry, start, duration, require_sha=True)
            if saved is not None:
                self.stats["warnings"].extend(entry.get("warnings") or [])
                self._span_models.extend(entry.get("models") or [])
                self._span_sent = self._span_sent or bool(entry.get("sent"))
                return saved
        halves = self._halves_to_resume(key)
        if halves:
            return self._run_halves(halves, label, depth, level)
        limit = self.transcriber.max_seconds()
        if limit is not None and duration > limit and self._pending(key) is None:
            return self._split(start, duration, label, depth, level, "respaldo")
        first_warning, first_model = len(self.stats["warnings"]), len(self._span_models)
        try:
            result, problem = self._best_answer(key, start, duration, label, depth, level)
        except NeedsSplit:
            return self._split(start, duration, label, depth, level, "respaldo")
        max_depth = {"": 0, "vacío": 1}.get(problem, MAX_QUALITY_SPLITS)
        if problem == "inventado" and 0 <= sound < MIN_REAL_SOUND_SECONDS:
            max_depth = 0  # casi no hay nada que oír: dividirlo daría más inventos
        if depth < max_depth and duration >= 2 * MIN_SPLIT_SECONDS and not level:
            self.stats["splits"] += 1
            self.log(f"[i] Tramo {label}: se divide en dos mitades para transcribirlo bien.")
            return self._split(start, duration, label, depth, level, "calidad")
        self._span_models.append(result.model)
        segments = self._accept(result, problem, start, duration, level)
        if result.words and segments:
            segments = self._fill_gaps(segments[0], result, key, label, depth, level)
        if is_part:
            self._manifest["spans"][key] = {
                **_store(self.workspace, label, segments),
                "models": sorted(set(self._span_models[first_model:])),
                "sent": True,
                "warnings": self.stats["warnings"][first_warning:],
            }
            self._manifest["pending"].pop(key, None)
            self._save()
        return segments

    def _accept(
        self, result: ChunkResult, problem: str, start: float, duration: float, level: int
    ) -> list[Segment]:
        """La respuesta elegida como parte de la clase, avisando de lo dudoso."""
        if problem and not (problem == "inventado" and level):
            outcome = {
                "bucle": "; se conserva lo anterior a la repetición",
                "escaso": "; se conserva lo obtenido",
                "inventado": "; se omite",
            }
            self._warn(start, duration, PROBLEM_TEXT[problem] + outcome.get(problem, ""))
        if problem == "inventado" or not result.text.strip():
            return []
        return [Segment(start, duration, result.text, result.words)]

    def _fill_gaps(
        self, whole: Segment, result: ChunkResult, key: str, label: str, depth: int, level: int
    ) -> list[Segment]:
        """Pide aparte los ratos con voz que volvieron sin ninguna palabra."""
        words = whole.words or []
        end = whole.start + whole.duration
        gaps = timing.find_gaps(words, whole.start, end, self._silences)
        if gaps and level < MAX_REPAIR_LEVEL:
            self._save_pending(key, result, "huecos")
        gaps.sort(key=lambda gap: -timing.speech_between(*gap, self._silences))
        found: dict[Span, list[Segment]] = {}
        number = empty = 0
        while gaps and level < MAX_REPAIR_LEVEL and empty < MAX_EMPTY_REPAIRS:
            a, b = gaps.pop(0)
            number += 1
            self.log(
                f"[i] Tramo {label}: hay voz sin texto entre {_fmt(a)} y {_fmt(b)}; "
                "se pide solo esa parte."
            )
            part = self._transcribe_span(a, b - a, f"{label}r{number}", depth, level + 1)
            recovered = len(_plain(part).split())
            if recovered:
                found[a, b] = part
                empty = 0
                self.stats["recovered_words"] += recovered
                self.log(f"[+] Se recuperaron {recovered} palabras desde {_fmt(a)}.")
            else:
                empty += 1
                self.log(f"[i] En {_fmt(a)} no hay voz reconocible; se sigue.")
        if gaps and not ended_well(result.finish):
            # Nadie volvió a pedir estos ratos y se sabe que a la respuesta le falta texto.
            first, last = min(gaps)[0], max(gaps)[1]
            self._warn(first, last - first, "Google cortó su respuesta y quedó voz sin texto")
        if not found:
            return [whole]
        segments: list[Segment] = []
        cursor = whole.start
        for (a, b), part in sorted(found.items(), key=lambda item: item[0]):
            segments += [*_between(words, cursor, a), *part]
            cursor = b
        return [*segments, *_between(words, cursor, end)]

    # Toda la clase -------------------------------------------------
    def run(self) -> str | None:
        self._manifest = self._load() or self._plan()
        manifest = self._manifest
        for name in ("done", "splits", "spans", "pending"):
            if not isinstance(manifest.get(name), dict):
                manifest[name] = {}
        self._save()
        self._silences = [(float(a), float(b)) for a, b in manifest.get("silences") or []]
        quiet = manifest.get("quiet")
        self._quiet = None if quiet is None else [(float(a), float(b)) for a, b in quiet]
        pieces = [Piece(*p) for p in manifest["pieces"]]
        total = len(pieces)

        def finished(index: int) -> bool:
            piece = pieces[index]
            entry = manifest["done"].get(str(index))
            return _restore(self.workspace, entry, piece.start, piece.duration) is not None

        resumed = sum(finished(i) for i in range(total))
        minutes = max(1, round(max(p.duration for p in pieces) / 60))
        self.log(
            f"[*] Transcripción con Gemini: {total} tramo{'s' if total != 1 else ''} de hasta "
            f"{minutes} min" + (f"; {resumed} ya estaban listos." if resumed else ".")
        )
        started = time.monotonic()
        for index, piece in enumerate(pieces):
            if finished(index):
                continue
            if self.cancel is not None and self.cancel.is_set():
                return None
            report(
                self.log,
                STAGE_TRANSCRIBE,
                index / total,
                f"Tramo {index + 1} de {total} · {_fmt(piece.start)}–{_fmt(piece.start + piece.duration)}",
            )
            waits = self.transcriber.rate_waits
            first_warning = len(self.stats["warnings"])
            self._span_models, self._span_sent = [], False
            label = f"{index + 1:02d}"
            segments = self._transcribe_span(piece.start, piece.duration, label)
            self.stats["rate_waits"] += self.transcriber.rate_waits - waits
            used = sorted(set(self._span_models))
            entry = {
                **_store(self.workspace, label, segments),
                "models": used,
                "start": piece.start,
                "end": piece.start + piece.duration,
                "sent": self._span_sent,
                "warnings": self.stats["warnings"][first_warning:],
            }
            manifest["done"][str(index)] = entry
            manifest["pending"].pop(span_key(piece.start, piece.duration), None)
            self._save()
            detail = " + ".join(model_name(m) for m in used)
            self.log(
                f"[+] Tramo {index + 1}/{total} listo · {entry['words']} palabras"
                + (f" · {detail}." if detail else ".")
            )
        report(self.log, STAGE_TRANSCRIBE, 1.0, f"{total} tramos listos")
        assembled = assemble_manifest(self.workspace, manifest, time_marks=self.time_marks)
        if assembled is None:
            raise RuntimeError("La caché de tramos quedó incompleta; vuelve a intentarlo.")
        self.assembled = assembled
        self.stats["seconds"] = round(time.monotonic() - started, 1)
        self.stats.update(assembled.stats)
        return assembled.text

    def cleanup(self) -> None:
        cleanup_workspace(self.workspace)


def _between(words: list[timing.Word], start: float, end: float) -> list[Segment]:
    inside = [w for w in words if start <= w.start < end]
    return [Segment(start, end - start, timing.plain_text(inside), inside)] if inside else []


def transcribir_con_gemini(
    media: Path,
    output_name: str,
    transcripts_dir: Path,
    workspace: Path,
    api_key: str,
    log: Log,
    cancel=None,
    *,
    source_id: str = "",
    vocabulary: list[str] | None = None,
    transcriber: GeminiTranscriber | None = None,
    store=None,
    use_fallback: bool = True,
    time_marks: bool = False,
    cleanup: bool = True,
    subtitles: Path | None = None,
) -> tuple[Path | None, dict]:
    """Transcribe ``media`` y guarda ``<nombre>_Para_NotebookLM.txt`` y, si se indica dónde,
    sus subtítulos.

    Con ``store`` recuerda entre clases qué modelo agotó su cuota diaria.
    Devuelve (ruta, estadísticas). Ruta None si se pausó."""
    if transcriber is None:

        def note_exhausted(model: str, seconds: float) -> None:
            if store is not None:
                remember_exhausted(store, model, seconds, api_key=api_key)

        transcriber = GeminiTranscriber(
            api_key,
            vocabulary=vocabulary,
            fallback_model=FALLBACK_MODEL if use_fallback else None,
            exhausted=exhausted_models(store, api_key=api_key) if store is not None else None,
            on_exhausted=note_exhausted,
        )
    job = ClassTranscription(
        media, workspace, transcriber, log, cancel, source_id=source_id, time_marks=time_marks
    )
    if job.run() is None or job.assembled is None:
        return None, job.stats
    target = finish_class(job.assembled, output_name, transcripts_dir, subtitles)
    models = " + ".join(f"{model_name(m)} ×{n}" for m, n in sorted(job.stats["models"].items()))
    parts = [
        f"{job.assembled.words} palabras",
        f"{job.stats['pieces']} tramos",
        models,
        f"{job.stats['retries']} reintentos" if job.stats["retries"] else "",
    ]
    log(f"[+] Transcripción guardada: {target.name} · " + " · ".join(p for p in parts if p))
    if cleanup:
        job.cleanup()
    return target, job.stats
