"""Conversion des emails HTML en texte lisible (bibliothèque standard uniquement)."""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser

BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table",
         "ul", "ol", "blockquote", "section", "article", "header", "footer", "hr"}
SKIP = {"style", "script", "head", "title", "noscript"}
LOOKS_HTML = re.compile(r"<(html|body|div|p|br|span|font|table|a)\b[^>]*>", re.IGNORECASE)


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.href: str | None = None
        self.link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self.skip += 1
        elif tag in BLOCK:
            self.out.append("\n")
            if tag == "li":
                self.out.append("- ")
        elif tag == "a":
            self.href = dict(attrs).get("href") or None
            self.link_text = []

    def handle_endtag(self, tag):
        if tag in SKIP:
            self.skip = max(self.skip - 1, 0)
        elif tag in ("p", "div", "tr", "table", "h1", "h2", "h3", "blockquote", "ul", "ol", "li"):
            self.out.append("\n")
        elif tag == "a" and self.href:
            text = "".join(self.link_text).strip()
            href = self.href
            # le lien est utile (formulaires…) : on le garde s'il n'est pas déjà le texte affiché
            if href.startswith(("http://", "https://")) and href not in text:
                self.out.append(f" ({href})")
            self.href = None

    def handle_data(self, data):
        if self.skip:
            return
        self.out.append(data)
        if self.href is not None:
            self.link_text.append(data)


def html_to_text(html: str) -> str:
    parser = _Extractor()
    try:
        parser.feed(html)
        parser.close()
        text = "".join(parser.out)
    except Exception:  # HTML très abîmé : on retire simplement les balises
        text = unescape(re.sub(r"<[^>]+>", " ", html))
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)          # espaces multiples
    text = re.sub(r" *\n *", "\n", text)                # espaces autour des retours à la ligne
    text = re.sub(r"\n{3,}", "\n\n", text)              # au plus une ligne vide
    return text.strip()


def readable(text: str) -> str:
    """Rend lisible un corps d'email déjà enregistré (convertit s'il s'agit de HTML)."""
    return html_to_text(text) if text and LOOKS_HTML.search(text) else text
