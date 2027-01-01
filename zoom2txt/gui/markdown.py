"""Markdown → HTML: el subconjunto que Qt sabe pintar, con las citas ``[n]`` como enlaces."""

from __future__ import annotations

import html
import re

from zoom2txt.gui import style

_CITE_INLINE = re.compile(r"\[(\d{1,3}(?:\s*[,\-–y]\s*\d{1,3})*)\]")
_LEGACY_CITE = re.compile(r"\[([^\[\]|]+?\|[^\[\]]+?)\]")
_LINK = re.compile(r'\[([^\]]+)\]\((https?://([^\s/)"]+)[^\s)"]*)\)')


def _link(match: re.Match) -> str:
    """Un enlace que dice a qué sitio lleva, porque su texto lo escribió el modelo."""
    label, url, site = match.groups()
    shown = label if site in label else f"{label} ({site})"
    return f'<a href="{url}" style="color:{style.LINK};">{shown}</a>'


def _inline(text: str, valid: set[int] | None) -> str:
    escaped = html.escape(text, quote=False)
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    escaped = re.sub(
        r"`([^`]+)`",
        lambda m: keep(
            f'<span style="font-family:{style.FONT_MONO}; font-size:12.5px; '
            f'background-color:{style.SURFACE_3};">&nbsp;{m.group(1)}&nbsp;</span>'
        ),
        escaped,
    )
    escaped = _LINK.sub(lambda m: keep(_link(m)), escaped)

    def cite(match: re.Match) -> str:
        numbers = [int(n) for n in re.findall(r"\d+", match.group(1))]
        body = match.group(1)
        if re.fullmatch(r"\d+\s*[\-–]\s*\d+", body.strip()) and 0 < numbers[1] - numbers[0] <= 12:
            numbers = list(range(numbers[0], numbers[1] + 1))
        if valid is None or not all(n in valid for n in numbers):
            return match.group(0)
        return keep(
            "".join(
                f'<a href="cite:{n}" style="color:{style.LINK}; background-color:{style.ACCENT_SUBTLE}; '
                f'text-decoration:none; font-size:11px; font-weight:700;">&nbsp;{n}&nbsp;</a>'
                + ("&#8201;" if i < len(numbers) - 1 else "")
                for i, n in enumerate(numbers)
            )
        )

    escaped = _CITE_INLINE.sub(cite, escaped)
    escaped = _LEGACY_CITE.sub(
        lambda m: keep(
            f'<span style="color:{style.LINK}; background-color:{style.ACCENT_SUBTLE}; '
            f'font-size:11.5px; font-weight:600;">&nbsp;{m.group(1)}&nbsp;</span>'
        ),
        escaped,
    )
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"__(.+?)__", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?<![\*\w])\*([^*\n]+?)\*(?![\*\w])", r"<i>\1</i>", escaped)
    escaped = re.sub(r"(?<![_\w])_([^_\n]+?)_(?![_\w])", r"<i>\1</i>", escaped)
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], escaped)


def render_markdown_to_html(text: str, valid_citations: set[int] | None = None) -> str:
    """Convierte el Markdown de una respuesta (títulos, listas, tablas, citas,
    bloques de código) a HTML acorde al tema activo. ``valid_citations`` son los
    números de fuente que deben convertirse en enlaces ``cite:n``."""
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    list_stack: list[str] = []
    index = 0

    def flush_paragraph() -> None:
        if paragraph:
            out.append(
                '<p style="margin:0 0 9px 0; line-height:150%;">'
                + "<br>".join(_inline(line, valid_citations) for line in paragraph)
                + "</p>"
            )
            paragraph.clear()

    def close_lists(depth: int = 0) -> None:
        while len(list_stack) > depth:
            out.append(f"</{list_stack.pop()}>")

    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()

        if stripped.startswith("```"):
            flush_paragraph()
            close_lists()
            block: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                block.append(lines[index])
                index += 1
            index += 1
            code = html.escape("\n".join(block))
            out.append(
                f'<table width="100%" cellspacing="0" cellpadding="10" style="margin:6px 0 10px 0;">'
                f'<tr><td style="background-color:{style.CONSOLE_BG}; border:1px solid {style.BORDER};">'
                f'<pre style="margin:0; font-family:{style.FONT_MONO}; font-size:12.5px; '
                f'color:{style.CONSOLE_FG};">{code}</pre></td></tr></table>'
            )
            continue

        if (
            "|" in stripped
            and index + 1 < len(lines)
            and re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", lines[index + 1].strip())
        ):
            flush_paragraph()
            close_lists()

            def cells(row: str) -> list[str]:
                return [c.strip() for c in row.strip().strip("|").split("|")]

            header = cells(stripped)
            index += 2
            rows: list[list[str]] = []
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(cells(lines[index]))
                index += 1
            border = f"border:1px solid {style.BORDER};"
            table = [
                '<table cellspacing="0" cellpadding="7" style="border-collapse:collapse; margin:6px 0 10px 0;">',
                "<tr>"
                + "".join(
                    f'<th style="{border} background-color:{style.SURFACE_2}; font-weight:650; '
                    f'text-align:left;">{_inline(cell, valid_citations)}</th>'
                    for cell in header
                )
                + "</tr>",
            ]
            for row in rows:
                table.append(
                    "<tr>"
                    + "".join(
                        f'<td style="{border}">{_inline(cell, valid_citations)}</td>' for cell in row
                    )
                    + "</tr>"
                )
            table.append("</table>")
            out.append("".join(table))
            continue

        if not stripped:
            flush_paragraph()
            close_lists()
            index += 1
            continue

        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if heading:
            flush_paragraph()
            close_lists()
            level = len(heading.group(1))
            size = {1: 18, 2: 16.5, 3: 15}.get(level, 14)
            out.append(
                f'<p style="margin:12px 0 6px 0; font-size:{size}px; font-weight:700; '
                f'color:{style.TEXT};">{_inline(heading.group(2), valid_citations)}</p>'
            )
            index += 1
            continue

        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            flush_paragraph()
            close_lists()
            out.append(
                f'<table width="100%" cellspacing="0" cellpadding="0" style="margin:8px 0;"><tr>'
                f'<td style="background-color:{style.BORDER}; font-size:1px;">&nbsp;</td></tr></table>'
            )
            index += 1
            continue

        if stripped.startswith(">"):
            flush_paragraph()
            close_lists()
            quote: list[str] = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote.append(lines[index].strip().lstrip(">").strip())
                index += 1
            out.append(
                f'<table width="100%" cellspacing="0" cellpadding="8" style="margin:4px 0 10px 0;"><tr>'
                f'<td width="3" style="background-color:{style.ACCENT};"></td>'
                f'<td style="background-color:{style.SURFACE_2}; color:{style.MUTED};">'
                + "<br>".join(_inline(line, valid_citations) for line in quote if line)
                + "</td></tr></table>"
            )
            continue

        bullet = re.match(r"^(\s*)([-*•+]|\d{1,3}[.)])\s+(.*)$", raw)
        if bullet:
            flush_paragraph()
            depth = min(3, len(bullet.group(1).replace("\t", "    ")) // 2) + 1
            kind = "ol" if bullet.group(2)[0].isdigit() else "ul"
            close_lists(depth)
            while len(list_stack) < depth:
                out.append(
                    f'<{kind} style="margin:2px 0 8px 0; -qt-list-indent:{len(list_stack) + 1};">'
                )
                list_stack.append(kind)
            out.append(
                f'<li style="margin-bottom:4px; line-height:145%;">'
                f"{_inline(bullet.group(3), valid_citations)}</li>"
            )
            index += 1
            continue

        if list_stack and raw.startswith(("  ", "\t")):
            # Continuación de un elemento de lista.
            out.append(f"<br>{_inline(stripped, valid_citations)}")
            index += 1
            continue

        close_lists()
        paragraph.append(stripped)
        index += 1

    flush_paragraph()
    close_lists()
    return "\n".join(out)
