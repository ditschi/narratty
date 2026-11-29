"""Slides and browser views: shown while the text around them is spoken."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from narratty.spec.markdown.directives import (
    SLIDE_KEYS,
    TABLE_KEYS,
    BlockOptions,
    Directive,
    data_url,
    duration,
    is_int,
    is_sayable,
)
from narratty.spec.markdown.links import LinkError, resolve_link
from narratty.spec.markdown.parse import Block, Code, Image, Table, Text
from narratty.spec.markdown.sections import did_you_mean
from narratty.spec.markdown.source import fail
from narratty.spec.markdown.tables import SpokenTable, TableRow, table_data
from narratty.spec.markdown.writer import SceneWriter
from narratty.spec.model import SLIDE_IMAGE_TYPES

_FOCUS = re.compile(r"^[\w-]+$")


@dataclass(frozen=True)
class View:
    """A slide or web page shown while the text around it is spoken: its block, action and note."""

    block: Block
    action: dict[str, Any]
    what: str


class ViewBuilder(SceneWriter):
    """The comments and blocks that show slides or web pages."""

    def show_view(self, view: View) -> None:
        """A browser view or slide from the next paragraph on, until the next command or heading."""
        self.flush()  # the page appears with its paragraph, not with the narration before
        self.diagram = self.held = None
        self.pending_view(view)
        self.after = 1  # the paragraph it appears with is its own, not a lead-in

    def pending_view(self, view: View) -> None:
        """Show ``action`` with the text around it, up to the next block."""
        if self.image:  # a slide after a slide: the first one keeps its text
            self.flush_view()
        self.prose_before()
        self.overlays.append((None, view.action))
        self.unassigned.append((view.block, view.what))
        self.image = True
        self.after = len(self.spoken)

    # ── browser ──

    def browser_comment(self, directive: Directive) -> None:
        """Open a page from where the next paragraph starts: a URL, or one of its links."""
        value = directive.value() if directive.body else {}
        options = {"url": value} if isinstance(value, str) else value
        if not isinstance(options, dict):
            raise directive.error("expected a URL or a mapping")
        if "url" in options:
            self.show_view(
                View(directive.block, {"browser": options}, f"browser comment: opens {options['url']}")
            )
        else:
            self.link = (directive, options)

    def open_link(self, block: Block) -> None:
        """Apply the pending browser comment to ``block``, which must be a paragraph with a link."""
        assert self.link is not None
        directive, options = self.link
        self.link = None
        links = block.links if isinstance(block, Text) else ()
        choice = options.pop("link", None)
        if not links:
            raise directive.error("the next paragraph has no link")
        text, href = _pick_link(links, choice, directive)
        try:
            url = resolve_link(href, block.file)
        except LinkError as error:
            raise directive.error(str(error)) from error
        self.show_view(
            View(
                directive.block,
                {"browser": {"url": url, **options}},
                f"browser comment: opens {text!r} ({url})",
            )
        )

    # ── slides ──

    def slide_comment(self, directive: Directive) -> None:
        options = directive.options(SLIDE_KEYS)
        directive.check_hold(options)
        if "html" not in options:
            self.slide = (directive, options)
            return
        name = str(options.pop("html"))
        hold = options.pop("hold", None)
        slide = {**options, "html": directive.embed_html(name)}
        self.show_view(View(directive.block, {"slide": slide}, f"slide comment: shows {name}"))
        self.hold_slide(slide, hold)

    def take_slide(self) -> dict[str, Any] | None:
        """The pending slide comment's options, if any; its ``hold`` goes to ``keep``."""
        options = dict(self.slide[1]) if self.slide is not None else None
        self.slide = None
        self.keep = options.pop("hold", None) if options is not None else None
        return options

    def hold_slide(self, slide: dict[str, Any], hold: str | None) -> None:
        """Keep ``slide`` up for the text after it until the next block or heading (``hold``)."""
        self.held = (slide, hold) if hold else None
        self.keep = None

    def update_held(self, slide: dict[str, Any]) -> None:
        """The slide kept up changes (the next page of a table, another focus)."""
        if self.held is not None:
            self.held = (slide, self.held[1])

    def show_slide(self, view: View) -> None:
        """Show the slide of ``view`` like an image, kept up as its slide comment's ``hold`` says."""
        self.pending_view(view)
        self.hold_slide(view.action["slide"], self.keep)

    def show_image(self, block: Image) -> None:
        """Show the image as a slide while the text around it is spoken, up to the next block."""
        look = self.take_slide() or {}
        path = self.image_path(block)
        if path is None:
            return
        data = data_url(SLIDE_IMAGE_TYPES[path.suffix.lower()], path.read_bytes())
        look = _titled(look, block.alt if self.entry.image_titles else None)
        self.diagram = None
        self.show_slide(View(block, {"slide": {**look, "image": data}}, "image: shown as a slide"))

    def image_path(self, block: Image) -> Path | None:
        """The local image file to show; None (noted) when it is left out."""
        if not self.entry.images:
            self.note(block, None, "image: left out (images: false)")
            return None
        if "://" in block.src or block.src.startswith("data:"):
            self.note(block, None, "image: left out (not a local file)")
            return None
        path = block.file.parent / block.src.split("#")[0].split("?")[0]
        if path.suffix.lower() not in SLIDE_IMAGE_TYPES:
            self.note(block, None, f"image: left out ({path.suffix or 'no'} files are not shown)")
            return None
        if not path.is_file():
            raise fail(block.file, block.line, f"image not found: {block.src}")
        return path

    def show_diagram(self, block: Code) -> None:
        """A Mermaid diagram, shown like an image; the renderer draws it."""
        look = self.take_slide() or {}
        if not self.entry.images:
            self.note(block, None, "mermaid block: left out (images: false)")
            return
        self.diagram = {**look, "mermaid": block.content}
        self.show_slide(View(block, {"slide": self.diagram}, "mermaid block: shown as a slide"))

    def show_code(self, attrs: BlockOptions) -> None:
        """A code slide while the text around it is spoken, like an image; nothing is written."""
        block = attrs.block
        if extra := sorted(attrs.words - {"show"}):
            raise attrs.error(f"{extra[0]!r} does not apply to blocks marked show")
        look = self.take_slide() or {}
        code = block.content.rstrip("\n")
        if not code.strip():
            raise attrs.error("the block marked show is empty")
        look = _titled(look, block.title)
        slide = {**look, "code": code} | ({"lang": block.lang} if block.lang else {})
        self.diagram = None
        self.pending_view(View(block, {"slide": slide}, f"{block.lang or 'code'} block: shown as a slide"))

    def focus_comment(self, directive: Directive) -> None:
        """Start a new narrated scene that focuses another node in the last Mermaid diagram.

        Without text to close (narration: none) or a diagram on screen (images: false) the
        comment is left out, like the diagram.
        """
        block, body = directive.block, directive.body
        if not _FOCUS.match(body):
            raise directive.error(
                f"expected one Mermaid node or subgraph ID such as api or api-gateway, got {body!r}"
            )
        if not self.entry.images:
            self.note(block, None, "focus comment: left out (images: false)")
            return
        if self.diagram is None:
            raise directive.error(
                "no Mermaid diagram on screen; it reuses the last one in its section, "
                "up to the next table, image, browser view or command block"
            )
        if not self.spoken:
            if self.narration == "none":
                self.note(block, None, "focus comment: left out (narration: none)")
                return
            raise directive.error("put it after the text for the previous step")
        self.flush()
        self.update_held({**self.diagram, "focus": body})
        self.overlays.append((None, {"slide": {**self.diagram, "focus": body}}))
        self.unassigned.append((block, f"focus comment: highlights Mermaid target {body!r}"))
        self.image = True
        self.after = 0

    def pause(self, directive: Directive) -> None:
        """End the scene here; with a duration, a silent scene follows.

        While a table with pages is shown, the next page appears here instead.
        """
        block = directive.block
        ms = duration(directive.body, directive.origin) if directive.body else 0
        page = self.pages.pop(0) if self.pages else None
        self.flush(pages=False)
        if page is not None:
            self.update_held(page)
            if ms:
                self.emit(block, {"id": self.next_id(None), "actions": [{"slide": page}, {"hold": ms}]})
            self.pending_view(View(block, {"slide": page}, f"pause comment: table page {page['page']}"))
            return
        if not ms:
            self.note(block, None, "pause comment: the scene ends here")
            return
        scene_id = self.next_id(None)
        kept = [{"slide": self.held[0]}] if self.held is not None else []
        self.emit(block, {"id": scene_id, "actions": [*kept, {"hold": ms}]})
        self.note(block, scene_id, f"pause comment: {ms} ms of silence")

    # ── tables ──

    def table_comment(self, directive: Directive) -> None:
        options = directive.options(TABLE_KEYS)
        say = options.get("say")
        if say is not None and not is_sayable(say):
            raise directive.error("say must be text such as '{Name}: {Value}' or a list of row texts")
        if "pause" in options:
            options["pause"] = duration(options["pause"], directive.origin.part("pause"))
        directive.check_hold(options)
        self.table = (directive, options)
        self.lead = self.lead_in()

    def lead_in(self) -> tuple[Block, str] | None:
        """The paragraph right before a table comment, when it ends with a colon.

        It introduces the table, so it is spoken with the first row instead of before
        the slide.
        """
        paragraph = self.last_paragraph()
        if paragraph is None or not self.spoken:
            return None
        return (paragraph, self.spoken[-1]) if self.spoken[-1].endswith(":") else None

    def take_lead(self) -> tuple[Block, str] | None:
        """The table's lead-in paragraph, taken out of the narration before the table."""
        lead, self.lead = self.lead, None
        if lead is not None:
            self.spoken.pop()
            self.unassigned.pop()
        return lead

    def show_table(self, block: Table) -> None:
        """A slide of the table, with a slide or table comment; left out otherwise."""
        look = self.take_slide()
        if self.table is None and look is None:
            self.note(block, None, "table: not part of the video")
            return
        self.diagram = None
        if self.table is None:
            assert look is not None
            self.show_pages(block, look)
            return
        pending, self.table = self.table, None
        table = SpokenTable.of(block, pending, look or {})
        hold = pending[1].get("hold", self.keep)
        self.read_rows(table)
        self.hold_slide(table.slide, hold)

    def read_rows(self, table: SpokenTable) -> None:
        """A scene per row of ``table``, the lead-in paragraph spoken with the first one."""
        lead = self.take_lead()
        self.flush()
        if lead is not None:  # spoken with the first row
            self.spoken.append(lead[1])
            self.unassigned.append((lead[0], "paragraph: spoken with the table's first row"))
        for row in table.rows():
            self.read_row(table, row)

    def read_row(self, table: SpokenTable, row: TableRow) -> None:
        self.overlays.append((None, {"slide": table.row_slide(row)}))
        if row.text:
            self.spoken.append(row.text)
        self.unassigned.append(
            (row.source, f"table row {row.number}: " + ("spoken" if row.text else "empty"))
        )
        self.scene(table.draft(row, self.next_id(None)))

    def show_pages(self, block: Table, look: dict[str, Any]) -> None:
        """A table shown, not read: its first page now, the next ones at ``pause`` comments."""
        table = table_data(block)
        per_page = look.get("rows")
        count = -(-len(block.rows) // per_page) if isinstance(per_page, int) and per_page > 0 else 1
        if count == 1:
            self.show_slide(View(block, {"slide": {**look, "table": table}}, "table: shown as a slide"))
            return
        pages = [{**look, "table": table, "page": number} for number in range(1, count + 1)]
        self.show_slide(View(block, {"slide": pages[0]}, f"table: shown as a slide, page 1 of {count}"))
        self.pages, self.pages_block = pages[1:], block


def _pick_link(links: tuple[tuple[str, str], ...], choice: Any, directive: Directive) -> tuple[str, str]:
    """The ``(text, href)`` of the link a browser comment's ``link`` picks: first, number or text."""
    if choice is None:
        return links[0]
    if is_int(choice):
        if not 1 <= choice <= len(links):
            raise directive.error(f"the paragraph has {len(links)} link(s)")
        return links[choice - 1]
    named = [link for link in links if link[0].casefold() == str(choice).casefold()]
    if not named:
        raise directive.error(f"no link {choice!r}{did_you_mean(str(choice), [link[0] for link in links])}")
    return named[0]


def _titled(look: dict[str, Any], title: str | None) -> dict[str, Any]:
    """``look`` with ``title`` as its title, unless it has one already."""
    return look if not title or "title" in look else {"title": title, **look}
