"""Blocks of a Markdown doc to scenes: section selection, narration and actions.

:mod:`.sections` selects the blocks, :mod:`.builder` turns them into scenes (with
:mod:`.views` for slides and web pages and :mod:`.writer` for the pending narration),
:mod:`.directives` reads the options of ``narratty`` comments and attributes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from narratty.spec.markdown import ExpandedScene
from narratty.spec.markdown.actions import console_commands, write_file
from narratty.spec.markdown.builder import Builder
from narratty.spec.markdown.directives import COMMENT as _COMMENT
from narratty.spec.markdown.directives import yaml_value as _yaml_value
from narratty.spec.markdown.parse import Block
from narratty.spec.markdown.sections import select_sections
from narratty.spec.markdown.speech import breadcrumb_text, id_part
from narratty.spec.markdown.writer import Note
from narratty.spec.model import MarkdownEntry, MarkdownNarration

__all__ = [
    "_COMMENT",
    "Expansion",
    "Note",
    "_yaml_value",
    "breadcrumb_text",
    "build_scenes",
    "console_commands",
    "select_sections",
    "write_file",
]


@dataclass(frozen=True)
class Expansion:
    scenes: list[ExpandedScene]
    notes: list[Note]


def build_scenes(
    blocks: list[Block], entry: MarkdownEntry, path: Path, narration: MarkdownNarration
) -> Expansion:
    """The scenes of ``blocks`` for ``entry``, in the order of ``entry.sections``."""
    builder = Builder(entry.id_prefix or id_part(path.stem) or "doc", narration, entry)
    for start, end in select_sections(blocks, entry.sections):
        builder.add(blocks[start:end])
    builder.check_overrides(blocks)
    return Expansion(builder.scenes, sorted(builder.notes, key=lambda note: (str(note.file), note.line)))
