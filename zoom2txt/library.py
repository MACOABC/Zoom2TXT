"""La biblioteca: las transcripciones guardadas en esta PC, su curso y sus cifras."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath

from zoom2txt.blackboard.registry import short_name_for
from zoom2txt.config import Settings
from zoom2txt.storage import StateStore, file_ok
from zoom2txt.transcription.timing import spoken_words

TXT_SUFFIX = "_Para_NotebookLM.txt"
_CLASS_NAME = re.compile(
    r"^(?P<course>.+?)_(?P<kind>Semana|Clase)0*(?P<number>\d{1,3})"
    r"(?:_(?P<date>\d{4}-\d{2}-\d{2}))?(?:_[0-9a-f]{8})?$"
)
_HASH_SUFFIX = re.compile(r"_[0-9a-f]{8}$")
_WEEK = re.compile(r"(?:\bs|semana)\s*0*(\d+)")
_ACCOUNT_FOLDER = re.compile(r"[0-9a-f]{20}")
_word_counts: dict[tuple[str, int, int], int] = {}


# ── Archivos de esta cuenta ───────────────────────────────────────
def of_another_account(folder: Path, path: Path, namespace: str) -> bool:
    """¿Está en la carpeta de otra cuenta? Cada una guarda lo suyo en una con su código."""
    folder, path = folder.resolve(), path.resolve()
    top, *rest = path.relative_to(folder).parts if path.is_relative_to(folder) else ("",)
    return bool(rest) and top != namespace and _ACCOUNT_FOLDER.fullmatch(top) is not None


def own_files(folder: Path, namespace: str) -> Iterator[Path]:
    """Los archivos de una carpeta, sin temporales ni los de otra cuenta."""
    for entry in sorted(folder.iterdir()) if folder.is_dir() else ():
        if not entry.is_dir():
            inside = [entry]
        elif of_another_account(folder, entry / "x", namespace):
            inside = []
        else:
            inside = sorted(entry.rglob("*"))
        yield from (path for path in inside if not path.name.startswith((".", "~$")))


# ── Nombres ───────────────────────────────────────────────────────
def fold(text: str) -> str:
    """El texto sin mayúsculas ni tildes, para comparar."""
    value = unicodedata.normalize("NFKD", str(text).casefold())
    return "".join(c for c in value if not unicodedata.combining(c))


def matches(query: str, text: str) -> bool:
    """¿Están en el texto todas las palabras buscadas? Los números se comparan enteros:
    «semana 2» no encuentra la semana 12 ni una clase de 2026."""
    query, text = (_WEEK.sub(r"semana\1", fold(value)) for value in (query, text))
    for word in query.split():
        start = r"(?<!\d)0*" if word[0].isdigit() else ""
        end = r"(?!\d)" if word[-1].isdigit() else ""
        if not re.search(start + re.escape(word) + end, text):
            return False
    return True


def friendly_title(name: str, with_course: bool = False, is_class: bool = True) -> str:
    """Nombre legible de una fuente para listas estrechas.

    'AprendizDeMaquina755_Semana05_2026-09-22_198c495c' → 'Semana 5 · 22/09/2026'
    (con ``with_course`` antepone el curso). Los materiales (``is_class=False``)
    solo pierden el sufijo técnico de ocho caracteres. El nombre real no cambia
    en disco."""
    text = str(name or "").strip()
    match = _CLASS_NAME.match(text) if is_class else None
    if not match:
        return _HASH_SUFFIX.sub("", text) or text
    label = f"{match['kind']} {int(match['number'])}"
    if match["date"]:
        year, month, day = match["date"].split("-")
        label += f" · {day}/{month}/{year}"
    return f"{match['course']} · {label}" if with_course else label


def course_prefix(name: str) -> str:
    """'AprendizDeMaquina_Semana14' → 'AprendizDeMaquina'."""
    match = re.match(r"(.+?)_(Semana|Clase)\d+", name)
    return match.group(1) if match else name


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit != "MB" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


NO_COURSE = ("general", "Sin curso")  # (id, nombre) de lo que no pertenece a ninguno


class CourseResolver:
    """Averigua de qué curso es un archivo con lo que la app ya sabe. Carga los registros una
    sola vez: así, leer cientos de archivos no repite consultas."""

    def __init__(self, store: StateStore):
        published = [*store.get("meta", "current_courses").get("choices", []), *store.list("course")]
        self.known_courses = {
            str(c["id"]): str(c["name"]) for c in published if c.get("id") and c.get("name")
        }
        # «APRENDIZ. DE MÁQUINA / 755» también se reconoce como «AprendizDeMaquina», salvo que
        # dos cursos se llamen igual.
        named: dict[str, set[str]] = defaultdict(set)
        for cid, name in self.known_courses.items():
            for text in (name, name.split("/")[0]):
                named[short_name_for(text).lower()].add(cid)
        for course in store.list_rag_courses():
            if course["id"] not in self.known_courses:
                self.known_courses[course["id"]] = course["name"]
                named.setdefault(short_name_for(course["name"]).lower(), {course["id"]})
        self._by_name = {short: ids.pop() for short, ids in named.items() if len(ids) == 1}
        self._recordings = store.list("recording")
        self._jobs = store.list("job")
        self._catalog = store.list("catalog")

    def resolve(self, path: Path, course_id: str = "", course_name: str = "") -> tuple[str, str]:
        """(id, nombre) del curso: el indicado, el de la clase registrada o el que dice el nombre
        del archivo."""
        cid = str(course_id or "").strip()
        stem = path.name.removesuffix(TXT_SUFFIX) if path.name.endswith(TXT_SUFFIX) else path.stem
        prefix = course_prefix(stem)
        cid = cid or self._registered(path, stem) or self._by_name.get(prefix.lower(), "")
        if not cid:
            return (prefix, prefix) if prefix != stem else NO_COURSE
        name = str(course_name or "").strip() or self.known_courses.get(cid, "")
        return cid, name or self._catalog_name(cid) or cid

    def _registered(self, path: Path, stem: str) -> str:
        """Curso de la clase que produjo este archivo."""
        for row, file in (
            *((row, row.get("path")) for row in self._recordings),
            *((row, row.get("txt")) for row in self._jobs),
        ):
            same_file = bool(file) and Path(file).name == path.name
            if (same_file or stem in (row.get("name"), row.get("display_name"))) and row.get(
                "course_id"
            ):
                return str(row["course_id"]).strip()
        return ""

    def _catalog_name(self, cid: str) -> str:
        names = (row.get("course_name") for row in self._catalog if row.get("course_id") == cid)
        return next(filter(None, names), "")


# ── Transcripciones ───────────────────────────────────────────────
@dataclass
class Transcript:
    path: Path
    name: str
    course: str
    week: int
    words: int
    modified: datetime

    @property
    def order(self) -> tuple[int, str, str]:
        """Para ordenar por semana y, dentro de ella, por la fecha de la clase."""
        day = re.search(r"\d{4}-\d{2}-\d{2}", self.name)
        return self.week, day[0] if day else "", self.name


@dataclass
class LibraryStats:
    items: list[Transcript] = field(default_factory=list)
    videos: int = 0
    videos_size: int = 0

    @property
    def total_words(self) -> int:
        return sum(item.words for item in self.items)

    @property
    def by_course(self) -> Counter[str]:
        return Counter(item.course for item in self.items)

    @property
    def by_week(self) -> Counter[int]:
        return Counter(item.week for item in self.items if item.week)


def word_count(path: Path) -> int:
    """Palabras dichas en una transcripción. Se recuerda mientras el archivo no cambie."""
    info = path.stat()
    key = (str(path), info.st_size, info.st_mtime_ns)
    if key not in _word_counts:
        _word_counts[key] = spoken_words(path.read_text(encoding="utf-8", errors="replace"))
    return _word_counts[key]


def relink_transcripts(settings: Settings, store: StateStore | None = None) -> int:
    """Vuelve a encontrar los TXT que cambiaron de lugar (otra PC, un respaldo o la carpeta
    movida). Solo acepta el mismo nombre con la misma huella. Devuelve cuántas clases arregló."""
    store = store or StateStore(settings)
    lost = [
        (kind, row["id"], name, row[name], row[checksum])
        for kind, name, checksum in (("job", "txt", "txt_hash"), ("recording", "path", "checksum"))
        for row in store.list(kind)
        if row.get(name) and row.get(checksum) and not file_ok(row[name])
    ]
    if not lost:
        return 0
    here: dict[str, list[Path]] = {}
    for path in own_files(settings.transcripts_dir, store.namespace):
        here.setdefault(path.name, []).append(path)
    fixed = 0
    for kind, key, name, old, checksum in lost:
        candidates = here.get(PureWindowsPath(old).name, ())  # entiende rutas de ambos sistemas
        path = next((path for path in candidates if file_ok(path, checksum)), None)
        if path:
            store.put(kind, key, **{name: str(path)})
            fixed += kind == "job"
    return fixed


def scan_library(settings: Settings, cancelled=lambda: False) -> LibraryStats:
    """Lee la carpeta de transcripciones; lo que no se pueda abrir se salta."""
    stats = LibraryStats()
    store = StateStore(settings)
    resolver = CourseResolver(store)
    for path in own_files(settings.transcripts_dir, store.namespace):
        if cancelled():
            return stats
        if not path.name.endswith(TXT_SUFFIX):
            continue
        name = path.name[: -len(TXT_SUFFIX)]
        week = re.search(r"_Semana(\d+)", name)
        try:
            words = word_count(path)
            modified = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            continue
        if words:
            course = resolver.resolve(path)[1]
            stats.items.append(
                Transcript(path, name, course, int(week[1]) if week else 0, words, modified)
            )
    for video in own_files(settings.videos_dir, store.namespace):
        with suppress(OSError):  # la cola puede borrarlo mientras se cuenta
            if video.suffix.lower() == ".mp4":
                stats.videos_size += video.stat().st_size
                stats.videos += 1
    return stats
