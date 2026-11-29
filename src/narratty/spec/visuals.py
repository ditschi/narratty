"""What a scene shows over the terminal: overlays, browser pages and slides."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import Field, NonNegativeInt, field_validator, model_validator

from narratty.spec.base import Duration, SpecModel

BUILTIN_OVERLAY_STYLES = (
    "default",
    "chapter",
    "heading-1",
    "heading-2",
    "heading-3",
    "heading-4",
    "breadcrumb",
    "file",
    "frame",
)
OverlayPosition = Literal[
    "top-left",
    "top",
    "top-right",
    "left",
    "center",
    "right",
    "bottom-left",
    "bottom",
    "bottom-right",
    "frame",
]
_COLOR = r"^#([0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})$"


class OverlayStyle(SpecModel):
    """How an overlay looks and how long it stays. Unset keys come from its style."""

    position: OverlayPosition | None = Field(None, description="Where in the picture (default bottom-right).")
    size: Literal["small", "medium", "large"] | Annotated[float, Field(gt=0)] | None = Field(
        None,
        description="Text size: small, medium, large, or a factor of terminal.font_size (default medium).",
    )
    color: str | None = Field(None, pattern=_COLOR, description="Text colour, #rrggbb (default #ffffff).")
    background: str | None = Field(
        None, pattern=_COLOR, description="Box colour, #rrggbb or #rrggbbaa with alpha (default #000000b3)."
    )
    box: bool | None = Field(None, description="Draw the rounded box; false shows outlined text only.")
    bold: bool | None = None
    duration_ms: Annotated[Duration, Field(gt=0)] | None = Field(
        None, description="Hide after this long; by default it stays until the scene ends."
    )
    keep: bool | None = Field(
        None, description="Stay past the scene's end until another overlay takes its position."
    )


class Overlay(OverlayStyle):
    """Text shown over the video. ``overlay: "text"`` is short for ``overlay: {text: "text"}``."""

    text: str = Field(min_length=1)
    style: str = Field(
        "default",
        description="Named style from overlay_styles (built in: " + ", ".join(BUILTIN_OVERLAY_STYLES) + ").",
    )


def _or_text(schema: dict[str, Any]) -> None:
    """Let the schema accept the text shorthand next to the mapping."""
    schema["anyOf"] = [
        {"type": "string", "minLength": 1, "description": "The text; short for {text: ...}."},
        {"$ref": schema.pop("$ref")},
    ]


class ShowOverlay(SpecModel):
    """Show text over the video from this point (a chapter title, a file name)."""

    overlay: Overlay = Field(json_schema_extra=_or_text)

    @field_validator("overlay", mode="before")
    @classmethod
    def _text_shorthand(cls, value: Any) -> Any:
        return {"text": value} if isinstance(value, str) else value


class Browser(SpecModel):
    """A web page or local HTML file. ``browser: URL`` is short for ``browser: {url: URL}``."""

    url: str = Field(
        min_length=1, description="An http(s) URL, an HTML file in the workspace, or a data: URL."
    )
    address: str | None = Field(
        None, min_length=1, description="Text in the address bar; defaults to the URL."
    )
    scroll: Literal["none", "auto"] | NonNegativeInt = Field(
        "none",
        description="Scroll down while shown: auto (to the end of the page, at most 4 screens) "
        "or this many pixels.",
    )
    duration_ms: Annotated[Duration, Field(gt=0)] | None = Field(
        None, description="Hide after this long; by default it stays until the scene ends."
    )
    load_ms: Annotated[Duration, Field(gt=0)] = Field(
        5000, description="How long the page may load before it is captured."
    )


def _or_url(schema: dict[str, Any]) -> None:
    """Let the schema accept the URL shorthand next to the mapping."""
    schema["anyOf"] = [
        {"type": "string", "minLength": 1, "description": "The URL or file; short for {url: ...}."},
        {"$ref": schema.pop("$ref")},
    ]


class ShowBrowser(SpecModel):
    """Show a web page over the terminal from this point, as Chromium renders it."""

    browser: Browser = Field(json_schema_extra=_or_url)

    @field_validator("browser", mode="before")
    @classmethod
    def _url_shorthand(cls, value: Any) -> Any:
        return {"url": value} if isinstance(value, str) else value


SlideTheme = Literal["dark", "light"]
SLIDE_CONTENT = ("table", "mermaid", "image", "html", "code", "points")
SLIDE_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}
# Slide keys that only apply with one kind of content: (key, content key, content name).
_CONTENT_OPTIONS = (
    ("focus", "mermaid", "Mermaid"),
    ("lang", "code", "code"),
    ("current", "points", "points"),
)


class SlideTable(SpecModel):
    """A table; cells are inline Markdown (`code`, **bold**, links)."""

    header: list[str] = Field([], description="Column titles; none for a table without a header row.")
    rows: list[list[str]] = Field(min_length=1)

    @model_validator(mode="after")
    def _same_columns(self) -> SlideTable:
        columns = len(self.header) if self.header else len(self.rows[0])
        for number, row in enumerate(self.rows, 1):
            if len(row) != columns:
                given = "the header has" if self.header else "row 1 has"
                raise ValueError(f"table row {number} has {len(row)} cell(s), but {given} {columns}")
        return self


class Slide(SpecModel):
    """Exactly one of table, mermaid, image, html, code or points, shown full screen."""

    title: str | None = Field(None, min_length=1, description="Shown above the content.")
    table: SlideTable | None = None
    mermaid: str | None = Field(None, min_length=1, description="A Mermaid diagram's source.")
    focus: str | None = Field(None, min_length=1, description="Mermaid node or subgraph to emphasize.")
    image: str | None = Field(
        None,
        min_length=1,
        description="An image file in the workspace (PNG, JPEG, GIF, SVG, WebP) or a data: URL.",
    )
    html: str | None = Field(
        None, min_length=1, description="An HTML file in the workspace or a data: URL, shown as it is."
    )
    code: str | None = Field(
        None, min_length=1, description="Source code, shown syntax-highlighted (since 0.7)."
    )
    lang: str | None = Field(
        None,
        pattern=r"^[\w+#.-]+$",
        description="Language of the code, such as json or yaml; unset: plain text.",
    )
    points: list[Annotated[str, Field(min_length=1)]] | None = Field(
        None, min_length=1, description="A bullet list, each item inline Markdown (since 0.8)."
    )
    current: int | None = Field(
        None, ge=1, description="Item of points to mark, from 1; the others are dimmed (since 0.8)."
    )
    highlight: int | None = Field(
        None, ge=1, description="Table row to highlight, from 1; it picks the page."
    )
    rows: int | None = Field(None, ge=1, description="Table rows per page; unset: one page.")
    page: int | None = Field(None, ge=1, description="Table page to show; defaults to the highlighted row's.")
    theme: SlideTheme | None = Field(None, description="dark or light; defaults to slides.theme.")
    duration_ms: Annotated[Duration, Field(gt=0)] | None = Field(
        None, description="Hide after this long; by default it stays until the scene ends."
    )

    @model_validator(mode="after")
    def _one_content(self) -> Slide:
        given = [key for key in SLIDE_CONTENT if getattr(self, key) is not None]
        if len(given) != 1:
            raise ValueError(f"a slide needs exactly one of: {', '.join(SLIDE_CONTENT)}")
        self._check_table_options()
        self._check_html()
        self._check_image()
        self._check_table_range()
        return self

    def _check_table_options(self) -> None:
        table_options = (self.highlight, self.rows, self.page)
        if self.table is None and any(table_options):
            raise ValueError("highlight, rows and page only apply to table slides")

    def _check_html(self) -> None:
        if self.html is None:
            return
        if self.title or self.theme:
            raise ValueError("an html slide is shown as it is; title and theme do not apply")
        if "://" in self.html:
            raise ValueError("html takes a file or a data: URL; show web pages with the browser action")

    def _check_image(self) -> None:
        if self.image is None or self.image.startswith("data:"):
            return
        suffix = PurePosixPath(self.image).suffix.lower()
        if suffix not in SLIDE_IMAGE_TYPES:
            raise ValueError(f"slide images are {', '.join(SLIDE_IMAGE_TYPES)}, not {suffix or 'no suffix'}")

    def _check_table_range(self) -> None:
        if self.table is None:
            return
        count = len(self.table.rows)
        if self.highlight and self.highlight > count:
            raise ValueError(f"highlight {self.highlight}: the table has {count} rows")
        pages = -(-count // self.rows) if self.rows else 1
        if self.page and self.page > pages:
            raise ValueError(f"page {self.page}: the table has {pages} page(s)")

    @model_validator(mode="after")
    def _mermaid_focus(self) -> Slide:
        for option, content, label in _CONTENT_OPTIONS:
            if getattr(self, option) is not None and getattr(self, content) is None:
                raise ValueError(f"{option} only applies to {label} slides")
        points = self.points or []  # set whenever current is, checked above
        if self.current is not None and self.current > len(points):
            raise ValueError(f"current {self.current}: there are {len(points)} points")
        return self

    @property
    def shown_page(self) -> int:
        """The table page on screen (1 without pages)."""
        if self.page:
            return self.page
        if self.rows and self.highlight:
            return (self.highlight - 1) // self.rows + 1
        return 1


class ShowSlide(SpecModel):
    """Show a slide over the terminal from this point: a table, diagram, image or HTML page."""

    slide: Slide


class Slides(SpecModel):
    theme: SlideTheme = Field("dark", description="Look of every slide: dark or light.")
    css: str | None = Field(
        None,
        min_length=1,
        description="A CSS file, relative to the spec, added after the built-in look, such as a Marp "
        "theme; slides are 1280 px wide <section> elements (since 0.8).",
    )
    classes: str | None = Field(
        None,
        pattern=r"^[\w-]+( [\w-]+)*$",
        description="Classes of every slide's <section>, separated by spaces, such as invert (since 0.8).",
    )
    frame: bool = Field(
        False,
        description="A band at the top of the video that shows heading overlays, over the terminal "
        "and over slides alike (since 0.8).",
    )
