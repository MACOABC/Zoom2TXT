"""La biblioteca: las transcripciones guardadas en esta PC, su curso y sus cifras."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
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
_word_counts: dict[tuple[str, int, int], int] = {}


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
    """Relaciona un archivo con su curso usando lo que la app ya sabe. Carga los
    catálogos una sola vez, así sincronizar cientos de archivos no repite
    consultas por cada uno."""

    def __init__(self, store: StateStore):
        self.known_courses: dict[str, str] = {}
        self.short_to_course: dict[str, tuple[str, str]] = {}
        meta = store.get("meta", "current_courses")
        for choice in meta.get("choices", []):
            if choice.get("id") and choice.get("name"):
                self._remember(str(choice["id"]), str(choice["name"]), override=True)
        for course in store.list("course"):
            if course.get("id") and course.get("name"):
                self._remember(str(course["id"]), str(course["name"]), override=True)
        for course in store.list_rag_courses():
            if course.get("id") and course.get("name"):
                self._remember(str(course["id"]), str(course["name"]), override=False)
        self.recordings = store.list("recording")
        self.jobs = store.list("job")
        self.catalog = store.list("catalog")

    def _remember(self, cid: str, name: str, override: bool) -> None:
        short = short_name_for(name).lower()
        if override:
            self.known_courses[cid] = name
            self.short_to_course[short] = (cid, name)
        else:
            self.known_courses.setdefault(cid, name)
            self.short_to_course.setdefault(short, (cid, name))

    def resolve(self, file_path: Path, course_id: str = "", course_name: str = "") -> tuple[str, str]:
        cid = str(course_id or "").strip()
        cname = str(course_name or "").strip()
        if cid and not cname and cid in self.known_courses:
            cname = self.known_courses[cid]
        if cid and cname:
            return cid, cname

        resolved_str = str(file_path.resolve()) if file_path.exists() else str(file_path)
        if file_path.name.endswith(TXT_SUFFIX):
            stem = file_path.name[: -len(TXT_SUFFIX)]
        else:
            stem = file_path.stem

        for rec in self.recordings:
            rec_path = rec.get("path", "")
            rec_name = rec.get("name", "")
            if (rec_path and Path(rec_path).name == file_path.name) or (rec_name and rec_name == stem):
                rcid = str(rec.get("course_id", "")).strip()
                if rcid:
                    cid = cid or rcid
                    cname = cname or self.known_courses.get(rcid, "")
                    break

        if not cid:
            for job in self.jobs:
                job_txt = job.get("txt", "")
                job_name = job.get("name", "") or job.get("display_name", "")
                if (job_txt and (job_txt == resolved_str or Path(job_txt).name == file_path.name)) or (
                    job_name and job_name == stem
                ):
                    jcid = str(job.get("course_id", "")).strip()
                    if jcid:
                        cid = jcid
                        cname = cname or self.known_courses.get(jcid, "")
                        break

        if cid and not cname:
            for cat in self.catalog:
                if str(cat.get("course_id", "")) == cid and cat.get("course_name"):
                    cname = str(cat["course_name"])
                    break

        prefix = course_prefix(stem)
        if not cid and prefix.lower() in self.short_to_course:
            cid, cname = self.short_to_course[prefix.lower()]
        if not cid:
            cid = prefix or "general"
        if not cname:
            cname = self.known_courses.get(cid, prefix or cid)
        return cid, cname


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
    for path in settings.transcripts_dir.rglob(f"*{TXT_SUFFIX}"):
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
    resolver = CourseResolver(StateStore(settings))
    for path in sorted(settings.transcripts_dir.rglob(f"*{TXT_SUFFIX}")):
        if cancelled():
            return stats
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
    sizes = [video.stat().st_size for video in settings.videos_dir.rglob("*.mp4")]
    stats.videos, stats.videos_size = len(sizes), sum(sizes)
    return stats
