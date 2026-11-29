"""What kind of block a parsed block is, as far as scenes are concerned."""

from __future__ import annotations

from narratty.spec.markdown.directives import Directive
from narratty.spec.markdown.parse import Block, Code, Comment, Dropped, Heading, Image, Table, Text

SHELL_LANGS = ("bash", "sh", "shell")
VISUALS = "a table, image or mermaid block"


def kind(block: Block) -> str:
    """The name of ``block``'s kind in notes (``paragraph``, ``bash block``, …)."""
    if isinstance(block, Image):
        return "image"
    if isinstance(block, Heading):
        return "heading"
    if isinstance(block, Comment):
        return "comment"
    if isinstance(block, Dropped):
        return block.what
    if isinstance(block, Table):
        return "table"
    return "paragraph" if isinstance(block, Text) else f"{getattr(block, 'lang', '') or 'code'} block"


def is_item(block: Block | None) -> bool:
    """Whether ``block`` is a list item."""
    return isinstance(block, Text) and block.item


def is_shell(block: Block | None) -> bool:
    """Whether ``block`` holds commands (a console or shell block)."""
    return isinstance(block, Code) and (block.lang == "console" or block.lang in SHELL_LANGS)


def is_terminal(block: Code) -> bool:
    """Whether ``block`` is written on the terminal: commands, or a file (a block with a title)."""
    return is_shell(block) or bool(block.title)


def is_visual(block: Block | None) -> bool:
    """Whether a slide comment can show ``block``."""
    return isinstance(block, (Table, Image)) or (
        isinstance(block, Code) and (block.lang == "mermaid" or "show" in block.options)
    )


def takes_lead(block: Block) -> bool:
    """Whether ``block`` is shown and takes the paragraph right before it as its lead-in."""
    if isinstance(block, Comment):
        directive = Directive.parse(block)
        return directive is not None and directive.kind in ("run", "table", "slide")
    if isinstance(block, Code):
        return "hidden" not in block.options and (is_terminal(block) or is_visual(block))
    return isinstance(block, (Image, Table))
