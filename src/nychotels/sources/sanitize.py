"""Deterministic HTML -> text. Pure; no I/O.

`html_to_text` is what a snapshot's text is (the extractor reads it and quotes are checked
against it). It drops script/style/nav/hidden content and comments, and keeps the title,
meta description, headings (`# `), list items (`- `) and table rows (cells joined by ` | `).
The body is never altered by links. After it comes a `# Links` section, one line per
unique absolute http(s) target in document order (`- link text <https://url>`, or just
`- <https://url>` when the text is empty or already the URL), so a quote can carry the
hotel's own URL (architecture §6). Same input, same output.

Prompt-injection heuristics live in `sources/injection.py`.

Limitation: no JavaScript is run, so content rendered client-side is not seen.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

# Dropped with all their content.
_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "nav",
        "svg",
        "iframe",
        "object",
        "canvas",
        "head",
        "select",
        "button",
    }
)
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "header",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "thead",
        "tfoot",
        "ul",
        "br",
        "hr",
    }
)
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# start tag -> (open tags it implicitly closes, container tags that stop the search)
_IMPLIED_END: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "li": (frozenset({"li"}), frozenset({"ul", "ol"})),
    "dt": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "dd": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "tr": (frozenset({"tr"}), frozenset({"table", "thead", "tbody", "tfoot"})),
    "td": (frozenset({"td", "th"}), frozenset({"tr", "table"})),
    "th": (frozenset({"td", "th"}), frozenset({"tr", "table"})),
    "p": (frozenset({"p"}), frozenset({"div", "section", "article", "td", "li", "body"})),
}
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d])|opacity\s*:\s*0(?![.\d])",
    re.IGNORECASE,
)


def _link_target(href: str | None) -> str | None:
    """The href when it is an absolute http(s) URL that fits in one `<...>` token."""
    url = (href or "").strip()
    if not url or any(c.isspace() or c in "<>" for c in url):
        return None
    parts = urlsplit(url)
    return url if parts.scheme.lower() in ("http", "https") and parts.netloc else None


def _same_url(text: str, url: str) -> bool:
    """Link text that already shows the URL (ignoring scheme, `www.`, case, trailing `/`)."""

    def norm(x: str) -> str:
        x = "".join(x.split()).lower()
        x = re.sub(r"^https?://", "", x)
        return x.removeprefix("www.").rstrip("/")

    return norm(text) == norm(url)


def _is_hidden(tag: str, attrs: dict[str, str | None]) -> bool:
    if "hidden" in attrs or (attrs.get("aria-hidden") or "").lower() == "true":
        return True
    if tag == "input" and (attrs.get("type") or "").lower() == "hidden":
        return True
    return bool(_HIDDEN_STYLE.search(attrs.get("style") or ""))


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self._line: list[str] = []
        self._stack: list[tuple[str, bool]] = []  # (tag, suppresses text)
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self.title: list[str] = []
        self.description: str | None = None
        self._in_title = False
        self._anchor: tuple[str, list[str]] | None = None  # open link: target, its text
        self.links: dict[str, str] = {}  # target -> link text, first occurrence, in order

    @property
    def _suppressed(self) -> bool:
        return any(s for _, s in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "meta":
            if (a.get("name") or "").lower() == "description" and self.description is None:
                self.description = " ".join((a.get("content") or "").split()) or None
            return
        if tag == "title":
            self._in_title = True
        if tag in _VOID_TAGS:
            if tag in _BLOCK_TAGS:
                self._break()
            return
        self._close_implied(tag)
        hidden = tag in _SKIP_TAGS or _is_hidden(tag, a)
        self._stack.append((tag, hidden))
        if self._suppressed:
            return
        if tag == "a":
            self._finish_anchor()
            target = _link_target(a.get("href"))
            if target is not None:
                self._anchor = (target, [])
        if tag in _BLOCK_TAGS or tag in _HEADINGS or tag in ("li", "tr"):
            self._break()
        if tag in _HEADINGS:
            self._line.append("#")
        elif tag == "li":
            self._line.append("-")
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []

    def _close_implied(self, tag: str) -> None:
        """An unclosed <li>/<p>/<tr>/<td>/... ends where its next sibling starts (as in
        browsers), so an unclosed hidden item cannot hide the rest of the page."""
        siblings = _IMPLIED_END.get(tag)
        if siblings is None:
            return
        names, boundary = siblings
        for open_tag, _ in reversed(self._stack):
            if open_tag in boundary:
                return
            if open_tag in names:
                self.handle_endtag(open_tag)
                return

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if not any(t == tag for t, _ in self._stack):
            return  # stray end tag
        was_suppressed = self._suppressed
        while self._stack:
            t, _ = self._stack.pop()
            if t == "a":
                self._finish_anchor()
            if t == tag:
                break
            if not was_suppressed:
                self._ended(t)  # closed implicitly, e.g. <td> by </table>
        if was_suppressed and self._suppressed:
            return
        self._ended(tag)

    def _finish_anchor(self) -> None:
        """Close the open link: remember its target (and text) for the `# Links` section."""
        if self._anchor is None:
            return
        url, words = self._anchor
        self._anchor = None
        if url not in self.links:
            label = " ".join(" ".join(words).split())
            self.links[url] = "" if _same_url(label, url) else label

    def _ended(self, tag: str) -> None:
        if tag in ("td", "th"):
            self._flush_cell()
        elif tag == "tr":
            self._flush_cell()
            if self._row is not None:
                cells = [c for c in self._row if c]
                if cells:
                    self.lines.append(" | ".join(cells))
                self._row = None
        elif tag in _BLOCK_TAGS or tag in _HEADINGS or tag == "li":
            self._break()

    def _flush_cell(self) -> None:
        self._finish_anchor()
        if self._cell is not None and self._row is not None:
            self._row.append(" ".join(" ".join(self._cell).split()))
        self._cell = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title.append(data)
            return
        if self._suppressed:
            return
        if self._anchor is not None:
            self._anchor[1].append(data)
        if self._cell is not None:
            self._cell.append(data)
        else:
            self._line.append(data)

    def _break(self) -> None:
        self._finish_anchor()
        text = " ".join(" ".join(self._line).split())
        if text and text not in ("#", "-"):
            self.lines.append(text)
        self._line = []

    def finish(self) -> list[str]:
        self.close()
        self._break()
        return self.lines


def html_to_text(html: str) -> str:
    """Readable text of an HTML page: title and meta description, the body, then `# Links`."""
    p = _TextExtractor()
    p.feed(html)
    body = p.finish()
    out: list[str] = []
    title = " ".join(" ".join(p.title).split())
    if title:
        out.append(f"Title: {title}")
    if p.description:
        out.append(f"Description: {p.description}")
    out.extend(body)
    if p.links:
        out.append("# Links")
        out.extend(
            f"- {label} <{url}>" if label else f"- <{url}>" for url, label in p.links.items()
        )
    return "\n".join(out)
