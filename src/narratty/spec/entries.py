"""``markdown`` entries of ``scenes``: a Markdown doc expanded into scenes."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Discriminator, Field, Tag, field_validator

from narratty.spec.actions import Action, expand_shorthand
from narratty.spec.base import SCENE_ID_PATTERN, Duration, ExpectExit, SpecModel

MarkdownNarration = Literal["all", "none"]


class SceneDefaults(SpecModel):
    """Scene keys applied to every scene a markdown entry produces."""

    typing_speed_ms: Annotated[Duration, Field(gt=0)] | None = None
    pause_ms: Annotated[Duration, Field(ge=0)] | None = None
    narration_start: Literal["with_actions", "after_actions"] | None = None
    timelapse: float | None = Field(None, gt=1, le=1000)
    expect_exit: ExpectExit | None = None
    fast: bool | None = None


class BlockOverride(SceneDefaults):
    """How one video words or decorates a block of the doc, keyed by the block's id."""

    narration: str | None = Field(None, description="Replaces the narration taken from the doc.")
    before: list[Action] = Field([], description="Actions before the block's own.")
    after: list[Action] = Field([], description="Actions after the block's own.")

    @field_validator("before", "after", mode="before")
    @classmethod
    def _shorthand(cls, value: Any) -> Any:
        return [expand_shorthand(item) for item in value] if isinstance(value, list) else value


class HeadingOverlays(SpecModel):
    """Headings shown as overlays. ``heading_overlays: 3`` is short for ``{levels: 3}``."""

    levels: int = Field(ge=1, le=6, description="Show headings down to this level.")
    breadcrumb: bool = Field(False, description="Show levels 2 and deeper as one overlay.")
    separator: str = Field(" › ", min_length=1, description="Between breadcrumb parts.")
    max_length: int = Field(50, ge=10, description="Breadcrumbs longer than this are shortened.")


def _or_levels(schema: dict[str, Any]) -> None:
    """Let the schema accept the level shorthand next to the mapping."""
    schema["anyOf"] = [
        {"type": "integer", "minimum": 1, "maximum": 6, "description": "Short for {levels: ...}."},
        *schema.pop("anyOf"),
    ]


SectionPath = Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1)]
Section = Annotated[str, Field(min_length=1)] | SectionPath
ADMONITION_FIELDS = ("type", "title", "body")


class SectionFilter(SpecModel):
    """Sections to use and sections to leave out (since 0.7)."""

    include: list[Section] | None = Field(
        None, min_length=1, description="Sections to use, in this order; unset: the whole doc."
    )
    exclude: list[Section] = Field(
        [], description="Sections left out, with their nested headings; the rest stays, intros included."
    )


Sections = Annotated[
    Annotated[list[Section], Field(min_length=1), Tag("sections")] | Annotated[SectionFilter, Tag("filter")],
    Discriminator(lambda value: "filter" if isinstance(value, (dict, SectionFilter)) else "sections"),
]


class MarkdownEntry(SpecModel):
    """A Markdown doc expanded into scenes where it stands in ``scenes``."""

    markdown: str = Field(min_length=1, description="The Markdown file, relative to the spec.")
    sections: Sections | None = Field(
        None,
        description="Sections to use, by TOC slug or title, with their nested headings; "
        "a list path picks one of several equal headings. Unset: the whole doc. "
        "{include: [...], exclude: [...]} also leaves sections out.",
    )
    id_prefix: str | None = Field(
        None, pattern=SCENE_ID_PATTERN, description="Start of the scene ids; defaults to the file stem."
    )
    narration: MarkdownNarration | None = Field(
        None, description="all: speak every paragraph; none: only `say` comments. Defaults to the spec's."
    )
    heading_overlays: HeadingOverlays | None = Field(None, json_schema_extra=_or_levels)
    file_titles: bool = Field(True, description="Show the title of a file block as an overlay.")
    images: bool = Field(
        True,
        description="Show images that stand on their own line, and Mermaid diagrams, as slides.",
    )
    tabs: list[Annotated[str, Field(min_length=1)]] = Field(
        [], description="Preferred content tab labels; otherwise each tab set's first tab is used."
    )
    check_output: bool = Field(
        True,
        description="Let `narratty check` compare what commands print with the output shown in "
        "console blocks.",
    )
    footnotes: Literal["skip", "inline"] = Field(
        "skip",
        description="skip: footnotes are not spoken; inline: each is spoken after the sentence "
        "that refers to it (since 0.7).",
    )
    admonitions: dict[Annotated[str, Field(min_length=1)], str] | Literal[False] = Field(
        {},
        description="How admonitions and alerts of a type start when spoken: a template with "
        "{type}, {title} and {body}, such as 'Careful: {body}'; false: never prefixed. warning, "
        "caution, danger and important say their type by default (since 0.7).",
    )
    image_titles: bool = Field(True, description="Show an image's alt text as its slide title (since 0.7).")
    lint: bool = Field(
        True, description="Let `narratty validate` warn about the doc's authoring problems (since 0.7)."
    )
    clear_on: int | None = Field(
        None,
        ge=1,
        le=6,
        description="Clear the screen where a heading of this level or higher starts a section "
        "(since 0.7). Unset: never.",
    )
    prose: Literal["terminal", "slides"] = Field(
        "terminal",
        description="terminal: text that no command, file or slide comes with leaves the terminal "
        "on screen; slides: it shows its key points, a list its items (since 0.8).",
    )
    say: Literal["before", "during"] = Field(
        "during",
        description="When the text before a command block is spoken: before its commands are typed, "
        "or during them (since 0.7). A `run` comment changes it per block.",
    )
    defaults: SceneDefaults = SceneDefaults()
    overrides: dict[Annotated[str, Field(pattern=SCENE_ID_PATTERN)], BlockOverride] = Field(
        {}, description="Per-block changes, keyed by the id in the block's attributes."
    )

    @field_validator("heading_overlays", mode="before")
    @classmethod
    def _levels_shorthand(cls, value: Any) -> Any:
        return {"levels": value} if isinstance(value, int) and not isinstance(value, bool) else value

    @field_validator("admonitions")
    @classmethod
    def _templates(cls, value: dict[str, str] | Literal[False]) -> dict[str, str] | Literal[False]:
        for kind, template in (value or {}).items():
            _check_template(kind, template)
        return {kind.lower(): template for kind, template in value.items()} if value else value


def _check_template(kind: str, template: str) -> None:
    """Fail unless ``template`` (for admonitions of ``kind``) only uses the admonition fields."""
    import string

    try:
        names = [name for _, name, _, _ in string.Formatter().parse(template) if name is not None]
    except ValueError as error:
        raise ValueError(f"{kind}: {error}") from error
    if unknown := [name for name in names if name not in ADMONITION_FIELDS]:
        raise ValueError(f"{kind}: unknown field {{{unknown[0]}}}; use {{type}}, {{title}} and {{body}}")
