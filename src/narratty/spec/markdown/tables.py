"""Tables read row by row, as a ``table`` comment asks."""

# aihealth: disable=primitive_obsession -- table cells, headers and say templates are plain text of the doc

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from narratty.spec.markdown.actions import IMAGE_HOLD_MS, SceneDraft
from narratty.spec.markdown.directives import LOOK_KEYS, Directive
from narratty.spec.markdown.parse import SENTENCE_END, Block, Table
from narratty.spec.markdown.sections import did_you_mean

_FIELD = re.compile(r"\{([^{}]+)\}")


def table_data(block: Table) -> dict[str, Any]:
    """The header and rows of a table slide, as written."""
    return {"header": list(block.header_source), "rows": [list(row) for row in block.rows_source]}


@dataclass(frozen=True)
class TableRow:
    """One row of a table read out: where it is, its number (from 1) and what is spoken."""

    source: Block
    number: int
    text: str


@dataclass(frozen=True)
class SpokenTable:
    """A table read row by row, each row a scene with the row highlighted on the slide."""

    block: Table
    look: dict[str, Any]
    table: dict[str, Any]
    phrases: str | list[str] | None
    pause: int | None

    @classmethod
    def of(cls, block: Table, pending: tuple[Directive, dict[str, Any]], look: dict[str, Any]) -> SpokenTable:
        """The table ``block`` read as its table comment's options ask, checked."""
        comment, options = pending
        if not block.rows:
            raise comment.error("the table has no rows")
        phrases = options.get("say")
        if isinstance(phrases, list) and len(phrases) != len(block.rows):
            raise comment.error(f"say has {len(phrases)} phrase(s) for {len(block.rows)} row(s)")
        look = {key: options[key] for key in LOOK_KEYS if key in options} | look
        if isinstance(phrases, str):
            check_fields(phrases, block.header, comment)
        return cls(block, look, table_data(block), phrases, options.get("pause"))

    @property
    def slide(self) -> dict[str, Any]:
        return {**self.look, "table": self.table}

    def row_slide(self, row: TableRow) -> dict[str, Any]:
        return {**self.look, "table": self.table, "highlight": row.number}

    def rows(self) -> list[TableRow]:
        block, phrases = self.block, self.phrases
        texts = (
            phrases
            if isinstance(phrases, list)
            else [row_text(block.header, row, phrases) for row in block.rows]
        )
        return [
            TableRow(Block(block.file, line), number, text)
            for number, (text, line) in enumerate(zip(texts, block.row_lines, strict=True), 1)
        ]

    def draft(self, row: TableRow, scene_id: str) -> SceneDraft:
        """The scene of ``row``: after the pause (if any), or held a while when nothing is spoken."""
        actions: list[dict[str, Any]] = [{"hold": self.pause}] if self.pause else []
        if not row.text:
            actions.append({"hold": IMAGE_HOLD_MS})
        extra = {"narration_start": "after_actions"} if self.pause and row.text else {}
        return SceneDraft(row.source, scene_id, actions, extra)


def _column(name: str, header: Sequence[str]) -> int | None:
    name = name.strip()
    if name in header:
        return header.index(name)
    folded = [title.casefold() for title in header]
    return folded.index(name.casefold()) if name.casefold() in folded else None


def check_fields(template: str, header: Sequence[str], comment: Directive) -> None:
    """Each ``{field}`` of ``template`` must name a column."""
    for match in _FIELD.finditer(template):
        if _column(match[1], header) is None:
            raise comment.error(f"no column {match[1]!r}{did_you_mean(match[1], list(header))}")


def row_text(header: Sequence[str], row: Sequence[str], template: str | None) -> str:
    """How a table row is spoken: ``template`` filled in, else ``Header: cell.`` per cell."""
    if template is not None:

        def cell(match: re.Match[str]) -> str:
            index = _column(match[1], header)
            return row[index] if index is not None and index < len(row) else ""

        return " ".join(_FIELD.sub(cell, template).split())
    parts = []
    for number, value in enumerate(row):
        if not value:
            continue
        name = header[number] if number < len(header) else ""
        part = f"{name}: {value}" if name else value
        parts.append(part if part.endswith(SENTENCE_END) else part + ".")
    return " ".join(parts)
