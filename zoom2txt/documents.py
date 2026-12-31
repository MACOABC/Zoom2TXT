"""Lectura de documentos y troceado del texto que consulta el asistente.

Dos garantías que las pruebas verifican:

* **Nada se pierde.** Los trozos, sin lo que cada uno repite del anterior, tienen
  exactamente las palabras del documento y en su orden.
* **Todo se puede ubicar.** Cada trozo sabe de qué página, diapositiva, sección o
  minuto salió, para que la cita lleve al lugar correcto.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from zoom2txt.cleaning.subtitle_cleaner import vtt_a_texto

# Al cambiar la extracción o el troceado se sube este número: las fuentes ya
# indexadas con uno menor se vuelven a leer solas en la siguiente sincronización.
INDEX_VERSION = 2

SUPPORTED_EXTENSIONS = {
    ".txt": "txt",
    ".md": "txt",
    ".pdf": "pdf",
    ".pptx": "pptx",
    ".docx": "docx",
    ".ipynb": "notebook",
    ".py": "code",
    ".sql": "code",
    ".r": "code",
    ".html": "web",
    ".htm": "web",
}
SOURCE_KINDS = {
    "transcript": "Clase",
    "pdf": "PDF",
    "pptx": "Diapositivas",
    "docx": "Documento",
    "notebook": "Cuaderno",
    "code": "Código",
    "web": "Página",
}

TARGET_WORDS = 650
MAX_WORDS = 800
OVERLAP_WORDS = 100
SPEECH_WORDS_PER_MINUTE = 140
NOTEBOOK_OUTPUT_CHARS = 2_000


@dataclass
class SectionData:
    text: str
    metadata: dict = field(default_factory=dict)


@dataclass
class ChunkData:
    chunk_index: int
    content: str
    metadata: dict = field(default_factory=dict)


# ── Troceado ──────────────────────────────────────────────────────
_WORD = re.compile(r"\S+")
_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
_SENTENCE_END = (".", "!", "?", "…", ".»", ".\"", ".)", "?)", "!)", ":")


def split_paragraphs(text: str) -> list[str]:
    return [p.strip() for p in _PARAGRAPH_BREAK.split(text or "") if p.strip()]


def _cut_point(words: list[str], limit: int) -> int:
    """Dónde partir un párrafo largo: el último fin de frase que cabe, o el límite."""
    if len(words) <= limit:
        return len(words)
    for index in range(limit, max(1, int(limit * 0.6)), -1):
        if words[index - 1].endswith(_SENTENCE_END):
            return index
    return max(1, limit)


def _split_text(text: str, count: int) -> tuple[str, str]:
    """Separa las primeras ``count`` palabras conservando los saltos de línea."""
    for number, match in enumerate(_WORD.finditer(text), start=1):
        if number == count:
            return text[: match.end()].strip(), text[match.end() :].strip()
    return text.strip(), ""


def skip_words(text: str, count: int) -> str:
    """``text`` sin sus primeras ``count`` palabras."""
    return _split_text(text, count)[1] if count > 0 else text.strip()


class _Builder:
    """Acumula párrafos en trozos con solapamiento, sin descartar ninguno."""

    def __init__(self, target: int, maximum: int, overlap: int):
        self.target = max(1, target)
        self.maximum = max(2, maximum)
        self.overlap = max(0, min(overlap, self.maximum // 2))
        self.chunks: list[ChunkData] = []
        self.parts: list[str] = []
        self.words: list[str] = []
        self.carried = 0  # palabras del inicio que ya están en el trozo anterior
        self.meta: dict = {}

    @property
    def fresh(self) -> int:
        return len(self.words) - self.carried

    def flush(self) -> None:
        if self.fresh <= 0:
            return
        self.chunks.append(
            ChunkData(
                chunk_index=len(self.chunks),
                content="\n\n".join(self.parts),
                metadata={**self.meta, "word_count": len(self.words), "overlap": self.carried},
            )
        )
        tail = self.words[-self.overlap :] if self.overlap else []
        self.parts = [" ".join(tail)] if tail else []
        self.words = list(tail)
        self.carried = len(tail)
        self.meta = {}

    def _merge_meta(self, metadata: dict) -> None:
        for key, value in metadata.items():
            if key not in self.meta:
                self.meta[key] = value
            elif key in ("page", "slide") and self.meta[key] != value:
                self.meta[key] = f"{str(self.meta[key]).split('-')[0]}-{value}"

    def _append(self, text: str, words: list[str], metadata: dict) -> None:
        self._merge_meta(metadata)
        self.parts.append(text)
        self.words.extend(words)
        if len(self.words) >= self.target:
            self.flush()

    def add(self, text: str, metadata: dict) -> None:
        words = text.split()
        done = 0
        while words:
            room = self.maximum - len(self.words)
            meta = dict(metadata)
            if done and isinstance(meta.get("approx_minute"), int):
                meta["approx_minute"] += round(done / SPEECH_WORDS_PER_MINUTE)
                meta.pop("exact_minute", None)
            if len(words) <= room:
                self._append(text, words, meta)
                return
            if self.fresh >= self.target // 2:
                self.flush()
                continue
            # Hay poco acumulado: se completa con el comienzo del párrafo, hasta un
            # fin de frase, en vez de descartarlo o dejar un trozo minúsculo.
            count = _cut_point(words, room)
            head, text = _split_text(text, count)
            self._append(head, words[:count], meta)
            self.flush()
            words = words[count:]
            done += count


def chunk_sections(
    sections: list[SectionData],
    target_words: int = TARGET_WORDS,
    max_words: int = MAX_WORDS,
    overlap_words: int = OVERLAP_WORDS,
) -> list[ChunkData]:
    """Divide las secciones en trozos de ~650 palabras (800 como máximo) con 100 de
    solapamiento, respetando párrafos y frases y conservando la ubicación."""
    builder = _Builder(target_words, max_words, overlap_words)
    for section in sections:
        for paragraph in split_paragraphs(section.text):
            builder.add(paragraph, section.metadata)
    builder.flush()
    return builder.chunks


def shared_words(before: str, after: str) -> int:
    """Con cuántas palabras del final de un trozo empieza el siguiente. Solo hace falta con
    trozos guardados antes de que la app anotara ese dato."""
    end, start = before.split(), after.split()
    for size in range(min(MAX_WORDS // 2, len(end), len(start)), 7, -1):
        if end[-size:] == start[:size]:
            return size
    return 0


# ── Transcripciones ───────────────────────────────────────────────
_TIME_MARK = re.compile(r"\[(~?)(\d{1,2}):(\d{2})(?::\d{2})?\]")
_TIME_MARK_HEAD = re.compile(r"^\s*" + _TIME_MARK.pattern)


def transcript_minutes(paragraphs: list[str]) -> list[dict]:
    """Minuto de cada párrafo de una transcripción: ``{"approx_minute": 35}``.

    Una marca inicial ``[H:MM]`` es el minuto exacto (se añade ``"exact_minute": True``)
    y ``[~H:MM]`` uno estimado. Los párrafos sin marca avanzan desde la última a ~140
    palabras por minuto o, si no hay ninguna, desde el comienzo de la clase."""
    minutes: list[dict] = []
    running_words = 0
    anchor: int | None = None
    anchor_words = 0
    for paragraph in paragraphs:
        match = _TIME_MARK_HEAD.match(paragraph)
        if match:
            anchor = int(match.group(2)) * 60 + int(match.group(3))
            anchor_words = running_words
            exact = not match.group(1)
            minutes.append(
                {"approx_minute": anchor, "exact_minute": True}
                if exact
                else {"approx_minute": max(1, anchor)}
            )
        elif anchor is not None:
            advanced = round((running_words - anchor_words) / SPEECH_WORDS_PER_MINUTE)
            minutes.append({"approx_minute": max(1, anchor + advanced)})
        else:
            minutes.append(
                {"approx_minute": max(1, round(running_words / SPEECH_WORDS_PER_MINUTE) + 1)}
            )
        running_words += len(paragraph.split())
    return minutes


def minute_at(text: str, position: int, metadata: dict) -> dict:
    """Los metadatos de un trozo con el minuto en que se dijo lo que hay en esa posición: el de
    la última marca o, si no hay ninguna antes, el del trozo más lo que se avanzó desde ahí."""
    marks = list(_TIME_MARK.finditer(text, 0, position))
    if marks:
        tilde, hours, minutes = marks[-1].groups()
        minute, exact, since = int(hours) * 60 + int(minutes), not tilde, marks[-1].end()
    elif "approx_minute" in metadata:
        minute, since = metadata["approx_minute"], 0
        exact = position == 0 and metadata.get("exact_minute", False)
    else:
        return metadata
    if not exact:
        minute += round(len(text[since:position].split()) / SPEECH_WORDS_PER_MINUTE)
    return {**metadata, "approx_minute": minute, "exact_minute": exact}


def minute_label(minute: int, exact: bool = False) -> str:
    """«min 35» o «1 h 05 min», con «~» si el minuto es estimado."""
    about = "" if exact else "~"
    if minute < 60:
        return f"min {about}{minute}"
    return f"{about}{minute // 60} h {minute % 60:02d} min"


def locator(metadata: dict, source_type: str) -> str:
    """Dónde está un trozo dentro de su fuente: «min 35», «pág. 4» o «diap. 7 · Título»."""
    parts = []
    if metadata.get("page"):
        parts.append(f"pág. {metadata['page']}")
    if metadata.get("slide"):
        parts.append(f"diap. {metadata['slide']}")
    minute = metadata.get("approx_minute")
    if isinstance(minute, int) and source_type == "transcript":
        parts.append(minute_label(minute, bool(metadata.get("exact_minute"))))
    if metadata.get("cell"):
        parts.append(f"celda {metadata['cell']}")
    if metadata.get("section"):
        parts.append(str(metadata["section"])[:60])
    return " · ".join(parts)


def transcript_sections(text: str, base_metadata: dict | None = None) -> list[SectionData]:
    paragraphs = split_paragraphs(text)
    return [
        SectionData(text=paragraph, metadata={**(base_metadata or {}), **minute})
        for paragraph, minute in zip(paragraphs, transcript_minutes(paragraphs), strict=True)
    ]


def chunk_text(
    text: str,
    base_metadata: dict | None = None,
    target_words: int = TARGET_WORDS,
    max_words: int = MAX_WORDS,
    overlap_words: int = OVERLAP_WORDS,
    is_transcript: bool = False,
) -> list[ChunkData]:
    """Trocea un texto plano o una transcripción."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if cleaned.startswith("WEBVTT"):
        cleaned = vtt_a_texto(cleaned)
    if is_transcript:
        sections = transcript_sections(cleaned, base_metadata)
    else:
        sections = [SectionData(text=cleaned, metadata=dict(base_metadata or {}))]
    return chunk_sections(sections, target_words, max_words, overlap_words)


# ── Lectura por formato ───────────────────────────────────────────
def _read_plain(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _pdf_sections(path: Path, check_cancel) -> Iterator[SectionData]:
    import logging

    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    for number, page in enumerate(PdfReader(str(path)).pages, start=1):
        check_cancel()
        text = (page.extract_text() or "").strip()
        if text:
            yield SectionData(text=text, metadata={"page": number})


def _row_text(cells) -> str:
    return " | ".join(cell.text.strip() for cell in cells if cell.text.strip())


def _shape_texts(shapes) -> Iterator[str]:
    """Texto de cada forma, entrando también en las agrupadas."""
    for shape in shapes:
        inner = getattr(shape, "shapes", None)
        if inner is not None:
            yield from _shape_texts(inner)
            continue
        if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
            yield shape.text_frame.text.strip()
        if getattr(shape, "has_table", False):
            for row in shape.table.rows:
                text = _row_text(row.cells)
                if text:
                    yield text


_DIAGRAM_TEXT = re.compile(rb"<a:t>([^<]+)</a:t>")


def _diagram_texts(slide) -> Iterator[str]:
    """Texto de los SmartArt, que python-pptx no expone como formas."""
    from html import unescape

    for relation in slide.part.rels.values():
        if relation.is_external or not relation.reltype.endswith("/diagramData"):
            continue
        items = [
            unescape(raw.decode("utf-8", errors="replace")).strip()
            for raw in _DIAGRAM_TEXT.findall(relation.target_part.blob)
        ]
        text = " · ".join(item for item in items if item)
        if text:
            yield text


def _pptx_sections(path: Path, check_cancel) -> Iterator[SectionData]:
    from pptx import Presentation

    for number, slide in enumerate(Presentation(str(path)).slides, start=1):
        check_cancel()
        parts = [*_shape_texts(slide.shapes), *_diagram_texts(slide)]
        if slide.has_notes_slide:
            notes = getattr(slide.notes_slide, "notes_text_frame", None)
            if notes is not None and notes.text.strip():
                parts.append(notes.text.strip())
        if not parts:
            continue
        metadata: dict = {"slide": number}
        title = slide.shapes.title
        if title is not None and title.text.strip():
            metadata["section"] = title.text.strip()[:120]
        yield SectionData(text="\n\n".join(parts), metadata=metadata)


def _docx_sections(path: Path, check_cancel) -> Iterator[SectionData]:
    """Párrafos y tablas en el orden en que aparecen en el documento."""
    from docx import Document
    from docx.table import Table

    heading = ""
    buffer: list[str] = []

    def section() -> SectionData:
        data = SectionData("\n\n".join(buffer), {"section": heading} if heading else {})
        buffer.clear()
        return data

    for block in Document(str(path)).iter_inner_content():
        check_cancel()
        if isinstance(block, Table):
            buffer.extend(text for text in (_row_text(row.cells) for row in block.rows) if text)
            continue
        text = block.text.strip()
        if not text:
            continue
        style = str(getattr(getattr(block, "style", None), "name", "") or "").lower()
        if style.startswith(("heading", "título", "titulo")):
            if buffer:
                yield section()
            heading = text[:120]
        buffer.append(text)
    if buffer:
        yield section()


def _notebook_output(output: dict) -> str:
    if output.get("output_type") == "error":
        return f"{output.get('ename', 'Error')}: {output.get('evalue', '')}".strip()
    raw = output.get("text")
    if raw is None:
        raw = (output.get("data") or {}).get("text/plain", "")
    return ("".join(raw) if isinstance(raw, list) else str(raw)).strip()


def _notebook_sections(path: Path, check_cancel) -> Iterator[SectionData]:
    """Celdas de un cuaderno de Jupyter: apuntes, código y resultados de texto."""
    notebook = json.loads(_read_plain(path))
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    if not isinstance(cells, list):
        raise ValueError("El cuaderno no tiene celdas legibles.")
    heading = ""
    for number, cell in enumerate(cells, start=1):
        check_cancel()
        if not isinstance(cell, dict):
            continue
        source = cell.get("source", "")
        text = ("".join(source) if isinstance(source, list) else str(source)).strip()
        if cell.get("cell_type") == "code":
            outputs = [_notebook_output(o) for o in cell.get("outputs") or [] if isinstance(o, dict)]
            result = "\n".join(o for o in outputs if o)[:NOTEBOOK_OUTPUT_CHARS]
            text = "\n".join(p for p in (text, f"Resultado:\n{result}" if result else "") if p)
        else:
            title = re.search(r"^#{1,6}\s+(.+)$", text, re.M)
            if title:
                heading = title.group(1).strip()[:120]
        if text:
            metadata: dict = {"cell": number}
            if heading:
                metadata["section"] = heading
            yield SectionData(text=text, metadata=metadata)


def _html_sections(path: Path, check_cancel) -> Iterator[SectionData]:
    from html.parser import HTMLParser

    class Reader(HTMLParser):
        skipped = {"script", "style", "noscript", "svg", "head"}
        blocks = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.depth = 0
            self.parts: list[str] = []

        def handle_starttag(self, tag, attrs):
            if tag in self.skipped:
                self.depth += 1
            elif tag in self.blocks:
                self.parts.append("\n\n")

        def handle_endtag(self, tag):
            if tag in self.skipped:
                self.depth = max(0, self.depth - 1)
            elif tag in self.blocks:
                self.parts.append("\n\n")

        def handle_data(self, data):
            if not self.depth:
                self.parts.append(re.sub(r"\s+", " ", data))

    reader = Reader()
    reader.feed(_read_plain(path))
    reader.close()
    check_cancel()
    for paragraph in split_paragraphs("".join(reader.parts)):
        yield SectionData(text=paragraph)


_READERS = {
    "pdf": _pdf_sections,
    "pptx": _pptx_sections,
    "docx": _docx_sections,
    "notebook": _notebook_sections,
    "web": _html_sections,
}


def extract_sections_from_file(
    path: Path, source_type: str | None = None, cancelled=None
) -> list[SectionData]:
    """Extrae el texto por secciones. ``cancelled`` permite abandonar un documento
    largo a la mitad (por ejemplo, al cerrar la aplicación)."""
    path = Path(path)

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("Indexación cancelada.")

    kind = SUPPORTED_EXTENSIONS.get(path.suffix.lower())
    if kind in _READERS:
        return list(_READERS[kind](path, check_cancel))
    if kind is None and source_type not in ("transcript", "txt"):
        raise ValueError(f"Formato de archivo no soportado por el asistente: {path.suffix}")
    raw = _read_plain(path)
    if raw.lstrip().startswith("WEBVTT"):
        raw = vtt_a_texto(raw)
    if source_type == "transcript":
        return transcript_sections(raw)
    return [SectionData(text=p) for p in split_paragraphs(raw)]
