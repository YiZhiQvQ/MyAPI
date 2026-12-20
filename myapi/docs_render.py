"""Safe, dependency-free Markdown subset renderer for the in-app user guide.

The guide is authored as ``docs/USER_GUIDE.md`` (one source for the repo and
the admin "使用文档" page).  This module converts the subset we use -- headings,
paragraphs, lists, tables, fenced code, blockquotes and links -- into HTML.

Security: raw HTML in the source is always escaped; only a small allowlist of
inline constructs (code spans, **bold**, http(s)/mailto links) is emitted.
The output is trusted local documentation (not user input), but escaping keeps
the page safe even if a doc is edited carelessly.

Python 3.8 compatible; standard library only.
"""

from __future__ import annotations

import html
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

_CODE_SPAN_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:https?://|mailto:)[^\s)]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_FENCE_RE = re.compile(r"^```([A-Za-z0-9_+-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{3,4})\s+(.+?)\s*#*\s*$")
_UL_RE = re.compile(r"^\s*[-*]\s+(.+?)\s*$")
_OL_RE = re.compile(r"^\s*(\d+)[.]\s+(.+?)\s*$")
_HR_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _slug_fallback(index: int, prefix: str) -> str:
    return "%s-%d" % (prefix, index)


def _inline(raw: str) -> str:
    """Render inline Markdown (code spans, links, bold) with raw HTML escaped."""
    text = str(raw or "")
    codes: List[str] = []

    def _stash(match: "re.Match[str]") -> str:
        codes.append("<code>%s</code>" % html.escape(match.group(1), quote=False))
        return "\x00C%d\x00" % (len(codes) - 1)

    text = _CODE_SPAN_RE.sub(_stash, text)
    text = html.escape(text, quote=True)

    def _link(match: "re.Match[str]") -> str:
        label = match.group(1)
        href = match.group(2)
        # html.escape already escaped '&' and ';' etc; href was matched on the
        # escaped text, so it is safe inside the attribute.  Only http(s)/mailto
        # were allowed by the regex.
        return '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (href, label)

    text = _LINK_RE.sub(_link, text)
    text = _BOLD_RE.sub(r"<strong>\1</strong>", text)

    def _restore(match: "re.Match[str]") -> str:
        idx = int(match.group(1))
        return codes[idx] if 0 <= idx < len(codes) else ""

    text = re.sub(r"\x00C(\d+)\x00", _restore, text)
    return text


def _split_table_row(line: str) -> List[str]:
    raw = line.strip()
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|"):
        raw = raw[:-1]
    return [cell.strip() for cell in raw.split("|")]


def _table_block(lines: List[str], start: int) -> Tuple[str, int]:
    header = _split_table_row(lines[start])
    rows: List[List[str]] = []
    idx = start + 2
    while idx < len(lines) and lines[idx].strip().startswith("|"):
        rows.append(_split_table_row(lines[idx]))
        idx += 1
    out = ['<div class="docs-table-wrap"><table class="docs-table"><thead><tr>']
    for cell in header:
        out.append("<th>%s</th>" % _inline(cell))
    out.append("</tr></thead><tbody>")
    for row in rows:
        out.append("<tr>")
        for i in range(len(header)):
            out.append("<td>%s</td>" % _inline(row[i] if i < len(row) else ""))
        out.append("</tr>")
    out.append("</tbody></table></div>")
    return "".join(out), idx


def _starts_block(lines: List[str], idx: int) -> bool:
    line = lines[idx]
    stripped = line.strip()
    if not stripped:
        return True
    if _FENCE_RE.match(line) or _HEADING_RE.match(line) or _HR_RE.match(line):
        return True
    if _UL_RE.match(line) or _OL_RE.match(line) or stripped.startswith(">"):
        return True
    if stripped.startswith("|") and idx + 1 < len(lines) and _TABLE_SEP_RE.match(lines[idx + 1]):
        return True
    return False


def render_markdown(
    text: str,
    *,
    id_prefix: str = "doc",
    collect_headings: Optional[List[Dict[str, str]]] = None,
) -> str:
    """Render the supported Markdown subset into safe HTML.

    ``collect_headings`` (if provided) receives ``{"id","title","level"}`` for
    each ``###``/``####`` heading, in order, so the page can build a nested TOC.
    """
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[str] = []
    i = 0
    n = len(lines)
    sub_idx = 0

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # fenced code
        fence = _FENCE_RE.match(line)
        if fence:
            lang = fence.group(1) or ""
            i += 1
            buf: List[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            if i < n:
                i += 1
            lang_attr = ' data-lang="%s"' % html.escape(lang) if lang else ""
            out.append('<pre class="docs-code"><code%s>%s</code></pre>' % (lang_attr, html.escape("\n".join(buf), quote=False)))
            continue

        # h3/h4 inside a section
        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title_raw = heading.group(2).strip()
            sub_idx += 1
            hid = "%s-%d" % (id_prefix, sub_idx)
            if collect_headings is not None:
                collect_headings.append({"id": hid, "title": title_raw, "level": str(level)})
            out.append('<h%d id="%s">%s</h%d>' % (level, hid, _inline(title_raw), level))
            i += 1
            continue

        # horizontal rule
        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue

        # table
        if stripped.startswith("|") and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            html_table, i = _table_block(lines, i)
            out.append(html_table)
            continue

        # blockquote (one or more consecutive > lines; blank > lines separate paragraphs)
        if stripped.startswith(">"):
            quote_lines: List[str] = []
            while i < n and lines[i].strip().startswith(">"):
                content = lines[i].strip()[1:].lstrip()
                quote_lines.append(content)
                i += 1
            paragraphs: List[str] = []
            cur: List[str] = []
            for ql in quote_lines:
                if not ql.strip():
                    if cur:
                        paragraphs.append(" ".join(cur))
                        cur = []
                else:
                    cur.append(ql)
            if cur:
                paragraphs.append(" ".join(cur))
            out.append('<blockquote class="docs-quote">' + "".join("<p>%s</p>" % _inline(p) for p in paragraphs) + "</blockquote>")
            continue

        # unordered list
        if _UL_RE.match(line):
            items: List[str] = []
            while i < n:
                m = _UL_RE.match(lines[i])
                if not m:
                    break
                item = m.group(1)
                i += 1
                # continuation lines (indented, not a new list item/blank/block)
                while i < n and lines[i].strip() and not _UL_RE.match(lines[i]) and not _OL_RE.match(lines[i]) and not _starts_block(lines, i):
                    item += " " + lines[i].strip()
                    i += 1
                items.append("<li>%s</li>" % _inline(item))
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # ordered list
        if _OL_RE.match(line):
            items = []
            while i < n:
                m = _OL_RE.match(lines[i])
                if not m:
                    break
                item = m.group(2)
                i += 1
                while i < n and lines[i].strip() and not _OL_RE.match(lines[i]) and not _UL_RE.match(lines[i]) and not _starts_block(lines, i):
                    item += " " + lines[i].strip()
                    i += 1
                items.append("<li>%s</li>" % _inline(item))
            out.append("<ol>" + "".join(items) + "</ol>")
            continue

        # paragraph: join consecutive plain lines with a space
        paras: List[str] = [stripped]
        i += 1
        while i < n and not _starts_block(lines, i):
            paras.append(lines[i].strip())
            i += 1
        out.append("<p>%s</p>" % _inline(" ".join(paras)))

    return "\n".join(out)


def _plain(html_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(html_text or ""))
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def substitute_placeholders(text: str, values: Dict[str, Any]) -> str:
    out = str(text or "")
    for key in ("brand", "tagline", "subtitle", "version"):
        out = out.replace("{{%s}}" % key, str(values.get(key) or ""))
    return out


def build_guide(
    markdown_text: str,
    values: Dict[str, Any],
    *,
    updated_at: Optional[int] = None,
) -> Dict[str, Any]:
    """Parse the guide into intro + numbered sections + nested TOC metadata."""
    text = substitute_placeholders(str(markdown_text or "").replace("\r\n", "\n"), values)
    lines = text.split("\n")

    # Pull the H1 document title; remember intro before the first "## ".
    title = ""
    body_start = 0
    for idx, line in enumerate(lines):
        if line.startswith("# "):
            title = line[2:].strip()
            body_start = idx + 1
            break
        if line.strip():
            break
    preamble_lines = lines[body_start:]

    raw_sections: List[Tuple[str, List[str]]] = []
    cur_title: Optional[str] = None
    cur_lines: List[str] = []
    intro_lines: List[str] = []
    for line in preamble_lines:
        if line.startswith("## "):
            if cur_title is not None:
                raw_sections.append((cur_title, cur_lines))
            # Strip an explicit "1. "/"1、" prefix: the page renders its own
            # number chip from the section order, so the heading stays clean.
            cur_title = re.sub(r"^\d+[.、]\s*", "", line[3:].strip())
            cur_lines = []
        elif cur_title is None:
            intro_lines.append(line)
        else:
            cur_lines.append(line)
    if cur_title is not None:
        raw_sections.append((cur_title, cur_lines))

    intro_html = render_markdown("\n".join(intro_lines), id_prefix="doc-intro")
    sections: List[Dict[str, Any]] = []
    for idx, (sec_title, sec_lines) in enumerate(raw_sections, start=1):
        sid = "doc-sec-%d" % idx
        headings: List[Dict[str, str]] = []
        html_body = render_markdown("\n".join(sec_lines), id_prefix=sid, collect_headings=headings)
        sections.append(
            {
                "id": sid,
                "number": idx,
                "title": sec_title,
                "html": html_body,
                "plain": _plain(sec_title + " " + html_body),
                "subsections": headings,
            }
        )
    return {
        "title": title or str(values.get("brand") or "") + " 使用文档",
        "intro_html": intro_html,
        "intro_plain": _plain(intro_html),
        "sections": sections,
        "updated_at": int(updated_at) if updated_at else 0,
    }


__all__ = [
    "render_markdown",
    "substitute_placeholders",
    "build_guide",
]
