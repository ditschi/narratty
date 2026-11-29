"""Text derived from a doc: how paragraphs are spoken, breadcrumbs and scene ids."""

from __future__ import annotations

import re
import unicodedata

from narratty.spec.markdown.parse import SENTENCE_END, Text
from narratty.spec.model import HeadingOverlays, MarkdownEntry

SAID_TYPES = ("warning", "caution", "danger", "important")
"""Admonition and alert types whose type is spoken by default."""


def spoken_text(block: Text, entry: MarkdownEntry) -> str:
    """How a paragraph is spoken: footnotes inline (if so set), an admonition's type first."""
    text = block.text
    if entry.footnotes == "inline":
        for at, note in reversed(block.footnotes):
            if note:
                text = f"{text[:at]} {sentence(note)}{text[at:]}".strip()
    if block.callout is not None:
        text = callout_text(*block.callout, text, entry.admonitions)
    return text


def callout_text(kind: str, title: str | None, body: str, templates: dict[str, str] | bool) -> str:
    """``body`` with the start ``templates`` (or the default) gives admonitions of ``kind``."""
    name = kind.capitalize()
    if templates is False:
        return body
    template = templates.get(kind) if isinstance(templates, dict) else None
    if template is not None:
        text = template.format(type=name, title=title or name, body=body)
    elif kind not in SAID_TYPES:
        return body
    elif title and title.casefold() != kind:
        text = f"{name}: {sentence(title)} {body}"
    else:
        text = f"{name}: {body}"
    text = " ".join(text.split())
    return text if body else sentence(text.rstrip(":"))


def sentence(text: str) -> str:
    """``text`` ending with a full stop unless it ends a sentence already."""
    text = text.strip()
    return text if text.endswith(SENTENCE_END) else f"{text}."


def breadcrumb_text(parts: list[str], settings: HeadingOverlays) -> str:
    """``parts`` joined; when too long, middle parts become ``…``, then the last is cut."""
    shown = list(parts)
    for index in range(1, len(parts) - 1):
        if len(settings.separator.join(shown)) <= settings.max_length:
            break
        shown[index] = "…"
    shown = [part for number, part in enumerate(shown) if part != "…" or shown[number - 1 : number] != ["…"]]
    text = settings.separator.join(shown)
    if len(text) > settings.max_length:
        text = text[: settings.max_length - 1].rstrip() + "…"
    return text


def id_part(text: str) -> str:
    """``text`` as part of a scene id: ASCII, lower case, ``-`` between words."""
    ascii_text = unicodedata.normalize("NFKD", text.replace("ß", "ss")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9_]+", "-", ascii_text.lower()).strip("-_")
