"""Lo que el asistente puede consultar: tus clases y materiales, leídos y guardados por trozos.

Cada archivo es una fuente. Si cambia, se vuelve a leer; si lo mueves, conserva su lugar; y si lo
quitas del asistente, no regresa hasta que lo añadas otra vez."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from zoom2txt import logs
from zoom2txt.blackboard.registry import Registry
from zoom2txt.config import Settings
from zoom2txt.documents import (
    INDEX_VERSION,
    SUPPORTED_EXTENSIONS,
    chunk_sections,
    extract_sections_from_file,
)
from zoom2txt.library import NO_COURSE, TXT_SUFFIX, CourseResolver, course_prefix
from zoom2txt.search import load, without_repeats
from zoom2txt.storage import StateStore, digest_cached, file_ok
from zoom2txt.transcription.timing import spoken_words

REMOVED = "removed_source"  # lo que el estudiante quitó del asistente
_PROFILE_FOLDER = re.compile(r"[0-9a-f]{20}")
_FIELDS = ("id", "namespace", "course_id", "course_name", "file_path", "file_hash", "index_version")


# ── Archivos de esta cuenta ───────────────────────────────────────
def _of_another_profile(settings: Settings, store: StateStore, path: Path) -> bool:
    """¿Está en la carpeta de otra cuenta? Cada una guarda lo suyo en una con su código."""
    for folder in (settings.transcripts_dir, settings.materials_dir):
        folder = folder.resolve()
        if path.is_relative_to(folder):
            top, *rest = path.relative_to(folder).parts or ("",)
            if rest and top != store.namespace and _PROFILE_FOLDER.fullmatch(top):
                return True
    return False


def _files(settings: Settings, store: StateStore, folder: Path, suffixes) -> list[Path]:
    """Archivos legibles de una carpeta, sin temporales ni los de otra cuenta."""
    if not folder.is_dir():
        return []
    found = []
    for entry in sorted(folder.iterdir()):
        if entry.is_dir():
            foreign = _of_another_profile(settings, store, entry.resolve() / "x")
            found.extend([] if foreign else sorted(entry.rglob("*")))
        else:
            found.append(entry)
    return [
        path
        for path in found
        if path.suffix.lower() in suffixes and not path.name.startswith((".", "~$"))
    ]


def source_title(path: Path) -> str:
    return path.name.removesuffix(TXT_SUFFIX) if path.name.endswith(TXT_SUFFIX) else path.stem


# ── Leer un archivo ───────────────────────────────────────────────
class Reader:
    """Lee archivos para la cuenta abierta y los guarda como fuentes."""

    def __init__(self, settings: Settings, store: StateStore | None = None):
        self.settings = settings
        self.store = store or StateStore(settings)
        self.courses = CourseResolver(self.store)

    def read(
        self,
        file: Path | str,
        course_id: str = "",
        course_name: str = "",
        kind: str = "",
        title: str = "",
        cancelled: Callable[[], bool] | None = None,
    ) -> int | None:
        """Número de la fuente, o None si el archivo no tiene texto o es de otra cuenta. Lo que
        no cambió desde la última vez no se vuelve a leer."""
        if not file_ok(file):
            return None
        path = Path(file).resolve()
        if _of_another_profile(self.settings, self.store, path):
            return None
        saved = next(self._saved("file_path = ?", str(path)), None)
        if saved and saved["namespace"] not in ("", self.store.namespace):
            return None
        checksum = digest_cached(path)
        saved = saved or self._moved(checksum)
        course = self._course(path, course_id, course_name, saved)
        if saved and saved["file_hash"] == checksum:
            self._relocate(saved, path, course, title)
            if saved["index_version"] >= INDEX_VERSION:
                return saved["id"]
        if not kind:
            is_class = path.name.endswith(TXT_SUFFIX)
            kind = "transcript" if is_class else SUPPORTED_EXTENSIONS.get(path.suffix.lower(), "txt")
        sections = extract_sections_from_file(path, kind, cancelled)
        chunks = chunk_sections(sections)
        if not chunks:
            return None
        words = sum(spoken_words(section.text) for section in sections)
        return self._save(path, checksum, course, kind, title or source_title(path), words, chunks)

    def _saved(self, condition: str, value: str) -> Iterable[dict]:
        with self.store.connect() as db:
            rows = db.execute(
                f"SELECT {', '.join(_FIELDS)} FROM knowledge_sources WHERE {condition}",  # noqa: S608
                (value,),
            ).fetchall()
        return (dict(zip(_FIELDS, row, strict=True)) for row in rows)

    def _moved(self, checksum: str) -> dict | None:
        """La misma fuente, si solo cambió de carpeta o de nombre."""
        for row in self._saved("file_hash = ?", checksum):
            if row["namespace"] == self.store.namespace and not Path(row["file_path"]).exists():
                return row
        return None

    def _course(
        self, path: Path, course_id: str, course_name: str, saved: dict | None
    ) -> tuple[str, str]:
        """El curso que ya tenía la fuente se respeta, salvo que fuera una suposición hecha con
        el nombre del archivo: esa se revisa cuando la app sabe más."""
        if saved and not course_id.strip() and not self._guessed(saved):
            return saved["course_id"], saved["course_name"]
        return self.courses.resolve(path, course_id, course_name)

    @staticmethod
    def _guessed(saved: dict) -> bool:
        by_name = course_prefix(source_title(Path(saved["file_path"])))
        return saved["course_id"] in ("", NO_COURSE[0], by_name)

    def _relocate(self, saved: dict, path: Path, course: tuple[str, str], title: str) -> None:
        """Anota la ruta o el curso nuevos de una fuente cuyo texto no cambió."""
        old = saved["course_id"]
        moved = saved["file_path"] != str(path)
        if not moved and course == (old, saved["course_name"]):
            return
        owner = (self.store.namespace, old)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE knowledge_sources SET namespace = ?, course_id = ?, course_name = ? WHERE id = ?",
                (self.store.namespace, *course, saved["id"]),
            )
            if moved:
                db.execute(
                    "UPDATE knowledge_sources SET file_path = ?, title = ? WHERE id = ?",
                    (str(path), title or source_title(path), saved["id"]),
                )
            if course[0] != old:
                db.execute(
                    "UPDATE knowledge_chunks SET course_id = ? WHERE source_id = ?",
                    (course[0], saved["id"]),
                )
                left = db.execute(
                    "SELECT 1 FROM knowledge_sources WHERE namespace = ? AND course_id = ?", owner
                ).fetchone()
                if self._guessed(saved) and not left:  # ese curso solo existía por la suposición
                    db.execute("DELETE FROM courses WHERE namespace = ? AND course_id = ?", owner)
                    db.execute(
                        "UPDATE chat_sessions SET course_id = ? WHERE namespace = ? AND course_id = ?",
                        (course[0], *owner),
                    )

    def _save(
        self,
        path: Path,
        checksum: str,
        course: tuple[str, str],
        kind: str,
        title: str,
        words: int,
        chunks: list,
    ) -> int | None:
        namespace = self.store.namespace
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                INSERT INTO knowledge_sources
                    (namespace, course_id, course_name, source_type, title, file_path, file_hash,
                     created_at, word_count, index_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    namespace = excluded.namespace, course_id = excluded.course_id,
                    course_name = excluded.course_name, source_type = excluded.source_type,
                    title = excluded.title, file_hash = excluded.file_hash,
                    created_at = excluded.created_at, word_count = excluded.word_count,
                    index_version = excluded.index_version
                WHERE knowledge_sources.namespace IN ('', excluded.namespace)
                RETURNING id
                """,
                (
                    namespace, *course, kind, title, str(path), checksum,
                    datetime.now(UTC).isoformat(), words, INDEX_VERSION,
                ),
            ).fetchone()  # fmt: skip
            if row is None:  # entretanto lo registró otra cuenta
                return None
            db.execute("DELETE FROM knowledge_chunks WHERE source_id = ?", row)
            db.executemany(
                "INSERT INTO knowledge_chunks (source_id, course_id, chunk_index, content, metadata_json)"
                " VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        row[0], course[0], chunk.chunk_index, chunk.content,
                        json.dumps(chunk.metadata, ensure_ascii=False),
                    )
                    for chunk in chunks
                ],
            )  # fmt: skip
            db.execute(
                "DELETE FROM records WHERE namespace = ? AND kind = ? AND id = ?",
                (namespace, REMOVED, str(path)),
            )
        return row[0]


def ingest_file(
    settings: Settings,
    path: Path | str,
    course_id: str = "",
    course_name: str = "",
    kind: str = "",
    title: str = "",
    store: StateStore | None = None,
) -> int | None:
    """Lee un archivo suelto (ver ``Reader.read``)."""
    return Reader(settings, store).read(path, course_id, course_name, kind, title)


def class_source(settings: Settings, store: StateStore, path: Path) -> dict | None:
    """La fuente de una clase transcrita. Si todavía no se había leído, se lee ahora."""
    number = ingest_file(settings, path, store=store)
    sources = store.list_knowledge_sources(all_courses=True)
    return next((source for source in sources if source["id"] == number), None)


# ── Ponerse al día con las carpetas ───────────────────────────────
class _Found(NamedTuple):
    path: Path
    course_id: str = ""
    course_name: str = ""
    title: str = ""


Progress = Callable[[int, int, str], None]


def sync_transcripts(
    settings: Settings,
    progress: Progress | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> int:
    """Incorpora las clases transcritas, estén registradas o solo en su carpeta. Devuelve
    cuántas están listas para consultar."""
    reader = Reader(settings)
    store = reader.store
    found = [
        _Found(Path(row["path"]), str(row.get("course_id") or ""), title=str(row.get("name") or ""))
        for row in Registry(settings, store).records()
        if row.get("status") == "done" and row.get("path")
    ]
    found += [
        _Found(
            Path(job["txt"]),
            str(job.get("course_id") or ""),
            title=str(job.get("display_name") or job.get("name") or ""),
        )
        for job in store.list("job")
        if job.get("txt")
    ]
    found += [_Found(path) for path in _files(settings, store, settings.transcripts_dir, {".txt"})]
    return _read_all(reader, found, "transcript", progress, cancelled)


def sync_materials(
    settings: Settings,
    progress: Progress | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> int:
    """Incorpora los materiales, cada uno en el curso de su carpeta (``<Curso>_<id>``). Uno
    suelto conserva el que ya tuviera."""
    reader = Reader(settings)
    store = reader.store
    courses = reader.courses.known_courses
    saved = {
        row["file_path"]: (row["course_id"], row["course_name"])
        for row in store.list_knowledge_sources(all_courses=True)
    }

    def course_of(path: Path) -> tuple[str, str]:
        for folder in path.relative_to(settings.materials_dir).parts[-2::-1]:
            for cid, name in courses.items():
                if folder.endswith("_" + cid.strip("_")):
                    return cid, name
        return saved.get(str(path.resolve()), NO_COURSE)

    found = []
    for row in store.list("material"):
        course_id, separator, _ = row["id"].partition(":")
        if row.get("path") and Path(row["path"]).suffix.lower() in SUPPORTED_EXTENSIONS:
            course_id = course_id if separator else ""
            found.append(_Found(Path(row["path"]), course_id, courses.get(course_id, "")))
    found += [
        _Found(path, *course_of(path))
        for path in _files(settings, store, settings.materials_dir, SUPPORTED_EXTENSIONS)
    ]
    return _read_all(reader, found, "", progress, cancelled)


def _read_all(
    reader: Reader,
    found: list[_Found],
    kind: str,
    progress: Progress | None,
    cancelled: Callable[[], bool],
) -> int:
    removed = {row["path"] for row in reader.store.list(REMOVED)}
    pending: dict[str, _Found] = {}
    for item in found:
        location = str(item.path.resolve())
        if location not in removed:
            pending.setdefault(location, item)
    ready = 0
    for number, item in enumerate(pending.values(), start=1):
        if cancelled():
            break
        if progress is not None:
            progress(number, len(pending), item.path.name)
        try:
            source = reader.read(
                item.path, item.course_id, item.course_name, kind, item.title, cancelled
            )
            ready += source is not None
        except InterruptedError:
            break
        except Exception as exc:  # noqa: BLE001 — dañado o en uso: se reintenta la próxima vez
            logs.write(f"[i] El asistente no pudo leer {item.path.name}: {exc}")
    return ready


# ── Volver a leer lo guardado ─────────────────────────────────────
def belongs_to_another(store: StateStore, source_id: int) -> bool:
    """¿Es una fuente de otra cuenta de esta PC?"""
    with store.connect() as db:
        row = db.execute(
            "SELECT namespace FROM knowledge_sources WHERE id = ?", (source_id,)
        ).fetchone()
    return row is not None and row[0] not in ("", store.namespace)


def source_text(store: StateStore, source_id: int) -> str:
    """El texto completo de una fuente, tal como se leyó."""
    if belongs_to_another(store, source_id):
        return ""
    chunks = load(store, [source_id])[source_id]
    return "\n\n".join(text for _, text in without_repeats(chunks))


# ── Quitar y recuperar ────────────────────────────────────────────
def remove_source(store: StateStore, source_id: int, path: str) -> None:
    """Quita una fuente del asistente, sin borrar su archivo, y recuerda que no debe volver."""
    if store.delete_knowledge_source(source_id):
        store.put(REMOVED, path, path=path)


def removed_paths(store: StateStore) -> list[str]:
    """Lo que se quitó y todavía se puede recuperar."""
    return [row["path"] for row in store.list(REMOVED) if file_ok(row["path"])]
