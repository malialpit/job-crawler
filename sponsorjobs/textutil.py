"""Small text helpers shared by sources, filters and scoring."""

from __future__ import annotations

import html
import re
import unicodedata

from bs4 import BeautifulSoup

_WS = re.compile(r"[ \t ​]+")
_BLANK_LINES = re.compile(r"\n\s*\n\s*\n+")
_BLOCK_TAGS = ("p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul", "ol",
               "section", "article", "header", "footer", "table", "blockquote")


def squash(text: str | None) -> str:
    """Collapse runs of spaces; keep single newlines."""
    if not text:
        return ""
    lines = [_WS.sub(" ", line).strip() for line in text.replace("\r", "").split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^<>]*)?/?>")


def html_to_text(markup: str | None) -> str:
    """Readable plain text from an HTML fragment (which may be entity-escaped twice)."""
    text = _html_to_text_once(markup)
    # Some sites escape HTML inside HTML: the first pass leaves literal tags behind.
    if len(_TAG.findall(text)) >= 2:
        text = _html_to_text_once(text)
    return text


def _html_to_text_once(markup: str | None) -> str:
    if not markup:
        return ""
    text = markup
    # Greenhouse returns HTML with the tags themselves escaped (&lt;p&gt;).
    if "&lt;" in text and "<" not in text:
        text = html.unescape(text)
    if "<" not in text:
        return squash(html.unescape(text))
    soup = BeautifulSoup(text, "lxml")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        if tag.name == "li":
            tag.insert_before("- ")
        tag.insert_after("\n")
    return squash(html.unescape(soup.get_text()))


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def fold(text: str | None) -> str:
    """Lowercase and accent-free, for keyword matching."""
    return strip_accents(text or "").lower()
