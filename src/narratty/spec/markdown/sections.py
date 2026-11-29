"""Which blocks of a Markdown doc an entry's ``sections`` select."""

# aihealth: disable=primitive_obsession -- heading names and block indices as the entry and lint.py give them

from __future__ import annotations

import difflib
from collections.abc import Sequence

from narratty.spec.markdown import EntryError
from narratty.spec.markdown.parse import Block, Heading
from narratty.spec.model import SectionFilter


def select_sections(
    blocks: list[Block], sections: Sequence[str | list[str]] | SectionFilter | None
) -> list[tuple[int, int]]:
    """``(start, end)`` ranges of ``blocks`` for the selected sections, in their order."""
    if isinstance(sections, SectionFilter):
        return _filter_sections(blocks, sections)
    if sections is None:
        return [(0, len(blocks))]
    return _section_ranges(blocks, sections, ())


def _section_ranges(
    blocks: list[Block], sections: Sequence[str | list[str]], loc: tuple[int | str, ...]
) -> list[tuple[int, int]]:
    headings = [index for index, block in enumerate(blocks) if isinstance(block, Heading)]
    ranges = []
    for number, selection in enumerate(sections):
        path = [selection] if isinstance(selection, str) else selection
        start = _find(blocks, headings, path, ("sections", *loc, number))
        ranges.append((start, _section_end(blocks, start)))
    return ranges


def _filter_sections(blocks: list[Block], sections: SectionFilter) -> list[tuple[int, int]]:
    """The included sections (or the whole doc) without the excluded ones."""
    if sections.include is None:
        ranges = [(0, len(blocks))]
    else:
        ranges = _section_ranges(blocks, sections.include, ("include",))
    for cut in _section_ranges(blocks, sections.exclude, ("exclude",)):
        ranges = [part for kept in ranges for part in _without(kept, cut)]
    return ranges


def _without(kept: tuple[int, int], cut: tuple[int, int]) -> list[tuple[int, int]]:
    """The parts of the range ``kept`` outside the range ``cut``."""
    (start, end), (cut_start, cut_end) = kept, cut
    if cut_end <= start or end <= cut_start:
        return [kept]
    return [part for part in ((start, cut_start), (cut_end, end)) if part[0] < part[1]]


def _section_end(blocks: list[Block], start: int) -> int:
    level = _heading(blocks[start]).level
    for index in range(start + 1, len(blocks)):
        block = blocks[index]
        if isinstance(block, Heading) and block.level <= level:
            return index
    return len(blocks)


def _find(blocks: list[Block], headings: list[int], path: list[str], loc: tuple[int | str, ...]) -> int:
    """The heading that ``path`` names, each part inside the previous one's section."""
    within = (0, len(blocks))
    found = -1
    for part in path:
        candidates = [index for index in headings if within[0] <= index < within[1] and index != found]
        matches = _matches(blocks, candidates, part, loc)
        if len(matches) > 1 and part == path[-1]:
            lines = ", ".join(str(blocks[i].line) for i in matches)
            raise EntryError(
                loc,
                f"{part!r} names {len(matches)} headings (lines {lines}); "
                "pick one with a list path such as [parent, heading]",
            )
        found = matches[0]
        within = (found, _section_end(blocks, found))
    return found


def _matches(blocks: list[Block], candidates: list[int], part: str, loc: tuple[int | str, ...]) -> list[int]:
    """The ``candidates`` headings that ``part`` names: by slug, else by title."""
    headings = [_heading(blocks[i]) for i in candidates]
    matches = [i for i, heading in zip(candidates, headings, strict=True) if heading.slug == part] or [
        i
        for i, heading in zip(candidates, headings, strict=True)
        if heading.title.casefold() == part.casefold()
    ]
    if not matches:
        names = [heading.slug for heading in headings]
        raise EntryError(loc, f"no section {part!r} in the doc{did_you_mean(part, names)}")
    return matches


def _heading(block: Block) -> Heading:
    assert isinstance(block, Heading)
    return block


def did_you_mean(name: str, names: Sequence[str]) -> str:
    """`` (did you mean 'x'?)`` for the closest of ``names``, or ""."""
    match = difflib.get_close_matches(name, names, n=1)
    return f" (did you mean {match[0]!r}?)" if match else ""
