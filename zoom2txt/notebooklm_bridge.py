"""Compendio local por curso para NotebookLM (sin llamadas de red).

Construye uno o más archivos de texto plano por curso a partir de las
transcripciones verificadas del perfil activo y los escribe en
``<carpeta de copia>/NotebookLM`` para que Google Drive para Escritorio los
sincronice automáticamente sin requerir credenciales adicionales.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from zoom2txt.security import redact
from zoom2txt.storage import atomic_write, file_ok, resolve_course_name, safe_name

COMPENDIUM_MAX_WORDS = 450_000
_DATE_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
_BLANK_LINE_RE = re.compile(r"\r?\n[ \t]*\r?\n+")


def _split_oversized_text(text: str, max_words: int) -> list[str]:
    """Divide una clase que excede ``max_words`` por párrafos y, si hace falta, por palabras."""
    paragraphs = [part.strip() for part in _BLANK_LINE_RE.split(text.strip()) if part.strip()]
    chunks: list[str] = []
    current_paras: list[str] = []
    current_words = 0
    for paragraph in paragraphs:
        words = paragraph.split()
        if not words:
            continue
        if len(words) <= max_words:
            if current_paras and current_words + len(words) > max_words:
                chunks.append("\n\n".join(current_paras))
                current_paras = []
                current_words = 0
            current_paras.append(paragraph)
            current_words += len(words)
        else:
            if current_paras:
                chunks.append("\n\n".join(current_paras))
                current_paras = []
                current_words = 0
            for start in range(0, len(words), max_words):
                chunks.append(" ".join(words[start : start + max_words]))
    if current_paras:
        chunks.append("\n\n".join(current_paras))
    return chunks


def build_compendium(
    course_name: str,
    entries: list[tuple[str, str]],
    max_words: int = COMPENDIUM_MAX_WORDS,
) -> list[str]:
    """Arma las partes del compendio de un curso respetando el orden y el tope de palabras.

    ``entries`` es una lista ya ordenada de tuplas ``(título_de_clase, texto)``.
    Ninguna clase se divide entre partes salvo que ella sola supere ``max_words``;
    en ese caso se parte por párrafos (líneas en blanco) y, si un párrafo único
    supera el límite, por bloques de palabras sin perder ni reordenar contenido.
    """
    if not entries:
        return []
    if max_words < 1:
        raise ValueError("max_words debe ser mayor que cero.")
    course = str(course_name or "").strip() or "Curso"
    grouped: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_words = 0

    for raw_title, raw_text in entries:
        title = str(raw_title or "").strip() or "Clase"
        body = str(raw_text or "").strip()
        word_count = len(body.split())
        if word_count <= max_words:
            if current and current_words + word_count > max_words:
                grouped.append(current)
                current = []
                current_words = 0
            current.append((title, body))
            current_words += word_count
        else:
            if current:
                grouped.append(current)
                current = []
                current_words = 0
            for piece in _split_oversized_text(body, max_words):
                grouped.append([(title, piece)])

    if current:
        grouped.append(current)

    total = len(grouped)
    parts: list[str] = []
    for index, sections in enumerate(grouped, 1):
        suffix = f" (parte {index} de {total})" if total > 1 else ""
        header = f"# {course} — compendio para NotebookLM{suffix}"
        blocks = [header]
        for title, body in sections:
            blocks.append(f"## {title}\n\n{body}" if body else f"## {title}")
        parts.append("\n\n".join(blocks) + "\n")
    return parts


def write_compendium(folder: Path, course_name: str, parts: list[str]) -> list[Path]:
    """Escribe las partes en UTF-8 sin BOM de forma atómica y limpia restos obsoletos del curso.

    Si un archivo ya existe con el mismo contenido exacto, no se reescribe para
    conservar su ``mtime`` y evitar subidas innecesarias en Google Drive.
    """
    if not parts:
        return []
    target_dir = Path(folder)
    target_dir.mkdir(parents=True, exist_ok=True)
    base = f"NotebookLM_{safe_name(course_name)}"
    if len(parts) == 1:
        targets = [target_dir / f"{base}.txt"]
    else:
        targets = [
            target_dir / f"{base}_parte_{index:02d}.txt"
            for index in range(1, len(parts) + 1)
        ]

    for path, text in zip(targets, parts, strict=True):
        encoded = text.encode("utf-8")
        if path.is_file() and path.read_bytes() == encoded:
            continue
        atomic_write(path, encoded)

    keep_names = {path.name for path in targets}
    course_pattern = re.compile(rf"^{re.escape(base)}(?:_parte_\d+)?\.txt$")
    for existing in target_dir.iterdir():
        if (
            not existing.is_symlink()
            and existing.is_file()
            and existing.name not in keep_names
            and course_pattern.match(existing.name)
        ):
            existing.unlink(missing_ok=True)
    return targets


def _entry_sort_key(row: dict) -> tuple[int, str, str]:
    """Ordena por fecha ``AAAA-MM-DD`` en ``display_name`` o ``name``; sin fecha van al final."""
    display = str(row.get("display_name") or "").strip()
    name = str(row.get("name") or "").strip()
    match = _DATE_RE.search(display) or _DATE_RE.search(name)
    label = (display or name or str(row.get("id") or "")).casefold()
    if match:
        return (0, match.group(1), label)
    return (1, "", label)


def update_course_compendium(
    settings,
    store,
    course_id: str,
    log: Callable[[str], None] | None,
    course_name: str = "",
) -> list[Path]:
    """Reconstruye el compendio de un curso a partir de sus TXT verificados del perfil activo.

    Nunca propaga excepciones: cualquier error se registra saneado con ``redact()``
    y la función devuelve ``[]``.
    """
    try:
        if not getattr(settings, "notebooklm_compendium", False):
            return []
        drive_raw = str(getattr(settings, "drive_dir", "") or "").strip()
        if not drive_raw or not Path(drive_raw).is_dir():
            if callable(log):
                log(
                    "[!] Compendio para NotebookLM omitido: la carpeta de copia no está "
                    "configurada o no está disponible."
                )
            return []
        cid = str(course_id or "").strip()
        if not cid:
            return []

        rows = store.list("job")
        matched: list[dict] = []
        resolved_course = str(course_name or "").strip()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("course_id") or "").strip() != cid:
                continue
            if not resolved_course:
                candidate = str(row.get("course_name") or "").strip()
                if candidate:
                    resolved_course = candidate
            if row.get("status") not in ("done", "sync_pending"):
                continue
            txt_raw = str(row.get("txt") or "").strip()
            txt_hash = str(row.get("txt_hash") or "").strip()
            if not (txt_raw and txt_hash and file_ok(txt_raw, txt_hash)):
                continue
            matched.append(row)

        if not matched:
            return []
        matched.sort(key=_entry_sort_key)

        entries: list[tuple[str, str]] = []
        for row in matched:
            title = str(
                row.get("display_name") or row.get("name") or row.get("id") or "Clase"
            ).strip()
            text = Path(row["txt"]).read_text(encoding="utf-8-sig")
            entries.append((title, text))

        if not resolved_course:
            resolved_course = resolve_course_name(store, cid)
        if not resolved_course:
            for row in matched:
                resolved_course = resolve_course_name(store, cid, str(row.get("id") or ""))
                if resolved_course:
                    break
        resolved_course = resolved_course or cid
        parts = build_compendium(resolved_course, entries)
        written = write_compendium(Path(drive_raw) / "NotebookLM", resolved_course, parts)
        if written and callable(log):
            names = ", ".join(path.name for path in written)
            log(f"[+] Compendio para NotebookLM actualizado: {names}")
        return written
    except Exception as exc:  # noqa: BLE001 — un fallo del compendio nunca afecta a la clase
        if callable(log):
            with suppress(Exception):
                log(f"[!] No se pudo actualizar el compendio para NotebookLM: {redact(exc)}")
        return []
