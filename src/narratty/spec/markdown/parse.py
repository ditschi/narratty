"""Markdown text to a flat list of headings, spoken text, code blocks and comments.

markdown-it-py with the ``admon`` plugin reads the text the way mkdocs does for what
matters here. What is left out of the video (collapsed blocks, raw HTML) is dropped in
this pass; what to do with the rest is decided in :mod:`.scenes`.
"""

from __future__ import annotations

import re
import shlex
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from mdit_py_plugins.admon import admon_plugin
from mdit_py_plugins.footnote import footnote_plugin

from narratty.spec.markdown.source import Line


@dataclass(frozen=True)
class Block:
    """Where a block starts (1-based)."""

    file: Path
    line: int


@dataclass(frozen=True)
class Heading(Block):
    level: int
    title: str
    slug: str
    """The id mkdocs gives the heading (attr_list id, else the TOC slug)."""


@dataclass(frozen=True)
class Text(Block):
    """A paragraph, list item or quote, as plain text."""

    text: str
    links: tuple[tuple[str, str], ...] = ()
    """``(text, href)`` of each link, in order."""
    callout: tuple[str, str | None] | None = None
    """``(type, title)`` of the admonition or alert this paragraph opens; title None: none given."""
    footnotes: tuple[tuple[int, str], ...] = ()
    """``(position, text)`` of each footnote referred to: where its sentence ends in ``text``."""
    item: bool = False
    """A list item (each of its paragraphs is one)."""
    source: str = ""
    """The inline Markdown, for key points on slides."""


@dataclass(frozen=True)
class Code(Block):
    lang: str
    content: str
    id: str | None = None
    title: str | None = None
    options: tuple[str, ...] = ()
    """Space-separated words of the ``narratty="…"`` attribute; ``key='a b'`` is one word."""


@dataclass(frozen=True)
class Comment(Block):
    """The inside of an HTML comment (``<!-- … -->``)."""

    text: str


@dataclass(frozen=True)
class Image(Block):
    """An image that stands alone in its paragraph."""

    src: str
    alt: str


@dataclass(frozen=True)
class Table(Block):
    """A table: its cells as plain text (spoken) and as inline Markdown (shown)."""

    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    row_lines: tuple[int, ...]
    header_source: tuple[str, ...]
    rows_source: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Dropped(Block):
    """Something left out of the video, kept so ``plan --sources`` can say why."""

    what: str
    why: str = "not part of the video"


_HEADING_ATTRS = re.compile(r"\s*\{:?\s*(?P<attrs>[^}]*)\}\s*$")
_ATTR = re.compile(r"#(?P<id>[\w-]+)|\.[\w-]+|(?P<key>[\w-]+)=(?P<value>\"[^\"]*\"|'[^']*'|[^\s}]+)")
_ALERT = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", re.IGNORECASE)
_TASK = re.compile(r"^\[[ xX]\]\s+")
_FOOTNOTE_REF = re.compile(r"\s*\ue000([^\ue001]*)\ue001")
_SENTENCE_END = re.compile(r"[.!?…:;](?=\s|$)")
_TITLE = re.compile(r'"(?P<title>[^"]*)"')
FOOTNOTE = "footnote definition"
_INLINE_HILITE = re.compile(r"^#!\w+\s+")
SENTENCE_END = (".", "!", "?", ":", ";", "…")
_COMMENT = re.compile(r"^\s*<!--(?P<text>.*?)-->\s*$", re.DOTALL)
_DETAILS_OPEN = re.compile(r"<details\b", re.IGNORECASE)
_DETAILS_CLOSE = re.compile(r"</details\s*>", re.IGNORECASE)
_DROPPED = {"code_block": "indented code block"}


@dataclass(frozen=True)
class _Where:
    """What a paragraph is in: a list item, a quote (its first paragraph), an admonition."""

    item: bool = False
    quote: bool = False
    callout: tuple[str, str | None] | None = None
    """``(type, title)`` of the admonition this is the first block of."""

    def spoken(self, inline: SyntaxTreeNode) -> tuple[str, tuple[str, str | None] | None]:
        """The words of a paragraph (footnotes marked) and the callout it opens."""
        text = _plain(inline, refs=True)
        if self.item:
            text = _TASK.sub("", text)  # a task list item: "[ ] " or "[x] "
        if self.quote and (alert := _ALERT.match(text)):
            return text[alert.end() :], (alert[1].lower(), None)
        return text, self.callout

    def finished(self, text: str) -> str:
        """``text`` ending a sentence, as a list item is said."""
        if self.item and _unfinished(text):
            return text + "."
        return text

    def source(self, inline: SyntaxTreeNode) -> str:
        """The inline Markdown of a paragraph, without a task list marker."""
        return _TASK.sub("", inline.content) if self.item else inline.content


_TOP = _Where()


def _unfinished(text: str) -> bool:
    return bool(text) and not text.endswith(SENTENCE_END)


def parse_blocks(lines: list[Line]) -> list[Block]:
    """The blocks of ``lines`` in reading order."""
    parser = MarkdownIt("commonmark").enable("table").use(admon_plugin).use(footnote_plugin)
    tree = SyntaxTreeNode(parser.parse("\n".join(line.text for line in lines) + "\n"))
    walker = _Walker(lines)
    walker.footnotes = _footnotes(tree)
    walker.walk(tree.children)
    return walker.blocks


def _footnotes(tree: SyntaxTreeNode) -> dict[str, str]:
    """Each footnote's text by label (the plugin moves the definitions to the end)."""
    found = {}
    for block in (node for node in tree.children if node.type == "footnote_block"):
        for note in block.children:
            parts = [_plain(child.children[0]) for child in note.children if child.type == "paragraph"]
            found[str(note.meta.get("label", ""))] = " ".join(part for part in parts if part)
    return found


class _Walker:
    def __init__(self, lines: list[Line]) -> None:
        self.lines = lines
        self.blocks: list[Block] = []
        self.slugs: set[str] = set()
        self.footnotes: dict[str, str] = {}

    def at(self, node: SyntaxTreeNode) -> tuple[Path, int]:
        line = self.lines[min(node.map[0], len(self.lines) - 1)] if node.map else self.lines[-1]
        return line.file, line.number

    def walk(self, nodes: list[SyntaxTreeNode], where: _Where = _TOP) -> None:
        details = 0  # open <details> blocks: left out with everything inside
        for node in nodes:
            if where.callout is not None and node.type != "paragraph":
                # The admonition starts with a block: its type is said on its own.
                self.blocks.append(Text(*self.at(node), "", callout=where.callout))
            if node.type == "html_block":
                details = self.html(node, details)
            elif details:
                continue
            elif node.type == "paragraph":
                self.text(node, where)
                where = replace(where, quote=False)  # only a quote's first paragraph carries an alert
            else:
                self.block(node)
            where = replace(where, callout=None)

    def block(self, node: SyntaxTreeNode) -> None:
        handler = _BLOCKS.get(node.type)
        if handler is not None:
            handler(self, node)
        elif node.type in _DROPPED:
            self.blocks.append(Dropped(*self.at(node), _DROPPED[node.type]))

    def list_items(self, node: SyntaxTreeNode) -> None:
        for list_item in node.children:
            self.walk(list_item.children, _Where(item=True))

    def quote(self, node: SyntaxTreeNode) -> None:
        self.walk(node.children, _Where(quote=True))

    def fence(self, node: SyntaxTreeNode) -> None:
        self.blocks.append(self.code(node))

    def table_block(self, node: SyntaxTreeNode) -> None:
        self.blocks.append(self.table(node))

    def admonition(self, node: SyntaxTreeNode) -> None:
        if node.markup == "???":  # collapsed: left out with everything inside
            self.blocks.append(Dropped(*self.at(node), "collapsed admonition"))
            return
        title = _TITLE.search(node.info)
        kind = str(node.meta.get("tag", "")).lower()
        self.walk(
            [child for child in node.children if child.type != "admonition_title"],
            _Where(callout=(kind, title["title"] or None if title else None)),
        )

    def footnote_definitions(self, node: SyntaxTreeNode) -> None:
        for note in node.children:
            where = next((self.at(child) for child in note.children if child.map), self.at(note))
            self.blocks.append(Dropped(*where, FOOTNOTE))

    def html(self, node: SyntaxTreeNode, details: int) -> int:
        """Record a comment; return the number of ``<details>`` open after ``node``."""
        opened = len(_DETAILS_OPEN.findall(node.content)) - len(_DETAILS_CLOSE.findall(node.content))
        if details == 0 and (comment := _COMMENT.match(node.content)):
            self.blocks.append(Comment(*self.at(node), comment["text"]))
        elif details == 0:
            self.blocks.append(Dropped(*self.at(node), "<details> block" if opened > 0 else "raw HTML"))
        return max(0, details + opened)

    def heading(self, node: SyntaxTreeNode) -> None:
        title = _plain(node.children[0]) if node.children else ""
        anchor = None
        if match := _HEADING_ATTRS.search(title):
            anchor = next((m["id"] for m in _ATTR.finditer(match["attrs"]) if m["id"]), None)
            title = title[: match.start()].strip()
        slug = _unique(anchor or slugify(title), self.slugs)
        self.blocks.append(Heading(*self.at(node), int(node.tag[1]), title, slug))

    def text(self, node: SyntaxTreeNode, where: _Where) -> None:
        if node.children:
            self.paragraph(node, node.children[0], where)
        elif where.callout is not None:
            self.blocks.append(Text(*self.at(node), "", callout=where.callout, item=where.item))

    def paragraph(self, node: SyntaxTreeNode, inline: SyntaxTreeNode, where: _Where) -> None:
        if (image := _only_image(inline)) is not None:
            self.blocks.append(Image(*self.at(node), str(image.attrs.get("src", "")), _plain(image)))
            return
        for _ in _images(inline):
            self.blocks.append(Dropped(*self.at(node), "image", "left out (inline image)"))
        text, callout = where.spoken(inline)
        text, refs = _footnote_refs(text)
        if callout is None and _blank_or_attrs(text):  # empty, an image, `{ .annotate }`
            return
        text = where.finished(text)
        notes = tuple((_sentence_end(text, at), self.footnotes.get(label, "")) for at, label in refs)
        links = tuple(_links(inline))
        self.blocks.append(
            Text(*self.at(node), text, links, callout, notes, where.item, where.source(inline))
        )

    def code(self, node: SyntaxTreeNode) -> Code:
        lang, attrs = parse_info(node.info)
        return Code(
            *self.at(node),
            lang=lang,
            content=node.content,
            id=attrs.get("#"),
            title=attrs.get("title"),
            options=block_options(attrs.get("narratty", "")),
        )

    def table(self, node: SyntaxTreeNode) -> Table:
        def cells(row: SyntaxTreeNode) -> tuple[str, ...]:
            return tuple(_plain(cell.children[0]) if cell.children else "" for cell in row.children)

        def sources(row: SyntaxTreeNode) -> tuple[str, ...]:
            return tuple(cell.children[0].content if cell.children else "" for cell in row.children)

        parts = {part.type: part for part in node.children}
        head = parts["thead"].children if "thead" in parts else []
        body = parts["tbody"].children if "tbody" in parts else []
        return Table(
            *self.at(node),
            header=cells(head[0]) if head else (),
            rows=tuple(cells(row) for row in body),
            row_lines=tuple(self.at(row)[1] for row in body),
            header_source=sources(head[0]) if head else (),
            rows_source=tuple(sources(row) for row in body),
        )


_BLOCKS: dict[str, Callable[[_Walker, SyntaxTreeNode], None]] = {
    "heading": _Walker.heading,
    "bullet_list": _Walker.list_items,
    "ordered_list": _Walker.list_items,
    "blockquote": _Walker.quote,
    "admonition": _Walker.admonition,
    "fence": _Walker.fence,
    "table": _Walker.table_block,
    "footnote_block": _Walker.footnote_definitions,
}


def parse_info(info: str) -> tuple[str, dict[str, str]]:
    """Language and attributes of a fence line; ``#`` holds the id.

    Takes ``lang {#id key="value"}`` and the brace-less ``lang key="value"``.
    """
    lang, _, rest = info.strip().partition(" ")
    if lang.startswith("{"):
        lang, rest = "", info.strip()
    attrs: dict[str, str] = {}
    for match in _ATTR.finditer(rest):
        if match["id"]:
            attrs["#"] = match["id"]
        elif match["key"]:
            value = match["value"]
            attrs[match["key"]] = value[1:-1] if value[:1] in "\"'" else value
    return lang.lower(), attrs


def block_options(text: str) -> tuple[str, ...]:
    """The words of a ``narratty="…"`` attribute, quotes as in the shell (``run='a b'``)."""
    try:
        return tuple(shlex.split(text))
    except ValueError:  # an unbalanced quote: the words as they are, reported as unknown
        return tuple(text.split())


def _only_image(inline: SyntaxTreeNode) -> SyntaxTreeNode | None:
    """The image when it is all there is in the paragraph (an attr_list may follow)."""
    by_type: dict[str, list[SyntaxTreeNode]] = {}
    for child in inline.children:
        by_type.setdefault(child.type, []).append(child)
    images = by_type.pop("image", [])
    texts = by_type.pop("text", [])
    by_type.pop("softbreak", None)
    if len(images) != 1 or by_type:  # anything else: more than an image
        return None
    rest = "".join(text.content for text in texts).strip()
    return images[0] if _blank_or_attrs(rest) else None


def _blank_or_attrs(text: str) -> bool:
    """Nothing to say: no text, or only an attr_list (``{ .annotate }``)."""
    return not text or _HEADING_ATTRS.fullmatch(text) is not None


def _images(node: SyntaxTreeNode) -> list[SyntaxTreeNode]:
    """Images anywhere in inline Markdown, also inside links (badges)."""
    found: list[SyntaxTreeNode] = []
    for child in node.children:
        if child.type == "image":
            found.append(child)
        elif child.children:
            found += _images(child)
    return found


def _footnote_refs(text: str) -> tuple[str, list[tuple[int, str]]]:
    """``text`` without its footnote markers, and where each was, with its label."""
    refs: list[tuple[int, str]] = []
    parts: list[str] = []
    length = 0
    last = 0
    for match in _FOOTNOTE_REF.finditer(text):
        parts.append(text[last : match.start()])
        length += match.start() - last
        refs.append((length, match[1]))
        last = match.end()
    parts.append(text[last:])
    clean = "".join(parts)
    lead = len(clean) - len(clean.lstrip())
    return clean.strip(), [(max(at - lead, 0), label) for at, label in refs]


def _sentence_end(text: str, at: int) -> int:
    """Where the sentence that goes on at ``at`` ends in ``text`` (at ``at``, if it just ended)."""
    if text[:at].rstrip().endswith(SENTENCE_END):
        return len(text[:at].rstrip())
    match = _SENTENCE_END.search(text, at)
    return match.end() if match else len(text)


def _links(node: SyntaxTreeNode) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for child in node.children:
        if child.type == "link":
            found.append((_plain(child), str(child.attrs.get("href", ""))))
        elif child.children:
            found += _links(child)
    return found


def _plain(node: SyntaxTreeNode, *, refs: bool = False) -> str:
    """Inline Markdown as the words a reader sees; images and raw HTML are dropped.

    Footnote references are dropped too, or with ``refs`` marked for :func:`_footnote_refs`.
    """
    parts: list[str] = []
    for child in node.children:
        if child.type == "text":
            parts.append(child.content)
        elif child.type == "code_inline":
            parts.append(_INLINE_HILITE.sub("", child.content))
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type == "footnote_ref":
            parts.append(f"\ue000{child.meta.get('label', '')}\ue001" if refs else "")
        elif child.type not in ("image", "html_inline", "footnote_anchor"):
            parts.append(_plain(child, refs=refs))
    return " ".join("".join(parts).split())


def slugify(title: str) -> str:
    """The TOC slug of ``title``: ``pymdownx.slugs.slugify(case="lower")``."""
    slug = re.sub(r"</?[^>]*>", "", unicodedata.normalize("NFC", title)).strip().lower()
    return re.sub(r"[^\w\- ]", "", slug).replace(" ", "-")


def _unique(slug: str, seen: set[str]) -> str:
    """Python-Markdown's TOC: a repeated id gets ``_1``, ``_2``, …"""
    while slug in seen or not slug:
        match = re.match(r"^(.*)_([0-9]+)$", slug)
        slug = f"{match[1]}_{int(match[2]) + 1}" if match else f"{slug}_1"
    seen.add(slug)
    return slug
