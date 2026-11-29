"""The state of the scenes being built from a doc, and how pending narration becomes scenes."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from narratty.spec.markdown import EntryError, ExpandedScene
from narratty.spec.markdown.actions import CLEAR, IMAGE_HOLD_MS, SceneDraft
from narratty.spec.markdown.directives import Directive
from narratty.spec.markdown.kinds import is_item
from narratty.spec.markdown.parse import Block, Code, Text
from narratty.spec.markdown.prose import key_point
from narratty.spec.markdown.sections import did_you_mean
from narratty.spec.markdown.speech import breadcrumb_text
from narratty.spec.model import MarkdownEntry, MarkdownNarration

PROSE_MIN_WORDS = 15  # text before a block's lead-in shorter than this stays with the block
PROSE_SHORT_WORDS = 4  # a shorter text ("Since 0.8.") gets no key point; it is spoken with the next


@dataclass(frozen=True)
class Note:
    """What became of one part of the doc (for ``narratty plan --sources``)."""

    file: Path
    line: int
    scene: str | None
    what: str


class SceneWriter:
    """Pending narration, overlays and notes, turned into scenes."""

    def __init__(self, path: Path, narration: MarkdownNarration, entry: MarkdownEntry) -> None:
        self.prefix = entry.id_prefix or id_part(path.stem) or "doc"
        self.narration = narration
        self.entry = entry
        self.defaults = entry.defaults.model_dump(exclude_none=True)
        self.scenes: list[ExpandedScene] = []
        self.notes: list[Note] = []
        self.section = ""
        self.title = ""  # of the section, for prose slides
        self.count = 0
        self.spoken: list[str] = []
        self.unassigned: list[tuple[Block, str]] = []  # notes waiting for their scene's id
        self.overlays: list[tuple[int | None, dict[str, Any]]] = []  # (heading level, action)
        self.trail: dict[int, str] = {}  # breadcrumb: level → heading
        self.skip = False
        self.image = False  # an image or web page waits for its scene
        self.link: tuple[Directive, dict[str, Any]] | None = None  # a browser comment's options
        self.table: tuple[Directive, dict[str, Any]] | None = None  # a table comment's options
        self.slide: tuple[Directive, dict[str, Any]] | None = None  # a slide comment's options
        self.diagram: dict[str, Any] | None = None  # the last Mermaid slide, reusable by focus comments
        self.pages: list[dict[str, Any]] = []  # later pages of the table on screen
        self.pages_block: Block | None = None
        self.run: tuple[Directive, dict[str, Any]] | None = None  # a run comment's options
        self.keep: str | None = None  # the hold of the slide comment being applied
        self.held: tuple[dict[str, Any], str] | None = None  # a slide kept up, and until when
        self.waiting: SceneDraft | None = None  # the scene of a say: after block
        self.used: set[str] = set()
        self.level = 0  # of the last heading
        self.skip_rest: int | None = None  # a skip-rest comment leaves out blocks up to a heading this high
        self.lead: tuple[Block, str] | None = None  # a table's lead-in paragraph
        self.previous: Block | None = None  # the last block that is not a comment
        self.after = 0  # spoken texts before the text after a slide or say: after block

    # ── pending narration ──

    def last_paragraph(self) -> Block | None:
        """The block of the last pending note, when it is the paragraph right before this block."""
        paragraph = self.unassigned[-1][0] if self.unassigned else None
        return paragraph if isinstance(paragraph, Text) and paragraph is self.previous else None

    def take_block_lead(self) -> tuple[Block, str] | None:
        """The paragraph right before the next block, out of the text after a slide or ``say: after``.

        It introduces the next block when it ends with a colon or follows other text there.
        """
        if len(self.spoken) <= self.after:
            return None
        paragraph = self.last_paragraph()
        if paragraph is None:
            return None
        text = self.spoken[-1]
        if not (text.endswith(":") or len(self.spoken) - self.after > 1):
            return None
        self.spoken.pop()
        self.unassigned.pop()
        return paragraph, text

    def put_back(self, lead: tuple[Block, str] | None) -> None:
        """A lead-in taken by ``take_block_lead``, now the start of the next scene's narration."""
        if lead is not None:
            self.spoken.append(lead[1])
            self.unassigned.append((lead[0], "paragraph: spoken"))

    def flush_view(self) -> None:
        """End the slide or browser view on screen; the next block's lead-in stays for it."""
        lead = self.take_block_lead()
        self.flush()
        self.put_back(lead)

    def clear(self, block: Block, what: str) -> None:
        """Clear the screen when the next visible scene starts, with its heading overlays."""
        if CLEAR not in (action for _, action in self.overlays):
            self.overlays.append((None, CLEAR))
            self.unassigned.append((block, what))

    def spoken_sources(self) -> list[tuple[Block, str]] | None:
        """Each spoken text with the paragraph, list item or say comment it comes from (None: unclear)."""
        sources = [
            block
            for block, what in self.unassigned
            if what.startswith("paragraph: spoken") or what == "say comment: spoken"
        ]
        if len(sources) != len(self.spoken):
            return None
        return list(zip(sources, self.spoken, strict=True))

    def detach(self, count: int) -> tuple[list[str], list[tuple[Block, str]]]:
        """Keep the first ``count`` spoken texts and the notes up to the last of them; return the rest."""
        units = self.spoken_sources()
        assert units is not None and 0 < count <= len(units)
        cut = _index_of(self.unassigned, units[count - 1][0]) + 1
        rest = (self.spoken[count:], self.unassigned[cut:])
        self.spoken, self.unassigned = self.spoken[:count], self.unassigned[:cut]
        return rest

    # ── flushing ──

    def flush(self, *, pages: bool = True) -> None:
        """Narration after the last block of a section: a scene without actions.

        Table pages no ``pause`` comment brought up yet follow as silent scenes.
        """
        if self.needs_scene():
            self.flush_scene()
        if pages:
            self.flush_pages()

    def needs_scene(self) -> bool:
        """Whether pending narration or a view needs a scene (prose slides may make it scenes instead)."""
        if not (self.spoken or self.image):
            return False
        if self.image or self.held is not None:
            return True
        return not self.prose_scenes(len(self.spoken))

    def flush_scene(self) -> None:
        rest = self.prose_after_view()
        if self.held is not None and not self.image:  # the slide stays for this text
            self.overlays.append((None, {"slide": self.held[0]}))
        first = self.unassigned[0][0] if self.unassigned else None
        assert first is not None
        hold = [] if self.spoken else [{"hold": IMAGE_HOLD_MS}]
        self.scene(SceneDraft(first, self.next_id(None), hold))
        if rest is not None:
            self.spoken, self.unassigned = rest
            self.prose_scenes(len(self.spoken))

    def flush_pages(self) -> None:
        """Table pages no ``pause`` comment brought up, as silent scenes."""
        while self.pages:
            assert self.pages_block is not None
            page = self.pages.pop(0)
            scene_id = self.next_id(None)
            self.emit(
                self.pages_block, {"id": scene_id, "actions": [{"slide": page}, {"hold": IMAGE_HOLD_MS}]}
            )
            self.note(self.pages_block, scene_id, f"table: page {page['page']}, silent")

    # ── prose slides ──

    def prose_before(self) -> None:
        """With prose slides, the text before a block's or slide's lead-in gets slides of its own.

        Only when it takes a while: a short line such as "Since 0.6." stays with the block.
        A list right before the block is no lead-in: all of it gets its slide.
        """
        units = self.spoken_sources()
        if not (units and self.prose_slides()):
            return
        count = len(units) if is_item(units[-1][0]) else len(units) - 1
        if count and sum(len(text.split()) for _, text in units[:count]) >= PROSE_MIN_WORDS:
            self.prose_scenes(count)

    def prose_slides(self) -> bool:
        """Whether text spoken now gets prose slides: so set, and no view waits for it."""
        return self.entry.prose == "slides" and not self.image

    def prose_after_view(self) -> tuple[list[str], list[tuple[Block, str]]] | None:
        """With prose slides, the text after a view's first paragraph, taken out for prose slides."""
        if self.entry.prose != "slides" or not self.image:
            return None
        if len(self.spoken) - self.after < 2 or self.spoken_sources() is None:
            return None
        return self.detach(self.after + 1)

    def prose_scenes(self, count: int) -> bool:
        """With prose slides, a scene per paragraph or list item of the first ``count`` spoken texts.

        Paragraphs show the list of their key points, list items the list's items; the one
        spoken is marked. Returns False (and changes nothing) when it does not apply.
        """
        units = self.spoken_sources()
        if self.entry.prose != "slides" or not count:
            return False
        if units is None:
            return False
        used = units[:count]
        rest = self.detach(count)
        notes, overlays = list(self.unassigned), self.overlays
        carried: tuple[list[str], list[tuple[Block, str]]] = ([], [])  # short texts spoken with the next
        for (block, text), slide in zip(used, _prose_slides(used), strict=True):
            cut = _index_of(notes, block)
            before, what = notes[:cut], notes[cut][1]
            notes = notes[cut + 1 :]
            if slide is None:
                carried = (
                    [*carried[0], text],
                    [*carried[1], *before, (block, what + ", with the next text")],
                )
                continue
            self.spoken = [*carried[0], text]
            self.unassigned = [*carried[1], *before, (block, what + slide.note)]
            self.overlays = [*overlays, (None, {"slide": self.prose_slide(slide)})]
            carried, overlays = ([], []), []
            self.scene(SceneDraft(self.unassigned[0][0], self.next_id(None)))
        self.spoken, self.unassigned = rest[0], notes + rest[1]
        return True

    def prose_slide(self, slide: _ProseSlide) -> dict[str, Any]:
        """The prose slide of a spoken text, with the section's title."""
        points = {"points": list(slide.points)} | ({"current": slide.current} if slide.current else {})
        return {"title": self.title, **points} if self.title else points

    # ── scenes ──

    def scene(self, draft: SceneDraft) -> None:
        """A visible scene: takes the pending narration and overlays."""
        data: dict[str, Any] = {"id": draft.scene_id}
        if self.spoken:
            data["narration"] = " ".join(self.spoken)
        lead = [action for _, action in self.overlays]
        if crumb := self.breadcrumb():
            lead.insert(0, {"overlay": {"text": crumb, "style": "breadcrumb"}})
        data["actions"] = draft.actions
        data |= self.defaults | draft.extra
        for source, what in self.unassigned:
            self.note(source, draft.scene_id, what)
        self.spoken, self.unassigned, self.overlays, self.image = [], [], [], False
        self.emit(draft.block, data, lead)

    def emit(self, block: Block, data: dict[str, Any], lead: Sequence[dict[str, Any]] = ()) -> None:
        """Add a scene; ``lead`` are overlays shown before the block's own actions."""
        if isinstance(block, Code) and block.id in self.entry.overrides:
            data = self.override(block, data)
        data["actions"] = [*lead, *data.get("actions", [])]
        if not data["actions"]:
            data.pop("actions", None)
        self.scenes.append(ExpandedScene(data, block.file, block.line))

    def override(self, block: Code, data: dict[str, Any]) -> dict[str, Any]:
        """``data`` changed as the entry's ``overrides`` say for ``block``."""
        block_id = block.id
        assert block_id is not None
        if data["id"].endswith("-write") and data["id"] != f"{self.prefix}-{id_part(block_id)}":
            return data  # a file block's hidden write; the override applies to its visible scene
        self.used.add(block_id)
        change = self.entry.overrides[block_id]
        keys = change.model_dump(exclude_none=True, exclude={"before", "after"})
        before, after = _dumped(change.before), _dumped(change.after)
        return data | keys | {"actions": before + data.get("actions", []) + after}

    def breadcrumb(self) -> str:
        settings = self.entry.heading_overlays
        if settings is None or not settings.breadcrumb:
            return ""
        return (
            breadcrumb_text([self.trail[level] for level in sorted(self.trail)], settings)
            if self.trail
            else ""
        )

    def next_id(self, block: Code | None) -> str:
        if block is not None and block.id:
            return f"{self.prefix}-{id_part(block.id)}"
        self.count += 1
        section = "" if self.section == self.prefix else self.section  # no "install-install-1"
        return "-".join(part for part in (self.prefix, section, str(self.count)) if part)

    def note(self, block: Block, scene_id: str | None, what: str) -> None:
        self.notes.append(Note(block.file, block.line, scene_id, what))

    def check_overrides(self, blocks: list[Block]) -> None:
        ids = sorted({block.id for block in blocks if isinstance(block, Code) and block.id})
        for block_id in self.entry.overrides:
            if block_id not in self.used:
                where = "in the selected sections" if block_id in ids else "in the doc"
                raise EntryError(
                    ("overrides", block_id), f"no block {block_id!r} {where}{did_you_mean(block_id, ids)}"
                )


def id_part(text: str) -> str:
    """``text`` as part of a scene id: ASCII, lower case, ``-`` between words."""
    ascii_text = unicodedata.normalize("NFKD", text.replace("ß", "ss")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9_]+", "-", ascii_text.lower()).strip("-_")


def _index_of(notes: list[tuple[Block, str]], block: Block) -> int:
    """The position of the note on ``block`` among ``notes``."""
    return next(number for number, (source, _) in enumerate(notes) if source is block)


def _dumped(actions: Sequence[BaseModel]) -> list[dict[str, Any]]:
    """Override actions as scene actions."""
    return [
        action.model_dump(exclude_none=True, exclude_defaults=True) or _bare(action) for action in actions
    ]


def _bare(action: BaseModel) -> dict[str, Any]:
    """An action whose fields are all defaults (``enter``, ``diff``)."""
    return {next(iter(type(action).model_fields)): True}


# ── prose slides ──────────────────────────────────────────────────────────────


class _Role(Enum):
    """What a spoken text is on prose slides."""

    ITEM = "item"  # a list item
    LEAD = "lead"  # the lead-in of the list after it
    SHORT = "short"  # spoken with the next text
    POINT = "point"  # a paragraph, shown as a key point


@dataclass(frozen=True)
class _ProseSlide:
    """The slide of one spoken text: the points shown, the one marked (0: none) and the note."""

    points: list[str]
    current: int
    note: str


def _prose_slides(units: Sequence[tuple[Block, str]]) -> list[_ProseSlide | None]:
    """The slide of each spoken text (None: a short text, spoken with the next one)."""
    roles = _prose_roles(units)
    paragraphs, lists = _prose_content(units, roles)
    slides: list[_ProseSlide | None] = []
    point, item, group = 0, 0, -1
    for number, role in enumerate(roles):
        if role is _Role.ITEM:
            if roles[number - 1 : number] != [_Role.ITEM]:  # the first item of a list
                group, item = group + 1, 0
            item += 1
            slides.append(_ProseSlide(lists[group], item, ", shown on a list slide"))
        elif role is _Role.LEAD:  # introduces the list after it: its slide, nothing marked yet
            slides.append(_ProseSlide(lists[group + 1], 0, ", introduces the list slide"))
        elif role is _Role.POINT:
            point += 1
            slides.append(_ProseSlide(paragraphs, point, f", key point: {paragraphs[point - 1]}"))
        else:
            slides.append(None)
    return slides


def _prose_roles(units: Sequence[tuple[Block, str]]) -> list[_Role]:
    """What each spoken text is on prose slides: a list ``item``, the ``lead`` of a list, a
    ``short`` text spoken with the next one, or a key ``point``."""
    roles: list[_Role] = []
    for number, (block, text) in enumerate(units):
        following = units[number + 1][0] if number + 1 < len(units) else None
        if is_item(block):
            roles.append(_Role.ITEM)
        elif is_item(following) and text.endswith(":"):
            roles.append(_Role.LEAD)
        elif following is not None and len(text.split()) < PROSE_SHORT_WORDS:
            roles.append(_Role.SHORT)
        else:
            roles.append(_Role.POINT)
    return roles


def _prose_content(
    units: Sequence[tuple[Block, str]], roles: list[_Role]
) -> tuple[list[str], list[list[str]]]:
    """The key points of the paragraphs among ``units``, and each run of list items as written."""
    paragraphs: list[str] = []
    lists: list[list[str]] = []
    for number, (block, text) in enumerate(units):
        if roles[number] is _Role.POINT:
            paragraphs.append(key_point(_source(block) or text))
        elif roles[number] is _Role.ITEM:
            if roles[number - 1 : number] != [_Role.ITEM]:
                lists.append([])
            lists[-1].append(_source(block) or text)
    return paragraphs, lists


def _source(block: Block) -> str:
    """The inline Markdown of a paragraph or list item ("" for a say comment)."""
    return (block.source or block.text) if isinstance(block, Text) else ""
